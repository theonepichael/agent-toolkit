#!/usr/bin/env python3
"""Integration tests for work_tracker.py integration-merge.

Tests that integration-branch work is merged through a temporary worktree,
updating the target integration branch without touching the main checkout's
HEAD or branch.
"""

import json
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys_path = str(REPO_ROOT / "agent-scripts")
import sys
if sys_path not in sys.path:
    sys.path.insert(0, sys_path)

import cli_common
import work_tracker_impl
import worktree
import test_bootstrap

pytestmark = pytest.mark.allow_real_subprocess


def _git(*args: str, cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _init_repo(path: Path, branch: str = "main") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", "-b", branch, ".", cwd=path)
    _git("config", "user.email", "t@example.invalid", cwd=path)
    _git("config", "user.name", "t", cwd=path)
    _git("config", "gc.auto", "0", cwd=path)
    _git("config", "maintenance.auto", "false", cwd=path)
    (path / "f.txt").write_text("initial\n")
    _git("add", "f.txt", cwd=path)
    _git("commit", "-q", "-m", "init", cwd=path)
    return path


def _create_item(slug: str, integration_branch: str | None, related_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    item = {
        "id": slug,
        "summary": "test item",
        "status": "in-progress",
        "related_files": [{"path": str(related_path)}],
    }
    if integration_branch is not None:
        item["integration_branch"] = integration_branch
    monkeypatch.setattr(work_tracker_impl, "load_items", lambda: [item])
    monkeypatch.setattr(work_tracker_impl, "load_pending", lambda: [])


class _Args:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)
        for k in ("quiet", "verbose", "push", "repo", "branch"):
            if k not in kwargs:
                setattr(self, k, False if k in ("quiet", "verbose", "push") else None)


def test_integration_merge_merges_without_touching_main_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    # Create integration branch 'release-1' pointing at initial commit
    _git("branch", "release-1", cwd=repo)
    # Create feature branch 'atk-my-feature'
    _git("branch", "atk-my-feature", "release-1", cwd=repo)
    # Commit to feature branch in a separate worktree
    feat_wt = tmp_path / "feat-wt"
    _git("worktree", "add", "-q", str(feat_wt), "atk-my-feature", cwd=repo)
    (feat_wt / "feat.txt").write_text("feature work\n")
    _git("add", "feat.txt", cwd=feat_wt)
    _git("commit", "-q", "-m", "feat: my work", cwd=feat_wt)
    _git("worktree", "remove", str(feat_wt), cwd=repo)

    # Note the main checkout's branch and HEAD before merge
    main_branch_before = _git("branch", "--show-current", cwd=repo)
    main_head_before = _git("rev-parse", "HEAD", cwd=repo)
    assert main_branch_before == "main"

    _create_item("atk-my-feature", "release-1", repo / "f.txt", monkeypatch)

    # Run integration-merge
    args = _Args(id="atk-my-feature", repo=str(repo))
    work_tracker_impl.cmd_integration_merge(args)

    # Verify main checkout's branch and HEAD are UNTOUCHED
    assert _git("branch", "--show-current", cwd=repo) == main_branch_before
    assert _git("rev-parse", "HEAD", cwd=repo) == main_head_before

    # Verify release-1 now has the feature commit and is a merge commit (--no-ff)
    rel_log = _git("log", "--oneline", "release-1", cwd=repo)
    assert "feat: my work" in rel_log
    parents = _git("rev-list", "--parents", "-n", "1", "release-1", cwd=repo).split()
    assert len(parents) == 3  # [commit_sha, parent1_sha, parent2_sha]


def test_integration_merge_refuses_when_no_integration_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    _create_item("atk-no-int-branch", None, repo / "f.txt", monkeypatch)

    args = _Args(id="atk-no-int-branch", repo=str(repo))
    with pytest.raises(SystemExit) as exc:
        work_tracker_impl.cmd_integration_merge(args)
    assert exc.value.code == 1


def test_integration_merge_fails_when_git_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A hung git must fail the merge with an error, never stall it.

    Repo discovery is stubbed out of the way so this exercises the command's
    own git calls: every one of them has to carry a finite timeout, and a
    TimeoutExpired has to reach the error exit.
    """
    repo = _init_repo(tmp_path / "repo")
    _git("branch", "release-1", cwd=repo)
    feat_wt = tmp_path / "feat-wt"
    _git("worktree", "add", "-q", "-b", "atk-timeout", str(feat_wt), "release-1", cwd=repo)
    (feat_wt / "feat.txt").write_text("feature work\n")
    _git("add", "feat.txt", cwd=feat_wt)
    _git("commit", "-q", "-m", "feat: timeout item", cwd=feat_wt)
    _git("worktree", "remove", str(feat_wt), cwd=repo)
    _create_item("atk-timeout", "release-1", repo / "f.txt", monkeypatch)
    monkeypatch.setattr(worktree, "find_repo_for_path", lambda p: repo)

    seen: list[float] = []
    real_run = subprocess.run

    def fake_run(argv, *args, **kwargs):
        if argv and argv[0] == "git":
            timeout = kwargs.get("timeout")
            assert timeout is not None, f"unbounded git call: {argv}"
            seen.append(timeout)
            raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    args = _Args(id="atk-timeout", repo=str(repo))
    with pytest.raises(SystemExit) as exc:
        work_tracker_impl.cmd_integration_merge(args)
    assert exc.value.code == 1
    assert seen
    assert "not found" in capsys.readouterr().err

    # Positive control: with git answering again the same merge completes, so
    # the error above was the timeout and not a broken fixture.
    monkeypatch.setattr(subprocess, "run", real_run)
    work_tracker_impl.cmd_integration_merge(_Args(id="atk-timeout", repo=str(repo)))
    assert "atk-timeout" in _git("log", "--oneline", "release-1", cwd=repo)


def test_integration_merge_with_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Bare origin
    bare = tmp_path / "origin.git"
    _git("init", "--bare", str(bare), cwd=tmp_path)

    # Local clone
    repo = _init_repo(tmp_path / "local")
    _git("remote", "add", "origin", str(bare), cwd=repo)
    _git("push", "-u", "origin", "main", cwd=repo)
    _git("branch", "release-1", cwd=repo)
    _git("push", "-u", "origin", "release-1", cwd=repo)

    # Feature branch
    _git("branch", "atk-push-feat", "release-1", cwd=repo)
    feat_wt = tmp_path / "push-wt"
    _git("worktree", "add", "-q", str(feat_wt), "atk-push-feat", cwd=repo)
    (feat_wt / "push.txt").write_text("pushed\n")
    _git("add", "push.txt", cwd=feat_wt)
    _git("commit", "-q", "-m", "feat: push me", cwd=feat_wt)
    _git("worktree", "remove", str(feat_wt), cwd=repo)

    _create_item("atk-push-feat", "release-1", repo / "f.txt", monkeypatch)

    args = _Args(id="atk-push-feat", repo=str(repo), push=True)
    work_tracker_impl.cmd_integration_merge(args)

    # Verify origin has the commit on release-1
    bare_log = _git("log", "--oneline", "release-1", cwd=bare)
    assert "feat: push me" in bare_log


def test_integration_merge_already_merged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    repo = _init_repo(tmp_path / "repo")
    _git("branch", "release-1", cwd=repo)
    _create_item("atk-already", "release-1", repo / "f.txt", monkeypatch)

    args = _Args(id="atk-already", repo=str(repo), branch="main")
    work_tracker_impl.cmd_integration_merge(args)
    captured = capsys.readouterr()
    assert "already merged" in captured.out


def test_integration_merge_conflict_aborts_and_cleans_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    _git("branch", "release-1", cwd=repo)

    # Make conflicting change on release-1 via worktree
    rel_wt = tmp_path / "rel-wt"
    _git("worktree", "add", "-q", str(rel_wt), "release-1", cwd=repo)
    (rel_wt / "f.txt").write_text("conflict branch 1\n")
    _git("add", "f.txt", cwd=rel_wt)
    _git("commit", "-q", "-m", "rel commit", cwd=rel_wt)
    _git("worktree", "remove", str(rel_wt), cwd=repo)

    # Feature branch with conflict
    _git("branch", "atk-conflict-feat", "main", cwd=repo)
    feat_wt = tmp_path / "feat-wt"
    _git("worktree", "add", "-q", str(feat_wt), "atk-conflict-feat", cwd=repo)
    (feat_wt / "f.txt").write_text("conflict branch 2\n")
    _git("add", "f.txt", cwd=feat_wt)
    _git("commit", "-q", "-m", "feat commit", cwd=feat_wt)
    _git("worktree", "remove", str(feat_wt), cwd=repo)

    _create_item("atk-conflict-feat", "release-1", repo / "f.txt", monkeypatch)

    args = _Args(id="atk-conflict-feat", repo=str(repo))
    with pytest.raises(SystemExit) as exc:
        work_tracker_impl.cmd_integration_merge(args)
    assert exc.value.code == 1

    # Check that no temporary worktrees remain
    worktrees = _git("worktree", "list", cwd=repo)
    assert "merge-release-1" not in worktrees


def test_integration_merge_resolves_repo_from_related_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    _git("branch", "release-1", cwd=repo)
    _git("branch", "atk-auto-repo", "release-1", cwd=repo)

    _create_item("atk-auto-repo", "release-1", repo / "f.txt", monkeypatch)

    # Note: repo is NOT passed in args, inferred from related_files
    args = _Args(id="atk-auto-repo")
    work_tracker_impl.cmd_integration_merge(args)


def test_integration_merge_refuses_when_target_branch_checked_out_in_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    repo = _init_repo(tmp_path / "repo")
    _git("branch", "release-1", cwd=repo)
    _git("branch", "atk-feat", "release-1", cwd=repo)

    # Check out release-1 in a worktree
    rel_wt = tmp_path / "rel-wt"
    _git("worktree", "add", "-q", str(rel_wt), "release-1", cwd=repo)

    _create_item("atk-feat", "release-1", repo / "f.txt", monkeypatch)

    args = _Args(id="atk-feat", repo=str(repo))
    with pytest.raises(SystemExit) as exc:
        work_tracker_impl.cmd_integration_merge(args)
    assert exc.value.code == 1

    captured = capsys.readouterr()
    assert "currently checked out in a worktree" in captured.err
    assert "desync" in captured.err


def test_integration_merge_fails_on_concurrent_ref_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    repo = _init_repo(tmp_path / "repo")
    _git("branch", "release-1", cwd=repo)
    _git("branch", "atk-concurrent-feat", "release-1", cwd=repo)

    # Commit to feature branch via worktree
    feat_wt = tmp_path / "feat-wt"
    _git("worktree", "add", "-q", str(feat_wt), "atk-concurrent-feat", cwd=repo)
    (feat_wt / "feat.txt").write_text("feature work\n")
    _git("add", "feat.txt", cwd=feat_wt)
    _git("commit", "-q", "-m", "feat: work", cwd=feat_wt)
    _git("worktree", "remove", str(feat_wt), cwd=repo)

    _create_item("atk-concurrent-feat", "release-1", repo / "f.txt", monkeypatch)

    # Monkeypatch the shared runner so right after merge (in tmp_dir), release-1
    # in repo_root moves!
    (repo / "other.txt").write_text("concurrent\n")
    _git("add", "other.txt", cwd=repo)
    _git("commit", "-q", "-m", "concurrent commit", cwd=repo)

    orig_run_git = cli_common.run_git

    def hooked_run_git(args, *, cwd=None, timeout=None, text=True):
        res = orig_run_git(
            args,
            cwd=cwd,
            timeout=(
                timeout if timeout is not None else cli_common.GIT_DEFAULT_TIMEOUT_SECONDS
            ),
            text=text,
        )
        if args[0] == "merge":
            # Concurrently advance release-1 in repo_root to the new commit
            subprocess.run(
                ["git", "branch", "-f", "release-1", "HEAD"],
                cwd=repo,
                check=True,
                capture_output=True,
            )
        return res

    monkeypatch.setattr(cli_common, "run_git", hooked_run_git)

    args = _Args(id="atk-concurrent-feat", repo=str(repo))
    with pytest.raises(SystemExit) as exc:
        work_tracker_impl.cmd_integration_merge(args)
    assert exc.value.code == 1

    captured = capsys.readouterr()
    assert "error updating branch 'release-1'" in captured.err


# ── fail-closed prechecks ─────────────────────────────────────────────────────
#
# Each precheck in cmd_integration_merge that can fail or time out must end the
# command instead of falling through with whatever a dead git happens to look
# like. One case per call site, driven by a fake git at the shared runner seam
# (no real failure, no sleeping).


def _run_with_failing_git(
    monkeypatch: pytest.MonkeyPatch,
    *,
    failing_argv: list[str],
    mode: str,
    failing_cwd: Path | None = None,
    match_tmp_worktree: bool = False,
) -> tuple[list[tuple[list[str], Path | None]], list[int]]:
    """Run ``integration-merge`` with exactly one git call injected to fail.

    ``mode`` is ``"error"`` (git exits 128 with stderr), ``"timeout"`` (the
    runner gives up and returns ``None``), ``"empty"`` (exit 0 but a blank line
    on stdout) or ``"silent"`` (exit 128, an OID on stdout, nothing on stderr).
    The injection fires on exact argv equality plus a cwd match: ``failing_cwd``
    when given, or — with ``match_tmp_worktree`` — the temporary worktree the
    run itself created, captured from its ``worktree add`` call. Returns the
    recorded ``(argv, cwd)`` calls and a one-element injection counter, so a
    test can prove its injection actually fired instead of passing on a merge
    that simply succeeded.
    """
    calls: list[tuple[list[str], Path | None]] = []
    injected: list[int] = []
    temp_worktrees: list[Path] = []
    real_run_git = cli_common.run_git

    def fake_run_git(args, *, cwd=None, timeout=None, text=True):
        argv = [str(a) for a in args]
        cwd_path = Path(cwd) if cwd is not None else None
        calls.append((argv, cwd_path))
        if argv[0:2] == ["worktree", "add"] and "--detach" in argv:
            temp_worktrees.append(Path(argv[argv.index("--detach") + 1]))
        if match_tmp_worktree:
            cwd_matches = bool(temp_worktrees) and cwd_path == temp_worktrees[0]
        else:
            cwd_matches = failing_cwd is None or cwd_path == failing_cwd
        if argv == failing_argv and cwd_matches:
            injected.append(1)
            if mode == "timeout":
                return None
            if mode == "empty":
                return subprocess.CompletedProcess(
                    ["git", *argv], 0, stdout=" \n", stderr=""
                )
            if mode == "silent":
                # Non-zero with a well-formed OID and nothing on stderr: the
                # status must be what fails it, and the message must say so
                # rather than reporting "printed nothing".
                return subprocess.CompletedProcess(
                    ["git", *argv],
                    128,
                    stdout="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef\n",
                    stderr="",
                )
            # A stale but well-formed OID on stdout, so the status check is
            # exercised on its own: a regression that ignored the return code
            # would hand this ref to update-ref and fail the assertion.
            return subprocess.CompletedProcess(
                ["git", *argv],
                128,
                stdout="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef\n",
                stderr="simulated git failure",
            )
        return real_run_git(
            args,
            cwd=cwd,
            timeout=(
                timeout
                if timeout is not None
                else cli_common.GIT_DEFAULT_TIMEOUT_SECONDS
            ),
            text=text,
        )

    monkeypatch.setattr(cli_common, "run_git", fake_run_git)
    return calls, injected


def _ref_or_none(repo: Path, ref: str) -> str | None:
    """Resolve ``ref`` without raising, unlike the module's ``_git`` helper."""
    result = subprocess.run(
        ["git", "rev-parse", "--verify", ref],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _repo_with_feature(tmp_path: Path) -> Path:
    """A repo whose ``atk-x`` branch carries one commit ``release-1`` lacks."""
    repo = _init_repo(tmp_path / "repo")
    _git("branch", "release-1", cwd=repo)
    _git("branch", "atk-x", "release-1", cwd=repo)
    feat_wt = tmp_path / "feat-wt"
    _git("worktree", "add", "-q", str(feat_wt), "atk-x", cwd=repo)
    (feat_wt / "feat.txt").write_text("feature work\n")
    _git("add", "feat.txt", cwd=feat_wt)
    _git("commit", "-q", "-m", "feat: work", cwd=feat_wt)
    _git("worktree", "remove", str(feat_wt), cwd=repo)
    return repo


def _repo_with_remote_only_branch(tmp_path: Path, remote_branch: str) -> tuple[Path, Path]:
    """A clone where ``remote_branch`` exists only as ``origin/<branch>``."""
    bare = tmp_path / "origin.git"
    _git("init", "--bare", str(bare), cwd=tmp_path)
    repo = _init_repo(tmp_path / "local")
    _git("remote", "add", "origin", str(bare), cwd=repo)
    _git("branch", "release-1", cwd=repo)
    _git("branch", "atk-x", cwd=repo)
    for name in ("main", "release-1", "atk-x"):
        _git("push", "origin", f"refs/heads/{name}:refs/heads/{name}", cwd=repo)
    _git("fetch", "origin", cwd=repo)
    # Both tracking refs, not just the one whose local branch goes away: each
    # case depends on the *other* ref resolving too.
    for name in ("release-1", "atk-x"):
        assert _ref_or_none(repo, f"refs/remotes/origin/{name}") is not None
    assert _ref_or_none(repo, f"refs/remotes/origin/{remote_branch}") is not None
    _git("branch", "-D", remote_branch, cwd=repo)
    assert _ref_or_none(repo, f"refs/heads/{remote_branch}") is None
    return repo, bare


def _assert_fails_closed(
    exc_info: pytest.ExceptionInfo[SystemExit],
    calls: list[tuple[list[str], Path | None]],
    injected: list[int],
    capsys: pytest.CaptureFixture,
    *,
    token: str,
) -> str:
    assert injected == [1], "the injected git failure never fired"
    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert token in err, f"expected {token!r} to name the failed git command in: {err}"
    assert all(argv[0] != "update-ref" for argv, _cwd in calls), "update-ref ran"
    return err


@pytest.mark.parametrize("mode", ["error", "timeout"])
def test_integration_merge_fails_closed_when_source_branch_creation_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    mode: str,
) -> None:
    repo, _bare = _repo_with_remote_only_branch(tmp_path, "atk-x")
    _create_item("atk-x", "release-1", repo / "f.txt", monkeypatch)
    remote_before = _ref_or_none(repo, "refs/remotes/origin/atk-x")
    target_before = _ref_or_none(repo, "refs/heads/release-1")

    calls, injected = _run_with_failing_git(
        monkeypatch,
        failing_argv=["branch", "atk-x", "origin/atk-x"],
        mode=mode,
        failing_cwd=repo,
    )
    with pytest.raises(SystemExit) as exc:
        work_tracker_impl.cmd_integration_merge(_Args(id="atk-x", repo=str(repo)))

    _assert_fails_closed(exc, calls, injected, capsys, token="git branch atk-x origin/atk-x")
    assert _ref_or_none(repo, "refs/heads/atk-x") is None
    assert _ref_or_none(repo, "refs/remotes/origin/atk-x") == remote_before
    assert _ref_or_none(repo, "refs/heads/release-1") == target_before


@pytest.mark.parametrize("mode", ["error", "timeout"])
def test_integration_merge_fails_closed_when_target_branch_creation_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    mode: str,
) -> None:
    repo, _bare = _repo_with_remote_only_branch(tmp_path, "release-1")
    _create_item("atk-x", "release-1", repo / "f.txt", monkeypatch)
    remote_before = _ref_or_none(repo, "refs/remotes/origin/release-1")

    calls, injected = _run_with_failing_git(
        monkeypatch,
        failing_argv=["branch", "release-1", "origin/release-1"],
        mode=mode,
        failing_cwd=repo,
    )
    with pytest.raises(SystemExit) as exc:
        work_tracker_impl.cmd_integration_merge(_Args(id="atk-x", repo=str(repo)))

    _assert_fails_closed(exc, calls, injected, capsys, token="git branch release-1 origin/release-1")
    assert _ref_or_none(repo, "refs/heads/release-1") is None
    assert _ref_or_none(repo, "refs/remotes/origin/release-1") == remote_before


