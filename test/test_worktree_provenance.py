#!/usr/bin/env python3
"""worktree_provenance.py: the per-worktree provenance marker and the pure
attribution predicates shared by guard_rails.py and work_tracker_mutation.py.

Real subprocess here is bounded to `git` in tmp_path (plus one unrelated-CWD
invocation to catch relative --git-dir resolution), which is why this file
carries the allow_real_subprocess marker; the predicate tests themselves are
pure.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "agent-scripts"))

import cli_common  # noqa: E402
import pytest  # noqa: E402
import worktree_provenance as wp  # noqa: E402

pytestmark = pytest.mark.allow_real_subprocess  # git in tmp_path only


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=path)
    _git("config", "user.email", "t@example.invalid", cwd=path)
    _git("config", "user.name", "t", cwd=path)
    # Disable git's background maintenance -- it can create/remove a
    # maintenance.lock file well after commit returns. Confirmed live in CI
    # (2026-09-18) racing an explicit shutil.rmtree() teardown elsewhere in
    # this repo (test_bundle_drift_check.py); this repo's own tests use
    # pytest's tmp_path here instead, so the same immediate race is less
    # likely, but the config costs nothing and removes the class of risk.
    _git("config", "gc.auto", "0", cwd=path)
    _git("config", "maintenance.auto", "false", cwd=path)
    (path / "tracked.txt").write_text("x\n")
    _git("add", "tracked.txt", cwd=path)
    _git("commit", "-qm", "init", cwd=path)
    return path


@pytest.fixture()
def repo_pair(tmp_path: Path) -> dict:
    repo = _init_repo(tmp_path / "proj")
    wt = tmp_path / "proj-item-a"
    _git("worktree", "add", "-q", str(wt), "-b", "item-a", cwd=repo)
    return {"repo": repo, "wt": wt}


_TRANSLATED_STDERR = "erreur : sortie traduite\n"


@pytest.fixture()
def localized_git(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Real git whose messages are translated unless the call pinned the C
    locale.

    git localizes "not a git repository" and "cannot use bare repository …",
    so a call that decides an outcome from that text has to pin the locale.
    This stand-in reproduces both halves against real repositories: a pinned
    call reaches git with ``LC_ALL=C``/``LANGUAGE=C`` and returns its
    C-locale message; an unpinned failing call returns the same exit status
    and stdout with the English text replaced by a translated line, which is
    what a non-English machine produces. ``pinned`` counts the calls that
    carried the pin, so a test can prove it was applied rather than assuming.
    """
    counts = {"pinned": 0}
    real_run = cli_common.run_git

    def run(args, **kwargs):
        overrides = kwargs.get("env") or {}
        proc = real_run(args, **kwargs)
        if overrides.get("LC_ALL") == "C" and overrides.get("LANGUAGE") == "C":
            counts["pinned"] += 1
            return proc
        if proc is None or proc.returncode == 0:
            return proc
        return subprocess.CompletedProcess(
            proc.args, proc.returncode, proc.stdout, _TRANSLATED_STDERR
        )

    monkeypatch.setattr(cli_common, "run_git", run)
    return counts


# ── pure predicates: marker precedence with the defined stale escape ───────


class TestWorktreePointsAtItemPredicate:
    def test_live_marker_decides_the_worktree(self) -> None:
        # marker names a still-in-progress item: attribution follows the
        # marker only; the branch (even == another live item's slug) does not
        # also point there. This is the no-double-attribution rule that keeps
        # _evaluate_claim's every-pointed-item claim requirement from
        # denying a legitimately-claimed worktree on a foreign item's account.
        assert wp.worktree_points_at_item(
            marker_slug="item-a",
            is_linked_worktree=True,
            branch="item-b",
            item_id="item-a",
            in_progress_ids={"item-a", "item-b"},
        )
        assert not wp.worktree_points_at_item(
            marker_slug="item-a",
            is_linked_worktree=True,
            branch="item-b",
            item_id="item-b",
            in_progress_ids={"item-a", "item-b"},
        )

    def test_stale_marker_falls_back_to_branch(self) -> None:
        # marker names a no-longer-in-progress item = STALE; fall back to
        # branch == slug so the worktree is attributed to item-b.
        assert wp.worktree_points_at_item(
            marker_slug="item-a",
            is_linked_worktree=True,
            branch="item-b",
            item_id="item-b",
            in_progress_ids={"item-b"},
        )
        assert not wp.worktree_points_at_item(
            marker_slug="item-a",
            is_linked_worktree=True,
            branch="item-b",
            item_id="item-a",
            in_progress_ids={"item-b"},
        )

    def test_unmarked_worktree_falls_back_to_branch(self) -> None:
        assert wp.worktree_points_at_item(
            marker_slug=None,
            is_linked_worktree=True,
            branch="item-a",
            item_id="item-a",
            in_progress_ids={"item-a"},
        )
        assert not wp.worktree_points_at_item(
            marker_slug=None,
            is_linked_worktree=True,
            branch="item-a",
            item_id="item-b",
            in_progress_ids={"item-b"},
        )

    def test_main_checkout_never_points_via_marker_or_branch(self) -> None:
        # is_linked_worktree=False: even an errant marker file or a
        # main==slug branch situation must not attribute (R2 owns main).
        assert not wp.worktree_points_at_item(
            marker_slug="item-a",
            is_linked_worktree=False,
            branch="item-a",
            item_id="item-a",
            in_progress_ids={"item-a"},
        )

# ── marker read/write on a real linked worktree ────────────────────────────


class TestMarkerIo:
    def test_write_then_read_roundtrip(self, repo_pair) -> None:
        wt = repo_pair["wt"]
        assert wp.write_marker(wt, "item-a") is True
        git_dir = subprocess.run(
            ["git", "-C", str(wt), "rev-parse", "--git-dir"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        # Marker lives in the per-worktree metadata dir, outside the checkout.
        marker = (wt / git_dir if not os.path.isabs(git_dir) else Path(git_dir)) / "devstatus_item"
        assert marker.is_file(), f"expected marker at {marker}"
        assert wp.read_marker_for_worktree(wt) == "item-a"

    def test_marker_absent_reads_none(self, repo_pair) -> None:
        assert wp.read_marker_for_worktree(repo_pair["wt"]) is None

    def test_write_from_unrelated_cwd(self, repo_pair, monkeypatch, tmp_path) -> None:
        # git -C returns --git-dir relative to the -C dir; a naive bare
        # realpath would resolve it against the process CWD and miss.
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        assert wp.write_marker(repo_pair["wt"], "item-a") is True
        assert wp.read_marker_for_worktree(repo_pair["wt"]) == "item-a"

    def test_write_marker_noop_on_main_checkout(self, repo_pair) -> None:
        repo = repo_pair["repo"]
        assert wp.write_marker(repo, "item-a") is False
        assert not (repo / ".git" / "devstatus_item").exists()
        assert wp.read_marker_for_worktree(repo) is None

    def test_write_marker_noop_outside_any_repo(self, tmp_path) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()
        assert wp.write_marker(plain, "item-a") is False

    def test_corrupt_marker_reads_none(self, repo_pair) -> None:
        wt = repo_pair["wt"]
        assert wp.write_marker(wt, "item-a") is True
        prov = wp.classify(str(wt))
        assert prov is not None and prov.marker_slug == "item-a"
        wp.marker_path(prov.git_dir).write_text("multi\nline\ngarbage\n")
        assert wp.read_marker_for_worktree(wt) is None

    def test_retag_overwrites_idempotently(self, repo_pair) -> None:
        wt = repo_pair["wt"]
        assert wp.write_marker(wt, "item-a") is True
        assert wp.write_marker(wt, "item-a") is True
        assert wp.read_marker_for_worktree(wt) == "item-a"


# ── classify ───────────────────────────────────────────────────────────────


class TestClassify:
    def test_linked_worktree(self, repo_pair) -> None:
        prov = wp.classify(str(repo_pair["wt"]))
        assert prov is not None
        assert prov.is_linked_worktree
        assert prov.branch == "item-a"
        assert prov.toplevel is not None
        assert prov.marker_slug is None
        assert wp.write_marker(repo_pair["wt"], "item-a") is True
        prov2 = wp.classify(str(repo_pair["wt"]))
        assert prov2 is not None and prov2.marker_slug == "item-a"

    def test_main_checkout(self, repo_pair) -> None:
        prov = wp.classify(str(repo_pair["repo"]))
        assert prov is not None
        assert not prov.is_linked_worktree
        assert prov.branch == "main"

    def test_non_repo_returns_none(self, tmp_path) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()
        assert wp.classify(str(plain)) is None


# ── inspect_item_worktrees: the committed-work inspection behind review /
#    approve / done. Replaces the retired _completion_merge_notice tests
#    (the notice's marker-OR-branch attribution lives on inside the
#    inspector); real git in tmp_path, one inspection per scenario. ──────


class TestInspectItemWorktrees:
    """Real-git coverage for the committed-work inspector."""

    def _unmerged_wt(self, tmp_path: Path, slug: str) -> tuple[Path, Path]:
        repo = _init_repo(tmp_path / f"proj-{slug}")
        wt = tmp_path / f"proj-{slug}-wt"
        _git("worktree", "add", "-q", str(wt), "-b", slug, cwd=repo)
        (wt / "feature.txt").write_text("work\n")
        _git("add", "feature.txt", cwd=wt)
        _git("commit", "-qm", "unmerged work", cwd=wt)
        return repo, wt

    def _merged_wt(self, tmp_path: Path, slug: str) -> tuple[Path, Path]:
        repo, wt = self._unmerged_wt(tmp_path, slug)
        _git("merge", "-q", "--no-ff", slug, cwd=repo)
        return repo, wt

    def test_dirty_worktree_refuses_with_sample(self, tmp_path) -> None:
        repo, wt = self._unmerged_wt(tmp_path, "slug-a")
        (wt / "extra.txt").write_text("uncommitted\n")
        out = wp.inspect_item_worktrees(
            related_files=[str(wt / "extra.txt")], slug="slug-a", cwd=tmp_path
        )
        assert len(out) == 1
        assert out[0].dirty
        assert "extra.txt" in out[0].dirty_sample

    def test_untracked_file_counts_as_dirty(self, tmp_path) -> None:
        repo, wt = self._unmerged_wt(tmp_path, "slug-b")
        (wt / "new.txt").write_text("untracked\n")
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-b", cwd=tmp_path
        )
        assert len(out) == 1 and out[0].dirty

    def test_ignored_build_output_stays_clean(self, tmp_path) -> None:
        repo, wt = self._merged_wt(tmp_path, "slug-c")
        (wt / ".gitignore").write_text("build/\n")
        _git("add", ".gitignore", cwd=wt)
        _git("commit", "-qm", "ignore build", cwd=wt)
        _git("merge", "-q", "--no-ff", "slug-c", cwd=repo)
        (wt / "build").mkdir()
        (wt / "build" / "out.bin").write_bytes(b"\x00\x01")
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-c", cwd=tmp_path
        )
        assert len(out) == 1 and not out[0].dirty

    def test_clean_unmerged_branch_refuses_with_target(self, tmp_path) -> None:
        repo, wt = self._unmerged_wt(tmp_path, "slug-d")
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-d", cwd=tmp_path
        )
        assert len(out) == 1
        assert not out[0].dirty
        assert out[0].head_ancestor_of_default is False
        assert out[0].default_ref == "refs/heads/main"

    def test_merged_worktree_passes_without_push(self, tmp_path) -> None:
        repo, wt = self._merged_wt(tmp_path, "slug-e")
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-e", cwd=tmp_path
        )
        assert len(out) == 1
        assert not out[0].dirty
        assert out[0].head_ancestor_of_default is True

    def test_marker_attribution_survives_branch_rename(self, tmp_path) -> None:
        repo, wt = self._unmerged_wt(tmp_path, "slug-f")
        _git("branch", "-m", "renamed-away", cwd=wt)
        assert wp.write_marker(wt, "slug-f") is True
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-f", cwd=tmp_path
        )
        assert len(out) == 1
        assert out[0].head_ancestor_of_default is False

    def test_foreign_marker_wins_over_slug_branch(self, tmp_path) -> None:
        repo, wt = self._unmerged_wt(tmp_path, "slug-g")
        assert wp.write_marker(wt, "another-item") is True
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-g", cwd=tmp_path
        )
        assert out == []

    def test_invalid_marker_refuses_fail_closed(self, tmp_path) -> None:
        repo, wt = self._unmerged_wt(tmp_path, "slug-h")
        prov = wp.classify(wt)
        assert prov is not None and prov.git_dir is not None
        (prov.git_dir / "devstatus_item").write_text("slug-h\nother\n")
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-h", cwd=tmp_path
        )
        assert out
        assert any(i.problem is not None and "marker" in i.problem.lower() for i in out)

    def test_detached_head_refuses_when_marker_attributed(self, tmp_path) -> None:
        repo, wt = self._merged_wt(tmp_path, "slug-h2")
        assert wp.write_marker(wt, "slug-h2") is True
        _git("checkout", "--detach", "HEAD", cwd=wt)
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-h2", cwd=tmp_path
        )
        assert len(out) == 1 and out[0].problem is not None
        assert "detached" in out[0].problem.lower()

    def test_removed_worktree_unmerged_slug_branch_refuses(self, tmp_path) -> None:
        repo, wt = self._unmerged_wt(tmp_path, "slug-i")
        _git("worktree", "remove", str(wt), cwd=repo)
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-i", cwd=tmp_path
        )
        assert len(out) == 1
        assert out[0].source == "branch"
        assert out[0].head_ancestor_of_default is False

    def test_unrelated_marked_worktree_keeps_the_branch_fallback(
        self, tmp_path
    ) -> None:
        # Another item's live worktree in the same repo, on its own branch,
        # must not hide this item's unmerged slug branch once this item's
        # worktree is gone — approve closed an unmerged item exactly so.
        repo, wt = self._unmerged_wt(tmp_path, "slug-k")
        _git("worktree", "remove", str(wt), cwd=repo)
        other = tmp_path / "proj-other-wt"
        _git("worktree", "add", "-q", str(other), "-b", "other-item", cwd=repo)
        assert wp.write_marker(other, "other-item") is True
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-k", cwd=tmp_path
        )
        assert len(out) == 1
        assert out[0].source == "branch"
        assert out[0].head_ancestor_of_default is False

    def test_detached_unrelated_marked_worktree_keeps_the_fallback(
        self, tmp_path
    ) -> None:
        # A detached checkout has no branch at all, so its foreign marker
        # cannot be deciding the slug branch either.
        repo, wt = self._unmerged_wt(tmp_path, "slug-l")
        _git("worktree", "remove", str(wt), cwd=repo)
        other = tmp_path / "proj-other-detached-wt"
        _git("worktree", "add", "-q", "--detach", str(other), cwd=repo)
        assert wp.write_marker(other, "other-item") is True
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-l", cwd=tmp_path
        )
        assert len(out) == 1
        assert out[0].source == "branch"
        assert out[0].head_ancestor_of_default is False

    def test_removed_worktree_merged_slug_branch_allows(self, tmp_path) -> None:
        repo, wt = self._merged_wt(tmp_path, "slug-j")
        _git("worktree", "remove", str(wt), cwd=repo)
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-j", cwd=tmp_path
        )
        assert out == []

    def test_no_worktree_no_branch_allows(self, tmp_path) -> None:
        repo = _init_repo(tmp_path / "proj-k")
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-k", cwd=tmp_path
        )
        assert out == []

    def test_main_checkout_dirtiness_is_not_this_check(self, tmp_path) -> None:
        """Uncommitted work sitting directly in a main checkout is the
        documented accepted gap (guard-rails R2 owns the in-session path);
        this inspector only sees attributed worktrees and slug branches."""
        repo = _init_repo(tmp_path / "proj-l")
        (repo / "tracked.txt").write_text("dirty\n")
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-l", cwd=tmp_path
        )
        assert out == []

    def test_deleted_file_resolves_through_ancestor(self, tmp_path) -> None:
        repo, wt = self._unmerged_wt(tmp_path, "slug-m")
        out = wp.inspect_item_worktrees(
            related_files=[str(wt / "gone" / "deleted.py")],
            slug="slug-m",
            cwd=tmp_path,
        )
        assert len(out) == 1 and out[0].head_ancestor_of_default is False

    def test_path_outside_any_repo_is_not_an_error(self, tmp_path) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()
        (plain / "notes.txt").write_text("x\n")
        out = wp.inspect_item_worktrees(
            related_files=[str(plain / "notes.txt")], slug="slug-n", cwd=tmp_path
        )
        assert out == []

    def test_relative_related_file_refuses_fail_closed(self, tmp_path) -> None:
        repo, wt = self._unmerged_wt(tmp_path, "slug-o")
        out = wp.inspect_item_worktrees(
            related_files=["feature.txt"], slug="slug-o", cwd=tmp_path
        )
        assert len(out) == 1 and out[0].problem is not None

    def test_spaces_in_paths_survive(self, tmp_path) -> None:
        repo = _init_repo(tmp_path / "proj-p")
        wt = tmp_path / "proj-p wt dir"
        _git("worktree", "add", "-q", str(wt), "-b", "slug-p", cwd=repo)
        (wt / "feature.txt").write_text("work\n")
        _git("add", "feature.txt", cwd=wt)
        _git("commit", "-qm", "unmerged work", cwd=wt)
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-p", cwd=tmp_path
        )
        assert len(out) == 1 and out[0].head_ancestor_of_default is False
        assert "wt dir" in out[0].target

    def test_submodule_path_is_skipped(self, tmp_path) -> None:
        """A submodule's pinned detached HEAD is normal state, never
        evidence of unmerged item work."""
        repo, wt = self._merged_wt(tmp_path, "slug-q")
        sub = _init_repo(tmp_path / "proj-q-sub")
        _git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "sub", cwd=wt)
        _git("commit", "-qm", "add submodule", cwd=wt)
        _git("merge", "-q", "--no-ff", "slug-q", cwd=repo)
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt"), str(wt / "sub" / "tracked.txt")],
            slug="slug-q",
            cwd=tmp_path,
        )
        # The super worktree passes; the submodule path contributes nothing
        # (its pinned detached HEAD is normal state, its checkout is the
        # sub-repo's main worktree).
        assert len(out) == 1
        assert out[0].problem is None
        assert out[0].head_ancestor_of_default is True

    def test_submodule_path_is_skipped_under_explicit_bare_repo_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "safe.bareRepository")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "explicit")
        repo, wt = self._merged_wt(tmp_path, "slug-q2")
        sub = _init_repo(tmp_path / "proj-q2-sub")
        _git(
            "-c",
            "protocol.file.allow=always",
            "-c",
            "safe.bareRepository=all",
            "submodule",
            "add",
            "-q",
            str(sub),
            "sub",
            cwd=wt,
        )
        _git("commit", "-qm", "add submodule", cwd=wt)
        _git("merge", "-q", "--no-ff", "slug-q2", cwd=repo)
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt"), str(wt / "sub" / "tracked.txt")],
            slug="slug-q2",
            cwd=tmp_path,
        )
        assert len(out) == 1
        assert out[0].problem is None
        assert out[0].head_ancestor_of_default is True


    def test_multiple_repos_all_inspected(self, tmp_path) -> None:
        repo1, wt1 = self._unmerged_wt(tmp_path, "slug-r")
        repo2 = _init_repo(tmp_path / "proj-r2")
        wt2 = tmp_path / "proj-r2-wt"
        _git("worktree", "add", "-q", str(wt2), "-b", "slug-r", cwd=repo2)
        out = wp.inspect_item_worktrees(
            related_files=[str(repo1 / "tracked.txt"), str(repo2 / "tracked.txt")],
            slug="slug-r",
            cwd=tmp_path,
        )
        assert len(out) == 2
        bad = [i for i in out if i.dirty or i.head_ancestor_of_default is False]
        assert len(bad) == 1 and "proj-slug-r-wt" in bad[0].target

    def test_caller_cwd_on_slug_branch_is_inspected(self, tmp_path, monkeypatch) -> None:
        repo, wt = self._unmerged_wt(tmp_path, "slug-s")
        monkeypatch.chdir(wt)
        out = wp.inspect_item_worktrees(
            related_files=[], slug="slug-s", cwd=Path.cwd()
        )
        assert len(out) == 1
        assert out[0].head_ancestor_of_default is False

    @pytest.mark.regression(
        "git-localized-non-repo-message-reported",
        "AssertionError: assert [WorktreeInsp...e traduite)')] == []",
    )
    def test_non_repo_path_skipped_under_translated_messages(
        self, tmp_path: Path, localized_git: dict[str, int], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A related_files path outside any repository is not an error, and
        the verdict must not depend on the locale git prints in: the call that
        reads "not a git repository" pins the C locale."""
        # Keep git's discovery inside the fixture: with --basetemp under a
        # checkout, an enclosing repository would answer instead. The ceiling
        # has to be a strict ancestor of the start directory, so that
        # `classify(cwd)` cannot ascend past tmp_path either.
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
        plain = tmp_path / "plain"
        plain.mkdir()
        (plain / "notes.txt").write_text("x\n")
        out = wp.inspect_item_worktrees(
            related_files=[str(plain / "notes.txt")],
            slug="slug-locale-a",
            cwd=tmp_path,
        )
        assert out == []
        assert localized_git["pinned"] > 0

        # Fails closed at this site too: a message that matches neither
        # expected text is a problem, never a silent skip.
        real_run = cli_common.run_git

        def reworded(args, **kwargs):
            proc = real_run(args, **kwargs)
            if proc is not None and proc.returncode != 0:
                return subprocess.CompletedProcess(
                    proc.args,
                    proc.returncode,
                    proc.stdout,
                    "fatal: unable to read the repository configuration\n",
                )
            return proc

        monkeypatch.setattr(cli_common, "run_git", reworded)
        out = wp.inspect_item_worktrees(
            related_files=[str(plain / "notes.txt")],
            slug="slug-locale-a",
            cwd=tmp_path,
        )
        assert len(out) == 1
        assert out[0].source == "path"
        assert out[0].problem is not None

    @pytest.mark.regression(
        "git-localized-bare-repo-refusal-missed",
        "AssertionError: assert 2 == 1",
    )
    def test_registered_worktree_metadata_dir_skipped_under_translated_messages(
        self, tmp_path: Path, localized_git: dict[str, int], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A submodule's module dir shows up as a worktree record and is
        skipped rather than reported; that skip reads "safe.bareRepository"
        from git's message, so its call pins the C locale. A pinned call whose
        message matches neither expected text is still a problem."""
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "safe.bareRepository")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "explicit")
        repo, wt = self._merged_wt(tmp_path, "slug-locale-b")
        sub = _init_repo(tmp_path / "proj-locale-b-sub")
        _git(
            "-c",
            "protocol.file.allow=always",
            "-c",
            "safe.bareRepository=all",
            "submodule",
            "add",
            "-q",
            str(sub),
            "sub",
            cwd=wt,
        )
        _git("commit", "-qm", "add submodule", cwd=wt)
        _git("merge", "-q", "--no-ff", "slug-locale-b", cwd=repo)
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt"), str(wt / "sub" / "tracked.txt")],
            slug="slug-locale-b",
            cwd=tmp_path,
        )
        assert len(out) == 1
        assert out[0].problem is None
        assert localized_git["pinned"] > 0

        # Fails closed, at the same site: a pinned call whose message matches
        # neither expected text is a problem, never a silent skip.
        real_run = cli_common.run_git

        def reworded(args, **kwargs):
            proc = real_run(args, **kwargs)
            if proc is not None and proc.returncode != 0:
                return subprocess.CompletedProcess(
                    proc.args,
                    proc.returncode,
                    proc.stdout,
                    "fatal: unable to read the repository configuration\n",
                )
            return proc

        monkeypatch.setattr(cli_common, "run_git", reworded)
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt"), str(wt / "sub" / "tracked.txt")],
            slug="slug-locale-b",
            cwd=tmp_path,
        )
        problems = [i for i in out if i.problem is not None]
        assert len(problems) == 1
        assert problems[0].source == "worktree"