@pytest.mark.parametrize("mode", ["error", "timeout"])
def test_integration_merge_fails_closed_when_worktree_list_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    mode: str,
) -> None:
    repo = _repo_with_feature(tmp_path)
    target_before = _git("rev-parse", "refs/heads/release-1", cwd=repo)
    _create_item("atk-x", "release-1", repo / "f.txt", monkeypatch)

    calls, injected = _run_with_failing_git(
        monkeypatch,
        failing_argv=["worktree", "list", "--porcelain"],
        mode=mode,
        failing_cwd=repo,
    )
    with pytest.raises(SystemExit) as exc:
        work_tracker_impl.cmd_integration_merge(_Args(id="atk-x", repo=str(repo)))

    _assert_fails_closed(
        exc, calls, injected, capsys, token="git worktree list --porcelain"
    )
    assert _git("rev-parse", "refs/heads/release-1", cwd=repo) == target_before


@pytest.mark.parametrize("mode", ["error", "timeout"])
def test_integration_merge_fails_closed_when_merge_base_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    mode: str,
) -> None:
    repo = _repo_with_feature(tmp_path)
    target_before = _git("rev-parse", "refs/heads/release-1", cwd=repo)
    _create_item("atk-x", "release-1", repo / "f.txt", monkeypatch)

    calls, injected = _run_with_failing_git(
        monkeypatch,
        failing_argv=["merge-base", "--is-ancestor", "atk-x", "release-1"],
        mode=mode,
        failing_cwd=repo,
    )
    with pytest.raises(SystemExit) as exc:
        work_tracker_impl.cmd_integration_merge(_Args(id="atk-x", repo=str(repo)))

    _assert_fails_closed(
        exc, calls, injected, capsys, token="git merge-base --is-ancestor"
    )
    assert _git("rev-parse", "refs/heads/release-1", cwd=repo) == target_before