class TestDeclaredIntegrationBranch:
    """``target_branch`` replaces the local default branch as the merge
    target — work landed on an integration branch (never main) passes, and
    a declared branch that does not exist fails closed."""

    def _wt_on_integration(self, tmp_path: Path, slug: str) -> tuple[Path, Path]:
        repo = _init_repo(tmp_path / f"proj-{slug}")
        _git("branch", "release-1", cwd=repo)
        wt = tmp_path / f"proj-{slug}-wt"
        _git("worktree", "add", "-q", str(wt), "-b", slug, "release-1", cwd=repo)
        (wt / "feature.txt").write_text("work\n")
        _git("add", "feature.txt", cwd=wt)
        _git("commit", "-qm", "work", cwd=wt)
        _git("checkout", "-q", "release-1", cwd=repo)
        _git("merge", "-q", "--no-ff", slug, cwd=repo)
        _git("checkout", "-q", "main", cwd=repo)
        return repo, wt

    def test_work_merged_only_into_declared_branch_passes(self, tmp_path) -> None:
        repo, _wt = self._wt_on_integration(tmp_path, "slug-r1")
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")],
            slug="slug-r1",
            cwd=tmp_path,
            target_branch="release-1",
        )
        assert len(out) == 1
        assert out[0].problem is None
        assert out[0].head_ancestor_of_default is True
        assert out[0].default_ref == "refs/heads/release-1"

    def test_undeclared_target_still_requires_default_branch(self, tmp_path) -> None:
        repo, _wt = self._wt_on_integration(tmp_path, "slug-r2")
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-r2", cwd=tmp_path
        )
        assert len(out) == 1
        assert out[0].head_ancestor_of_default is False
        assert out[0].default_ref == "refs/heads/main"

    def test_work_on_main_but_not_declared_branch_refuses(self, tmp_path) -> None:
        repo = _init_repo(tmp_path / "proj-r3")
        _git("branch", "release-1", cwd=repo)
        wt = tmp_path / "proj-r3-wt"
        _git("worktree", "add", "-q", str(wt), "-b", "slug-r3", cwd=repo)
        (wt / "feature.txt").write_text("work\n")
        _git("add", "feature.txt", cwd=wt)
        _git("commit", "-qm", "work", cwd=wt)
        _git("merge", "-q", "--no-ff", "slug-r3", cwd=repo)
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")],
            slug="slug-r3",
            cwd=tmp_path,
            target_branch="release-1",
        )
        assert len(out) == 1
        assert out[0].head_ancestor_of_default is False
        assert out[0].default_ref == "refs/heads/release-1"

    def test_missing_declared_branch_is_a_problem(self, tmp_path) -> None:
        repo, _wt = self._wt_on_integration(tmp_path, "slug-r4")
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")],
            slug="slug-r4",
            cwd=tmp_path,
            target_branch="release-9",
        )
        # Every target inspected against the missing ref refuses (the
        # worktree, and the slug-branch fallback a problem does not suppress).
        assert out
        for insp in out:
            assert insp.problem is not None
            assert "refs/heads/release-9" in insp.problem
            assert "integration_branch" in insp.problem

    def test_surviving_slug_branch_merged_into_declared_branch_allows(
        self, tmp_path
    ) -> None:
        repo, wt = self._wt_on_integration(tmp_path, "slug-r5")
        _git("worktree", "remove", str(wt), cwd=repo)
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")],
            slug="slug-r5",
            cwd=tmp_path,
            target_branch="release-1",
        )
        assert out == []

    def test_caller_cwd_checkout_uses_declared_branch(
        self, tmp_path, monkeypatch
    ) -> None:
        repo, wt = self._wt_on_integration(tmp_path, "slug-r6")
        out = wp.inspect_item_worktrees(
            related_files=[], slug="slug-r6", cwd=wt, target_branch="release-1"
        )
        assert len(out) == 1
        assert out[0].head_ancestor_of_default is True
        assert out[0].default_ref == "refs/heads/release-1"