@pytest.mark.parametrize("mode", ["error", "timeout", "empty", "silent"])
def test_integration_merge_fails_closed_when_merged_head_is_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    mode: str,
) -> None:
    repo = _repo_with_feature(tmp_path)
    target_before = _git("rev-parse", "refs/heads/release-1", cwd=repo)
    _create_item("atk-x", "release-1", repo / "f.txt", monkeypatch)

    calls, injected = _run_with_failing_git(
        monkeypatch,
        failing_argv=["rev-parse", "HEAD"],
        mode=mode,
        match_tmp_worktree=True,
    )
    with pytest.raises(SystemExit) as exc:
        work_tracker_impl.cmd_integration_merge(_Args(id="atk-x", repo=str(repo)))

    err = _assert_fails_closed(
        exc, calls, injected, capsys, token="git rev-parse HEAD"
    )
    if mode == "silent":
        assert "exited 128" in err
        assert "printed nothing" not in err
    assert _git("rev-parse", "refs/heads/release-1", cwd=repo) == target_before

    # The only such call is the one inside the temporary merge worktree, and
    # exiting there must still leave the worktree cleaned up.
    injected_cwds = [cwd for argv, cwd in calls if argv == ["rev-parse", "HEAD"]]
    assert len(injected_cwds) == 1
    tmp_cwd = injected_cwds[0]
    assert tmp_cwd is not None and tmp_cwd != repo
    assert tmp_cwd.name.startswith("merge-release-1-")
    assert not tmp_cwd.exists()
    assert len(_git("worktree", "list", cwd=repo).splitlines()) == 1