class TestBranchNameProblem:
    """``branch_name_problem`` validates a declared integration branch with
    git's own ``check-ref-format --branch`` rules; None means valid."""

    @pytest.mark.parametrize("name", ["release-1", "feat/x", "r1.2"])
    def test_valid_names(self, name: str) -> None:
        assert wp.branch_name_problem(name) is None

    @pytest.mark.parametrize(
        "name",
        ["", "foo..bar", "-x", "refs/heads/x", "a@{-1}", "@{-1}", "x.lock", "a b"],
    )
    def test_invalid_names(self, name: str) -> None:
        assert wp.branch_name_problem(name) is not None

    @pytest.mark.parametrize("value", [5, None, ["release-1"], {"a": 1}])
    def test_non_string_is_a_problem(self, value: object) -> None:
        assert wp.branch_name_problem(value) is not None


def test_every_probe_on_the_guard_path_keeps_the_two_second_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 2 s budget used to live inside the deleted wrappers.

    Each call site passes it explicitly now, so dropping one silently widens
    that probe's stall budget to the runner's 30 s default. This pins every
    probe these three entry points make.
    """
    repo = _init_repo(tmp_path / "proj-budget")
    budgets: list[float | None] = []
    real_run = cli_common.run_git

    def recording(args, **kwargs):
        budgets.append(kwargs.get("timeout"))
        return real_run(args, **kwargs)

    monkeypatch.setattr(cli_common, "run_git", recording)
    wp.classify(repo)
    wp.read_head(repo)
    wp.inspect_item_worktrees(related_files=[str(repo)], slug="slug-budget", cwd=tmp_path)

    assert budgets
    assert set(budgets) == {wp.GIT_TIMEOUT}


class TestInspectFailurePaths:
    """Inspection failures deny; they never collapse into absence."""

    def _repo_with_wt(self, tmp_path: Path, slug: str) -> tuple[Path, Path]:
        repo = _init_repo(tmp_path / f"proj-{slug}")
        wt = tmp_path / f"proj-{slug}-wt"
        _git("worktree", "add", "-q", str(wt), "-b", slug, cwd=repo)
        return repo, wt

    def test_git_status_failure_is_a_problem(self, tmp_path, monkeypatch) -> None:
        repo, wt = self._repo_with_wt(tmp_path, "slug-t")

        def boom(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="git", timeout=2)

        monkeypatch.setattr(cli_common.subprocess, "run", boom)
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-t", cwd=tmp_path
        )
        assert len(out) == 1 and out[0].problem is not None

    def test_malformed_worktree_record_is_a_problem(self, tmp_path, monkeypatch) -> None:
        repo, wt = self._repo_with_wt(tmp_path, "slug-u")
        real_run = cli_common.subprocess.run

        def fake_run(cmd, *args, **kwargs):
            if "worktree" in cmd and "list" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "bogus\0", "")
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(cli_common.subprocess, "run", fake_run)
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-u", cwd=tmp_path
        )
        assert out and all(i.problem is not None for i in out)

    def test_show_ref_failure_is_not_branch_absence(self, tmp_path, monkeypatch) -> None:
        repo, wt = self._repo_with_wt(tmp_path, "slug-v")
        _git("worktree", "remove", str(wt), cwd=repo)

        real_run = cli_common.subprocess.run

        def fake_run(cmd, *args, **kwargs):
            if "show-ref" in cmd:
                return subprocess.CompletedProcess(cmd, 2, "", "fatal: corrupt")
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(cli_common.subprocess, "run", fake_run)
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")], slug="slug-v", cwd=tmp_path
        )
        assert len(out) == 1 and out[0].problem is not None


def _porcelain(*tokens: str) -> str:
    return "\0".join(tokens) + "\0"


def _records_from(
    payload: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[tuple[Path, str, str | None]], str | None]:
    def fake_run(args, **kwargs):
        return subprocess.CompletedProcess(args, 0, payload, "")

    monkeypatch.setattr(cli_common, "run_git", fake_run)
    return wp._worktree_records(Path("/tmp"))


def _inject_worktree_list(payload: str, monkeypatch: pytest.MonkeyPatch) -> None:
    real_run = cli_common.subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if "worktree" in cmd and "list" in cmd and "--porcelain" in cmd:
            return subprocess.CompletedProcess(cmd, 0, payload, "")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(cli_common.subprocess, "run", fake_run)


class TestDocumentedPorcelainAttributes:
    """Fixture porcelain only — no repository is needed to parse a listing."""

    @pytest.mark.regression(
        "bare-locked-porcelain-reported-malformed",
        "AssertionError: assert 'malformed git worktree list output' is None",
    )
    def test_bare_locked_and_other_documented_flags_parse(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        main, wt = tmp_path / "main", tmp_path / "wt"
        payload = _porcelain(
            f"worktree {main}",
            "HEAD abc",
            "bare",
            "locked",
            "",
            f"worktree {wt}",
            "HEAD def",
            "branch refs/heads/feature",
            "detached",
            "locked because tests",
            "",
        )
        records, problem = _records_from(payload, monkeypatch)
        assert problem is None
        assert [r[0] for r in records] == [main, wt]
        assert [r[1] for r in records] == ["", "feature"]
        assert all(r[2] is None for r in records)

    @pytest.mark.parametrize(
        ("suffix", "expected"),
        [
            (
                "prunable gitdir file points to non-existent location",
                "gitdir file points to non-existent location",
            ),
            ("prunable", ""),
        ],
    )
    @pytest.mark.regression(
        "prunable-porcelain-reported-malformed",
        "AssertionError: assert 'malformed git worktree list output' is None",
    )
    def test_prunable_reason_is_retained(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        suffix: str,
        expected: str,
    ) -> None:
        good, stale = tmp_path / "good", tmp_path / "stale"
        payload = _porcelain(
            f"worktree {good}",
            "HEAD abc",
            "",
            f"worktree {stale}",
            "HEAD def",
            suffix,
            "",
        )
        records, problem = _records_from(payload, monkeypatch)
        assert problem is None
        assert [reason for _, _, reason in records] == [None, expected]
        assert records[1][0] == stale

    @pytest.mark.parametrize("attr", ["locked", "prunable gitdir gone"])
    @pytest.mark.parametrize("suffix", ["bogus", "barely", "lockedx", " "])
    @pytest.mark.regression(
        "unknown-attribute-after-documented-one-accepted",
        "AssertionError: assert 'malformed git worktree list output' is None",
    )
    def test_undocumented_attribute_after_documented_one_fails_closed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        attr: str,
        suffix: str,
    ) -> None:
        good = tmp_path / "good"
        tokens = (f"worktree {good}", "HEAD abc", attr)
        valid, problem = _records_from(_porcelain(*tokens, ""), monkeypatch)
        assert problem is None
        assert len(valid) == 1

        _, problem = _records_from(_porcelain(*tokens, suffix, ""), monkeypatch)
        assert problem is not None
        assert "malformed" in problem

    @pytest.mark.regression(
        "orphan-attribute-before-worktree-accepted",
        "AssertionError: assert 'malformed git worktree list output' is None",
    )
    def test_attribute_before_worktree_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        good = tmp_path / "good"
        tokens = (f"worktree {good}", "HEAD abc", "prunable gitdir gone")
        assert _records_from(_porcelain(*tokens, ""), monkeypatch)[1] is None

        orphan = _porcelain("prunable gitdir gone", *tokens[:2], "")
        problem = _records_from(orphan, monkeypatch)[1]
        assert problem is not None
        assert "malformed" in problem


class TestPrunableInspection:
    @pytest.mark.regression(
        "prunable-worktree-not-reported-named",
        "AssertionError: assert 0 == 1",
    )
    def test_prunable_is_a_named_problem_and_healthy_sibling_survives(
        self,
        repo_pair: dict[str, Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo, wt = repo_pair["repo"], repo_pair["wt"]
        stale = tmp_path / "proj-item-a-stale"
        _git("worktree", "add", "-q", str(stale), "-b", "item-a-stale", cwd=repo)
        # Attributed to the item by its marker: the branch line alone names
        # another branch, and a prunable record is attributed to the item by
        # its own evidence, never by the repository it happens to sit in.
        assert wp.write_marker(stale, "item-a")
        payload = _porcelain(
            f"worktree {repo}",
            "HEAD abc",
            "branch refs/heads/main",
            "",
            f"worktree {wt}",
            "HEAD def",
            "branch refs/heads/item-a",
            "",
            f"worktree {stale}",
            "HEAD ghi",
            "branch refs/heads/item-a-stale",
            "prunable gitdir file points to non-existent location",
            "",
        )
        _inject_worktree_list(payload, monkeypatch)
        out = wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")],
            slug="item-a",
            cwd=tmp_path,
        )
        named = [
            i
            for i in out
            if i.source == "worktree" and i.problem and "prunable" in i.problem
        ]
        assert len(named) == 1
        assert named[0].target == str(stale)
        assert named[0].source == "worktree"
        assert any(
            i.source == "worktree" and i.target == str(wt) and i.problem is None
            for i in out
        )

    @pytest.mark.regression(
        "prunable-sibling-bricks-run-checkout",
        "AssertionError: assert '/tmp/pytest-of-yanil/pytest-1419/test_prunable_sibling_does_not0/proj: malformed git worktree list output' is None",
    )
    def test_prunable_sibling_does_not_block_attributed_checkout(
        self,
        repo_pair: dict[str, Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo, wt = repo_pair["repo"], repo_pair["wt"]
        damaged = tmp_path / "proj-item-a-damaged"
        _git("worktree", "add", "-q", str(damaged), "-b", "item-a-damaged", cwd=repo)
        assert wp.write_marker(damaged, "item-a")
        in_progress = {"item-a"}
        payload = _porcelain(
            f"worktree {repo}",
            "HEAD abc",
            "branch refs/heads/main",
            "",
            f"worktree {wt}",
            "HEAD def",
            "branch refs/heads/item-a",
            "",
            f"worktree {damaged}",
            "HEAD ghi",
            "prunable gitdir gone",
            "",
        )
        _inject_worktree_list(payload, monkeypatch)
        out = wp.resolve_run_checkout(
            related_files=[str(repo / "tracked.txt")],
            slug="item-a",
            in_progress_ids=in_progress,
            target_branch=None,
            cwd=wt,
        )
        assert out.problem is None
        assert out.path == wt.resolve()

    @pytest.mark.regression(
        "prunable-main-checkout-runs-from-unrelated-dir",
        "AssertionError: assert 'is prunable' in '/tmp/pytest-of-yanil/pytest-1421/test_prunable_main_is_a_proble0/proj-prunable-main: malformed git worktree list output'",
    )
    def test_prunable_main_is_a_problem_without_an_attributed_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = _init_repo(tmp_path / "proj-prunable-main")
        payload = _porcelain(
            f"worktree {repo}",
            "HEAD abc",
            "branch refs/heads/main",
            "prunable gitdir gone",
            "",
        )
        _inject_worktree_list(payload, monkeypatch)
        out = wp.resolve_run_checkout(
            related_files=[str(repo / "tracked.txt")],
            slug="item-a",
            in_progress_ids=set(),
            target_branch=None,
            cwd=tmp_path,
        )
        assert out.problem is not None
        assert str(repo) in out.problem
        assert "is prunable" in out.problem


def _marker_file(repo: Path, admin_id: str) -> Path:
    return repo / ".git" / "worktrees" / admin_id / wp.MARKER_FILENAME


class TestPrunableAttribution:
    """A prunable recorded worktree blocks only the item it belongs to.

    Real repositories throughout: git's own `prunable` output is what the code
    has to attribute, and the administrative record it must read (the `gitdir`
    back-pointer plus the marker) only exists in a real one. Each test asserts
    the refusal side on a call without the `warnings` accumulator first, so the
    pre-fix failure is the behavior assertion rather than the new keyword.
    """

    @staticmethod
    def _inspect(
        repo: Path, slug: str, cwd: Path, warnings: list[str] | None = None
    ) -> list[wp.WorktreeInspection]:
        kwargs = {} if warnings is None else {"warnings": warnings}
        return wp.inspect_item_worktrees(
            related_files=[str(repo / "tracked.txt")],
            slug=slug,
            cwd=cwd,
            **kwargs,
        )

    @staticmethod
    def _prunable_targets(out: list[wp.WorktreeInspection]) -> list[str]:
        return [
            i.target
            for i in out
            if i.source == "worktree" and i.problem and "prunable" in i.problem
        ]

    @pytest.mark.regression(
        "prunable-foreign-worktree-blocks-close",
        "AssertionError: assert ['/tmp/pytest-of-yanil/pytest-*/proj-item-b'] == []",
    )
    def test_foreign_prunable_warns_and_never_refuses(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "proj")
        own = tmp_path / "proj-item-a"
        foreign = tmp_path / "proj-item-b"
        _git("worktree", "add", "-q", str(own), "-b", "item-a", cwd=repo)
        _git("worktree", "add", "-q", str(foreign), "-b", "item-b", cwd=repo)
        shutil.rmtree(foreign)

        out = self._inspect(repo, "item-a", tmp_path)
        assert self._prunable_targets(out) == []
        assert [i.problem for i in out] == [None]

        warnings: list[str] = []
        self._inspect(repo, "item-a", tmp_path, warnings)
        assert len(warnings) == 1
        assert str(foreign) in warnings[0]
        assert "prunable" in warnings[0]
        assert "git worktree prune" in warnings[0]

    def test_own_prunable_still_refuses_and_warns_nothing(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "proj")
        own = tmp_path / "proj-item-a"
        _git("worktree", "add", "-q", str(own), "-b", "item-a", cwd=repo)
        shutil.rmtree(own)

        assert self._prunable_targets(self._inspect(repo, "item-a", tmp_path)) == [
            str(own)
        ]
        warnings: list[str] = []
        self._inspect(repo, "item-a", tmp_path, warnings)
        assert warnings == []

    def test_prunable_marker_on_another_branch_attributes_to_its_item(
        self, tmp_path: Path
    ) -> None:
        repo = _init_repo(tmp_path / "proj")
        own = tmp_path / "proj-item-a"
        marked = tmp_path / "proj-scratch"
        _git("worktree", "add", "-q", str(own), "-b", "item-a", cwd=repo)
        _git("worktree", "add", "-q", str(marked), "-b", "scratch", cwd=repo)
        assert wp.write_marker(marked, "item-z")
        shutil.rmtree(marked)

        assert self._prunable_targets(self._inspect(repo, "item-z", tmp_path)) == [
            str(marked)
        ]
        assert self._prunable_targets(self._inspect(repo, "item-a", tmp_path)) == []

        own_warnings: list[str] = []
        self._inspect(repo, "item-a", tmp_path, own_warnings)
        assert len(own_warnings) == 1
        assert str(marked) in own_warnings[0]
        marked_warnings: list[str] = []
        self._inspect(repo, "item-z", tmp_path, marked_warnings)
        assert marked_warnings == []

    def test_collision_suffixed_admin_id_is_matched_by_backpointer(
        self, tmp_path: Path
    ) -> None:
        """The admin dir is found through git's own `gitdir` back-pointer: two
        worktrees sharing a basename make `<common>/worktrees/<basename>` the
        *other* worktree's directory, whose marker names a different item —
        reading it would warn instead of refusing the item it really belongs
        to."""
        repo = _init_repo(tmp_path / "proj")
        first = tmp_path / "x" / "proj-shared"
        second = tmp_path / "y" / "proj-shared"
        first.parent.mkdir()
        second.parent.mkdir()
        _git("worktree", "add", "-q", str(first), "-b", "collide-one", cwd=repo)
        _git("worktree", "add", "-q", str(second), "-b", "collide-two", cwd=repo)
        assert wp.write_marker(first, "item-w")
        assert wp.write_marker(second, "item-z")
        shutil.rmtree(second)

        assert self._prunable_targets(self._inspect(repo, "item-z", tmp_path)) == [
            str(second)
        ]
        warnings: list[str] = []
        self._inspect(repo, "item-z", tmp_path, warnings)
        assert warnings == []

    def test_collision_suffixed_admin_id_is_attributed_by_branch(
        self, tmp_path: Path
    ) -> None:
        """No markers at all: the collision-suffixed record is attributed by
        its own branch line."""
        repo = _init_repo(tmp_path / "proj")
        first = tmp_path / "x" / "proj-shared"
        second = tmp_path / "y" / "proj-shared"
        first.parent.mkdir()
        second.parent.mkdir()
        _git("worktree", "add", "-q", str(first), "-b", "collide-one", cwd=repo)
        _git("worktree", "add", "-q", str(second), "-b", "item-z", cwd=repo)
        shutil.rmtree(second)

        assert self._prunable_targets(self._inspect(repo, "item-z", tmp_path)) == [
            str(second)
        ]

    def test_unreadable_backpointer_falls_back_to_the_branch(
        self, tmp_path: Path
    ) -> None:
        """With no readable back-pointer the marker cannot be found, so the
        branch line decides — and it still refuses the branch's own item. The
        marker deliberately names another item: a lookup that resolved the
        garbage pointer would veto the branch and warn instead."""
        repo = _init_repo(tmp_path / "proj")
        own = tmp_path / "proj-item-g"
        _git("worktree", "add", "-q", str(own), "-b", "item-g", cwd=repo)
        shutil.rmtree(own)
        _marker_file(repo, "proj-item-g").write_text("item-other\n", encoding="utf-8")
        (repo / ".git" / "worktrees" / "proj-item-g" / "gitdir").write_text(
            "garbage\n", encoding="utf-8"
        )

        # git reports the garbage back-pointer as the record's own path.
        assert self._prunable_targets(self._inspect(repo, "item-g", tmp_path)) == [
            "garbage"
        ]

    def test_unresolvable_backpointer_never_reads_another_checkouts_marker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A basename collision plus an unusable back-pointer must not turn the
        *other* checkout's marker into a refusal for this item: the record has
        no marker of its own, so only its branch line counts."""
        repo = _init_repo(tmp_path / "proj")
        first = tmp_path / "x" / "proj-shared"
        second = tmp_path / "y" / "proj-shared"
        first.parent.mkdir()
        second.parent.mkdir()
        _git("worktree", "add", "-q", str(first), "-b", "item-a", cwd=repo)
        _git("worktree", "add", "-q", str(second), "-b", "scratch", cwd=repo)
        assert wp.write_marker(first, "item-a")
        (repo / ".git" / "worktrees" / "proj-shared1" / "gitdir").write_text(
            "../../y/proj-shared/.git\n", encoding="utf-8"
        )
        payload = _porcelain(
            f"worktree {repo}",
            "HEAD abc",
            "branch refs/heads/main",
            "",
            f"worktree {first}",
            "HEAD def",
            "branch refs/heads/item-a",
            "",
            f"worktree {second}",
            "HEAD ghi",
            "branch refs/heads/scratch",
            "prunable gitdir file points to non-existent location",
            "",
        )
        _inject_worktree_list(payload, monkeypatch)

        # Item A is attributed by the *healthy* first worktree; the second
        # record's basename collides with it but says nothing about item A.
        assert str(second) not in self._prunable_targets(
            self._inspect(repo, "item-a", tmp_path)
        )

    def test_foreign_marker_prunable_never_suppresses_the_slug_branch(
        self, tmp_path: Path
    ) -> None:
        """Marker precedence covers the prunable problem only. A prunable
        record marked for another item on the slug's own branch must not stop
        the surviving-branch merge check from refusing unmerged work."""
        repo = _init_repo(tmp_path / "proj")
        shared = tmp_path / "proj-item-b"
        _git("worktree", "add", "-q", str(shared), "-b", "item-b", cwd=repo)
        assert wp.write_marker(shared, "item-other")
        # Divergent commit on item-b, so the surviving branch is unmerged.
        _git("commit", "-q", "--allow-empty", "-m", "item-b work", cwd=shared)
        shutil.rmtree(shared)

        out = self._inspect(repo, "item-b", tmp_path)
        assert self._prunable_targets(out) == []
        assert any(
            i.source == "branch" and i.problem is None and i.head_ancestor_of_default is False
            for i in out
        ), out

    def test_foreign_marker_prunable_with_a_merged_slug_branch_stays_a_warning(
        self, tmp_path: Path
    ) -> None:
        """The merged half of the same interaction: with nothing unmerged,
        the marker-foreign prunable record is only a warning and the close
        proceeds."""
        repo = _init_repo(tmp_path / "proj")
        shared = tmp_path / "proj-item-b"
        _git("worktree", "add", "-q", str(shared), "-b", "item-b", cwd=repo)
        assert wp.write_marker(shared, "item-other")
        shutil.rmtree(shared)

        out = self._inspect(repo, "item-b", tmp_path)
        assert self._prunable_targets(out) == []
        assert [i.problem for i in out if i.problem] == []
        warnings: list[str] = []
        self._inspect(repo, "item-b", tmp_path, warnings)
        assert len(warnings) == 1
        assert str(shared) in warnings[0]

    def test_prunable_record_without_branch_line_is_attributed_by_marker(
        self, tmp_path: Path
    ) -> None:
        """A detached worktree carries no branch line; its marker is the only
        evidence, and it must still refuse when it names the item."""
        repo = _init_repo(tmp_path / "proj")
        own = tmp_path / "proj-detached"
        _git("worktree", "add", "-q", "--detach", str(own), cwd=repo)
        assert wp.write_marker(own, "item-d")
        shutil.rmtree(own)

        assert self._prunable_targets(self._inspect(repo, "item-d", tmp_path)) == [
            str(own)
        ]

    def test_corrupt_marker_matches_the_healthy_paths_outcome(
        self, tmp_path: Path
    ) -> None:
        """An invalid marker is no marker: the branch decides, exactly as for a
        healthy worktree — refuse when the branch attributes, warn otherwise."""
        repo = _init_repo(tmp_path / "proj")
        on_own_branch = tmp_path / "proj-item-a"
        on_foreign_branch = tmp_path / "proj-item-b"
        _git("worktree", "add", "-q", str(on_own_branch), "-b", "item-a", cwd=repo)
        _git("worktree", "add", "-q", str(on_foreign_branch), "-b", "item-b", cwd=repo)
        _marker_file(repo, "proj-item-a").write_text("item-a\nextra\n", encoding="utf-8")
        _marker_file(repo, "proj-item-b").write_text("item-b\nextra\n", encoding="utf-8")
        shutil.rmtree(on_own_branch)
        shutil.rmtree(on_foreign_branch)

        out = self._inspect(repo, "item-a", tmp_path)
        assert self._prunable_targets(out) == [str(on_own_branch)]

        warnings: list[str] = []
        self._inspect(repo, "item-a", tmp_path, warnings)
        assert len(warnings) == 1
        assert str(on_foreign_branch) in warnings[0]