def test_integration_merge_conflict_exits_merge_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A real merge conflict ends with one ``merge-conflict`` footer, exit 1."""
    repo = _init_repo(tmp_path / "repo")
    _git("branch", "release-1", cwd=repo)
    _git("branch", "atk-conflict", "release-1", cwd=repo)
    feat_wt = tmp_path / "feat-wt"
    _git("worktree", "add", "-q", str(feat_wt), "atk-conflict", cwd=repo)
    # Release and feature each change the same line, so the merge conflicts.
    _git("checkout", "-q", "release-1", cwd=repo)
    (repo / "f.txt").write_text("release side\n")
    _git("add", "f.txt", cwd=repo)
    _git("commit", "-q", "-m", "release change", cwd=repo)
    _git("checkout", "-q", "main", cwd=repo)
    (feat_wt / "f.txt").write_text("feature side\n")
    _git("add", "f.txt", cwd=feat_wt)
    _git("commit", "-q", "-m", "feature change", cwd=feat_wt)

    _create_item("atk-conflict", "release-1", repo / "f.txt", monkeypatch)
    monkeypatch.setattr(
        sys,
        "argv",
        ["work_tracker.py", "integration-merge", "atk-conflict", "--repo", str(repo)],
    )
    with pytest.raises(SystemExit) as exc:
        work_tracker_impl.main()
    assert exc.value.code == 1
    assert exc.value.state == "merge-conflict"
    err = capsys.readouterr().err
    assert err.rstrip("\n").endswith("[work_tracker] reason=merge-conflict")
    assert err.count("reason=") == 1
