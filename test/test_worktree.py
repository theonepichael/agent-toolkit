#!/usr/bin/env python3
"""Tests for agent-scripts/worktree.py."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "agent-scripts"))

import cli_common  # noqa: E402 — must follow sys.path.insert above
import worktree  # noqa: E402 — must follow sys.path.insert above


def _init_repo(path: Path, *, init: bool = True) -> Path:
    """Initialize a git repository in path with an initial commit.

    With ``init=False``, skip ``git init`` and directory creation and only
    configure the repository and commit an initial README -- for a worktree
    added to an existing repository (a bare repo, or a --separate-git-dir
    checkout).
    """
    if init:
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "-b", "main", str(path)], check=True, capture_output=True
        )
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test User"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
    # Disable git's background maintenance -- it can create/remove a
    # maintenance.lock file well after commit returns. Confirmed live in CI
    # (2026-09-18) racing an explicit shutil.rmtree() teardown elsewhere in
    # this repo (test_bundle_drift_check.py); this repo's own tests use
    # pytest's tmp_path here instead, so the same immediate race is less
    # likely, but the config costs nothing and removes the class of risk.
    subprocess.run(["git", "-C", str(path), "config", "gc.auto", "0"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "maintenance.auto", "false"], check=True)
    readme = path / "README.md"
    readme.write_text("# Test Repo\n")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "initial commit"], check=True)
    return path


@pytest.mark.allow_real_subprocess  # runs git commands against temporary repos in tmp_path
class TestWorktree:
    def test_explicit_repo_and_branch_zero_backlog_dependency(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "my-repo")
        config = worktree.resolve_worktree_config(
            repo=repo,
            branch="feat-test",
        )
        assert config.repo == repo.resolve()
        assert config.branch == "feat-test"
        expected_dest = tmp_path / "my-repo-feat-test"
        assert config.worktree_path == expected_dest.resolve()

        result = worktree.create_and_bootstrap_worktree(config)
        assert result.worktree_path == expected_dest.resolve()
        assert result.branch == "feat-test"
        assert not result.reused
        assert expected_dest.is_dir()
        assert (expected_dest / ".git").is_file()

        # Check branch in worktree
        branch_out = subprocess.run(
            ["git", "-C", str(expected_dest), "branch", "--show-current"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert branch_out == "feat-test"

    def test_backlog_item_resolution_via_related_files(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "proj")
        item_file = repo / "src" / "code.py"
        item_file.parent.mkdir(parents=True, exist_ok=True)
        item_file.write_text("print('hello')\n")

        items_data = {
            "schema_version": 2,
            "items": [
                {
                    "id": "proj-new-feature",
                    "created": "2026-09-10",
                    "updated": "2026-09-10",
                    "status": "open",
                    "summary": "Do something",
                    "category": "feat",
                    "blocked_by": [],
                    "related_files": [{"path": str(item_file)}],
                    "context": "ctx",
                    "next_steps": "steps",
                }
            ],
        }
        backlog_file = tmp_path / "items.json"
        backlog_file.write_text(json.dumps(items_data))

        config = worktree.resolve_worktree_config(
            "proj-new-feature",
            items_path=backlog_file,
            skip_bootstrap=True,
        )
        assert config.repo == repo.resolve()
        assert config.branch == "proj-new-feature"
        assert config.worktree_path == (tmp_path / "proj-proj-new-feature").resolve()

        result = worktree.create_and_bootstrap_worktree(config)
        assert result.worktree_path.exists()
        assert not result.reused

    def test_backlog_item_worktree_stamps_provenance_marker(
        self, tmp_path: Path
    ) -> None:
        """worktree.py <slug> stamps $(git rev-parse --git-dir)/devstatus_item
        so guard_rails can attribute the worktree even after a branch rename."""
        import worktree_provenance

        repo = _init_repo(tmp_path / "proj-mark")
        (repo / "code.py").write_text("x\n")
        subprocess.run(["git", "-C", str(repo), "add", "code.py"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-qm", "code"], check=True
        )
        items = {
            "schema_version": 2,
            "items": [
                {
                    "id": "marked-item",
                    "status": "in-progress",
                    "summary": "s",
                    "related_files": [{"path": str(repo / "code.py")}],
                }
            ],
        }
        backlog_file = tmp_path / "items.json"
        backlog_file.write_text(json.dumps(items))
        config = worktree.resolve_worktree_config(
            "marked-item", items_path=backlog_file, skip_bootstrap=True
        )
        assert config.slug == "marked-item"
        worktree.create_and_bootstrap_worktree(config)
        wt = tmp_path / "proj-mark-marked-item"
        assert worktree_provenance.read_marker_for_worktree(wt) == "marked-item"

    def test_repo_flag_with_backlog_item_still_stamps(self, tmp_path: Path) -> None:
        """`worktree.py <item> --repo <repo>` — documented answer for
        multi-repo items — must still resolve the slug and stamp."""
        import worktree_provenance

        repo = _init_repo(tmp_path / "two-repo")
        (repo / "code.py").write_text("x\n")
        subprocess.run(["git", "-C", str(repo), "add", "code.py"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-qm", "code"], check=True
        )
        items = {
            "schema_version": 2,
            "items": [
                {
                    "id": "multi-repo-item",
                    "status": "in-progress",
                    "summary": "s",
                    "related_files": [{"path": str(repo / "code.py")}],
                }
            ],
        }
        backlog_file = tmp_path / "items.json"
        backlog_file.write_text(json.dumps(items))
        config = worktree.resolve_worktree_config(
            "multi-repo-item",
            repo=repo,
            items_path=backlog_file,
            skip_bootstrap=True,
        )
        assert config.slug == "multi-repo-item"
        worktree.create_and_bootstrap_worktree(config)
        wt = tmp_path / "two-repo-multi-repo-item"
        assert worktree_provenance.read_marker_for_worktree(wt) == "multi-repo-item"

    def test_explicit_repo_and_branch_writes_no_marker(self, tmp_path: Path) -> None:
        """Ad-hoc --repo/--branch work (no backlog item) gets no marker —
        the write path stays attributed by branch==slug only."""
        import worktree_provenance

        repo = _init_repo(tmp_path / "adhoc")
        config = worktree.resolve_worktree_config(
            repo=repo, branch="adhoc-branch", skip_bootstrap=True
        )
        assert config.slug is None
        worktree.create_and_bootstrap_worktree(config)
        wt = tmp_path / "adhoc-adhoc-branch"
        assert worktree_provenance.read_marker_for_worktree(wt) is None

    def test_reuse_rewrites_marker_idempotently(self, tmp_path: Path) -> None:
        """Second run on the same item's worktree (reuse path) keeps the
        marker — the retag lifecycle."""
        import worktree_provenance

        repo = _init_repo(tmp_path / "reused")
        (repo / "code.py").write_text("x\n")
        subprocess.run(["git", "-C", str(repo), "add", "code.py"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-qm", "code"], check=True
        )
        items = {
            "schema_version": 2,
            "items": [
                {
                    "id": "reused-item",
                    "status": "in-progress",
                    "summary": "s",
                    "related_files": [{"path": str(repo / "code.py")}],
                }
            ],
        }
        backlog_file = tmp_path / "items.json"
        backlog_file.write_text(json.dumps(items))
        config = worktree.resolve_worktree_config(
            "reused-item", items_path=backlog_file, skip_bootstrap=True
        )
        worktree.create_and_bootstrap_worktree(config)
        wt = tmp_path / "reused-reused-item"
        assert worktree_provenance.write_marker(wt, "other") is True
        result2 = worktree.create_and_bootstrap_worktree(config)
        assert result2.reused
        assert worktree_provenance.read_marker_for_worktree(wt) == "reused-item"

    def test_reuse_on_renamed_branch_raises(self, tmp_path: Path) -> None:
        """worktree.py <slug> reuse on a renamed branch raises WorktreeError;
        rerun with --branch <new> is the documented re-stamp path."""
        repo = _init_repo(tmp_path / "renamed-repo")
        (repo / "code.py").write_text("x\n")
        subprocess.run(["git", "-C", str(repo), "add", "code.py"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "code"], check=True)
        items = {
            "schema_version": 2,
            "items": [
                {
                    "id": "renamed-item",
                    "status": "in-progress",
                    "summary": "s",
                    "related_files": [{"path": str(repo / "code.py")}],
                }
            ],
        }
        backlog_file = tmp_path / "items.json"
        backlog_file.write_text(json.dumps(items))
        config = worktree.resolve_worktree_config(
            "renamed-item", items_path=backlog_file, skip_bootstrap=True
        )
        worktree.create_and_bootstrap_worktree(config)
        wt = tmp_path / "renamed-repo-renamed-item"
        subprocess.run(["git", "-C", str(wt), "branch", "-m", "new-branch"], check=True)
        with pytest.raises(worktree.WorktreeError, match="not 'renamed-item'"):
            worktree.create_and_bootstrap_worktree(config)

        # Documented re-stamp path: specify --branch new-branch --dest <path>
        config_restamp = worktree.resolve_worktree_config(
            "renamed-item",
            branch="new-branch",
            dest=wt,
            items_path=backlog_file,
            skip_bootstrap=True,
        )
        result = worktree.create_and_bootstrap_worktree(config_restamp)
        assert result.reused

    def test_marker_write_failure_aborts_before_bootstrap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failure to write the marker raises WorktreeError immediately and
        aborts before bootstrap is run."""
        import worktree_provenance

        repo = _init_repo(tmp_path / "fail-repo")
        (repo / "code.py").write_text("x\n")
        subprocess.run(["git", "-C", str(repo), "add", "code.py"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "code"], check=True)
        items = {
            "schema_version": 2,
            "items": [
                {
                    "id": "fail-item",
                    "status": "in-progress",
                    "summary": "s",
                    "related_files": [{"path": str(repo / "code.py")}],
                }
            ],
        }
        backlog_file = tmp_path / "items.json"
        backlog_file.write_text(json.dumps(items))
        config = worktree.resolve_worktree_config(
            "fail-item", items_path=backlog_file, skip_bootstrap=False
        )

        def mock_write_marker(path, slug):
            raise OSError("disk unwritable")

        bootstrap_called = False

        def mock_bootstrap(path, quiet=False):
            nonlocal bootstrap_called
            bootstrap_called = True
            return True, "cmd", []

        monkeypatch.setattr(worktree_provenance, "write_marker", mock_write_marker)
        monkeypatch.setattr(worktree, "bootstrap_worktree", mock_bootstrap)

        with pytest.raises(worktree.WorktreeError, match="Failed to write provenance marker"):
            worktree.create_and_bootstrap_worktree(config)
        assert not bootstrap_called

    def test_idempotent_reuse_of_existing_worktree(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "repo-reuse")
        config = worktree.resolve_worktree_config(
            repo=repo,
            branch="reuse-branch",
            skip_bootstrap=True,
        )
        result1 = worktree.create_and_bootstrap_worktree(config)
        assert not result1.reused
        assert result1.worktree_path.exists()

        # Second call should reuse without failure
        result2 = worktree.create_and_bootstrap_worktree(config)
        assert result2.reused
        assert result2.worktree_path == result1.worktree_path

    def test_attaches_to_existing_branch(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "repo-branch")
        # Create branch ahead of time
        subprocess.run(
            ["git", "-C", str(repo), "branch", "preexisting-branch"],
            check=True,
        )

        config = worktree.resolve_worktree_config(
            repo=repo,
            branch="preexisting-branch",
            skip_bootstrap=True,
        )
        result = worktree.create_and_bootstrap_worktree(config)
        assert result.worktree_path.exists()
        assert not result.reused

        branch_out = subprocess.run(
            ["git", "-C", str(result.worktree_path), "branch", "--show-current"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert branch_out == "preexisting-branch"

    def test_conflicting_directory_raises_worktree_error(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "repo-conflict")
        dest = tmp_path / "repo-conflict-bad-branch"
        dest.mkdir(parents=True)
        (dest / "some-unrelated-file.txt").write_text("not a git repo")

        config = worktree.resolve_worktree_config(
            repo=repo,
            branch="bad-branch",
            dest=dest,
            skip_bootstrap=True,
        )
        with pytest.raises(worktree.WorktreeError, match="not a git worktree") as exc:
            worktree.create_and_bootstrap_worktree(config)
        assert exc.value.state == "dest-exists"

    def test_different_branch_worktree_raises_worktree_error(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "repo-diff")
        config1 = worktree.resolve_worktree_config(
            repo=repo,
            branch="branch-a",
            skip_bootstrap=True,
        )
        worktree.create_and_bootstrap_worktree(config1)

        # Same destination but asking for branch-b
        config2 = worktree.WorktreeConfig(
            repo=repo.resolve(),
            branch="branch-b",
            worktree_path=config1.worktree_path,
            skip_bootstrap=True,
        )
        with pytest.raises(worktree.WorktreeError, match="not 'branch-b'") as exc:
            worktree.create_and_bootstrap_worktree(config2)
        assert exc.value.state == "dest-exists"

    def test_tier1_repo_bootstrap_script_executed(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "repo-t1")
        scripts_dir = repo / "scripts"
        scripts_dir.mkdir()
        bootstrap = scripts_dir / "bootstrap-worktree.sh"
        log = tmp_path / "bootstrap.log"
        bootstrap.write_text(
            textwrap.dedent(
                f"""\
                #!/usr/bin/env bash
                printf 'ran\\t%s\\n' "$PWD" >> "{log}"
                exit 0
                """
            )
        )
        bootstrap.chmod(0o755)
        subprocess.run(["git", "-C", str(repo), "add", "scripts/bootstrap-worktree.sh"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "add bootstrap script"], check=True)

        config = worktree.resolve_worktree_config(
            repo=repo,
            branch="tier1-branch",
        )
        result = worktree.create_and_bootstrap_worktree(config)
        assert result.bootstrap_executed
        assert log.exists()
        log_content = log.read_text().strip()
        assert log_content == f"ran\t{result.worktree_path}"

    def test_tier1_failing_script_raises_worktree_error(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "repo-t1-fail")
        scripts_dir = repo / "scripts"
        scripts_dir.mkdir()
        bootstrap = scripts_dir / "bootstrap-worktree.sh"
        bootstrap.write_text("#!/usr/bin/env bash\nexit 42\n")
        bootstrap.chmod(0o755)
        subprocess.run(["git", "-C", str(repo), "add", "scripts/bootstrap-worktree.sh"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "add failing bootstrap script"], check=True)

        config = worktree.resolve_worktree_config(
            repo=repo,
            branch="tier1-fail",
        )
        with pytest.raises(worktree.WorktreeError, match="failed with exit code 42") as exc:
            worktree.create_and_bootstrap_worktree(config)
        assert exc.value.state == "bootstrap-failed"

    def test_tier2_lockfile_heuristics_with_stubs(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "repo-t2")
        (repo / "pyproject.toml").write_text("[project]\nname='stub'\n")
        subprocess.run(["git", "-C", str(repo), "add", "pyproject.toml"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "add pyproject"], check=True)

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        log = tmp_path / "tools.log"
        uv_stub = bin_dir / "uv"
        uv_stub.write_text(
            f'#!/usr/bin/env bash\nprintf "uv\\t%s\\t%s\\n" "$PWD" "$*" >> "{log}"\nexit 0\n'
        )
        uv_stub.chmod(0o755)

        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bin_dir}:{old_path}"
        try:
            config = worktree.resolve_worktree_config(
                repo=repo,
                branch="tier2-branch",
            )
            result = worktree.create_and_bootstrap_worktree(config)
            assert result.bootstrap_executed
            assert log.exists()
            lines = log.read_text().splitlines()
            assert any("uv\t" in line and "sync" in line for line in lines)
        finally:
            os.environ["PATH"] = old_path

    def test_skip_bootstrap_flag(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "repo-skip")
        scripts_dir = repo / "scripts"
        scripts_dir.mkdir()
        bootstrap = scripts_dir / "bootstrap-worktree.sh"
        log = tmp_path / "never_run.log"
        bootstrap.write_text(f'#!/usr/bin/env bash\necho ran >> "{log}"\nexit 0\n')
        bootstrap.chmod(0o755)
        subprocess.run(["git", "-C", str(repo), "add", "scripts/bootstrap-worktree.sh"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "add bootstrap"], check=True)

        config = worktree.resolve_worktree_config(
            repo=repo,
            branch="skip-branch",
            skip_bootstrap=True,
        )
        result = worktree.create_and_bootstrap_worktree(config)
        assert not result.bootstrap_executed
        assert not log.exists()

    def test_cli_stdout_prints_worktree_path(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "repo-cli")
        script_path = REPO_ROOT / "agent-scripts" / "worktree.py"

        res = subprocess.run(
            [sys.executable, str(script_path), "--repo", str(repo), "--branch", "cli-branch", "--skip-bootstrap"],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr
        expected_dest = (tmp_path / "repo-cli-cli-branch").resolve()
        assert res.stdout.strip() == str(expected_dest)
        assert expected_dest.is_dir()

    def test_cli_json_output(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "repo-json")
        script_path = REPO_ROOT / "agent-scripts" / "worktree.py"

        res = subprocess.run(
            [sys.executable, str(script_path), "--repo", str(repo), "--branch", "json-branch", "--skip-bootstrap", "--json"],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr
        data = json.loads(res.stdout)
        expected_dest = str((tmp_path / "repo-json-json-branch").resolve())
        assert data["worktree_path"] == expected_dest
        assert data["branch"] == "json-branch"
        assert not data["reused"]
        assert not data["bootstrap_executed"]
        assert isinstance(data["diagnostics"], list)

    def test_cli_quiet_suppresses_stderr_diagnostics(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "repo-quiet")
        script_path = REPO_ROOT / "agent-scripts" / "worktree.py"

        res = subprocess.run(
            [sys.executable, str(script_path), "--repo", str(repo), "--branch", "quiet-branch", "--skip-bootstrap", "--quiet"],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr
        assert res.stderr.strip() == ""

    def test_cli_success_prints_no_footer(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "repo-no-footer")
        script_path = REPO_ROOT / "agent-scripts" / "worktree.py"

        res = subprocess.run(
            [
                sys.executable,
                str(script_path),
                "--repo",
                str(repo),
                "--branch",
                "nofooter",
                "--skip-bootstrap",
            ],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr
        # Positive control: the run really did create the worktree.
        assert str(repo.resolve()) + "-nofooter" in res.stdout
        assert "reason=" not in res.stderr
        assert "next:" not in res.stderr

    def test_work_tracker_worktree_cli(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "repo-devstatus-wt")
        script_path = REPO_ROOT / "agent-scripts" / "work_tracker.py"

        res = subprocess.run(
            [
                sys.executable,
                str(script_path),
                "worktree",
                "--repo",
                str(repo),
                "--branch",
                "devstatus-branch",
                "--skip-bootstrap",
                "--json",
            ],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr
        data = json.loads(res.stdout)
        expected_dest = str((tmp_path / "repo-devstatus-wt-devstatus-branch").resolve())
        assert data["worktree_path"] == expected_dest
        assert data["branch"] == "devstatus-branch"
        assert not data["reused"]
        assert not data["bootstrap_executed"]

    def test_work_tracker_worktree_missing_args(self) -> None:
        script_path = REPO_ROOT / "agent-scripts" / "work_tracker.py"
        res = subprocess.run(
            [sys.executable, str(script_path), "worktree"],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 2
        assert "either a backlog item slug/id or --repo must be provided" in res.stderr

    @pytest.mark.regression(
        "worktree-resolve-main-checkout",
        "AssertionError: assert 'repo-wt' == 'repo'",
    )
    def test_linked_worktree_resolves_to_main_checkout(self, tmp_path: Path) -> None:
        """A related_file inside a linked worktree resolves to the main checkout,
        and two worktrees of one repository count as one repository."""
        repo = _init_repo(tmp_path / "repo")
        wt = tmp_path / "repo-wt"
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-b", "wt-branch", str(wt)],
            check=True,
            capture_output=True,
            text=True,
        )
        main = repo.resolve()

        # The linked worktree's own path resolves to the main checkout, not
        # itself (this is the assertion that fails red pre-fix).
        assert worktree.find_repo_for_path(wt).name == main.name

        # A file inside the linked worktree resolves to the main checkout too.
        assert worktree.find_repo_for_path(wt / "README.md") == main

        # Two worktrees of one repository count as one repository.
        repos = worktree.resolve_item_repos(
            {
                "related_files": [
                    {"path": str(repo / "README.md")},
                    {"path": str(wt / "README.md")},
                ],
            }
        )
        assert repos == {main}

        # Preservation: a subdirectory of the main checkout still resolves to it.
        subdir = repo / "subdir"
        subdir.mkdir()
        assert worktree.find_repo_for_path(subdir) == main

    @pytest.mark.regression(
        "worktree-resolve-separate-git-dir",
        "AssertionError: assert PosixPath('/tmp/pytest-of-yanil/pytest-13/test_separate_git_dir_linked_w0/work') == PosixPath('/tmp/pytest-of-yanil/pytest-13/test_separate_git_dir_linked_w0/work/main-wt')",
    )
    def test_separate_git_dir_linked_worktree_resolves_to_worktree(
        self, tmp_path: Path
    ) -> None:
        """A linked worktree of a --separate-git-dir repository resolves to its
        own work tree, not the common git dir's parent."""
        base = tmp_path / "work"
        gitdir = base / "gitdir"
        main = base / "main"
        subprocess.run(
            [
                "git",
                "init",
                "-q",
                "-b",
                "main",
                f"--separate-git-dir={gitdir}",
                str(main),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        _init_repo(main, init=False)
        wt = base / "main-wt"
        subprocess.run(
            [
                "git",
                "-C",
                str(main),
                "worktree",
                "add",
                "-q",
                "-b",
                "wt-branch",
                str(wt),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        assert worktree.find_repo_for_path(wt) == wt.resolve()

    @pytest.mark.regression(
        "worktree-resolve-bare-worktree",
        "AssertionError: assert PosixPath('/tmp/pytest-of-yanil/pytest-13/test_bare_repo_linked_worktree0/work') == PosixPath('/tmp/pytest-of-yanil/pytest-13/test_bare_repo_linked_worktree0/work/bare-wt')",
    )
    def test_bare_repo_linked_worktree_resolves_to_worktree(
        self, tmp_path: Path
    ) -> None:
        """A linked worktree of a bare repository resolves to its own work
        tree, not the bare repo's parent."""
        base = tmp_path / "work"
        bare = base / "bare.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", str(bare)],
            check=True,
            capture_output=True,
            text=True,
        )
        wt = base / "bare-wt"
        subprocess.run(
            ["git", "-C", str(bare), "worktree", "add", "-q", str(wt)],
            check=True,
            capture_output=True,
            text=True,
        )
        _init_repo(wt, init=False)
        assert worktree.find_repo_for_path(wt) == wt.resolve()

    def test_bare_repo_resolves_to_none(self, tmp_path: Path) -> None:
        """A bare repository path still resolves to None (no work tree)."""
        bare = tmp_path / "bare.git"
        subprocess.run(
            ["git", "init", "--bare", str(bare)],
            check=True,
            capture_output=True,
            text=True,
        )
        assert worktree.find_repo_for_path(bare) is None



def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def _repo_with_release_branch(path: Path) -> tuple[Path, str, str]:
    """Repo whose main and release-1 have diverged; returns (repo, main_sha, rel_sha)."""
    repo = _init_repo(path)
    _git(repo, "branch", "release-1")
    _git(repo, "checkout", "-q", "release-1")
    (repo / "rel.txt").write_text("rel\n")
    _git(repo, "add", "rel.txt")
    _git(repo, "commit", "-qm", "release work")
    rel_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    (repo / "main.txt").write_text("main\n")
    _git(repo, "add", "main.txt")
    _git(repo, "commit", "-qm", "main work")
    return repo, _git(repo, "rev-parse", "HEAD"), rel_sha


def _items_file(tmp_path: Path, repo: Path, slug: str, **extra: object) -> Path:
    item: dict[str, object] = {
        "id": slug,
        "status": "in-progress",
        "summary": "s",
        "related_files": [{"path": str(repo / "README.md")}],
        **extra,
    }
    backlog_file = tmp_path / "items.json"
    backlog_file.write_text(json.dumps({"schema_version": 2, "items": [item]}))
    return backlog_file


@pytest.mark.allow_real_subprocess  # runs git commands against temporary repos in tmp_path
class TestWorktreeBase:
    def test_integration_branch_is_the_start_point(self, tmp_path: Path) -> None:
        repo, _main_sha, rel_sha = _repo_with_release_branch(tmp_path / "ib")
        items = _items_file(tmp_path, repo, "rel-item", integration_branch="release-1")
        config = worktree.resolve_worktree_config(
            "rel-item", items_path=items, skip_bootstrap=True
        )
        result = worktree.create_and_bootstrap_worktree(config)
        assert _git(result.worktree_path, "rev-parse", "HEAD") == rel_sha
        assert result.base == "release-1"
        assert result.base_source == "integration_branch"
        assert result.base_commit == rel_sha
        assert result.warnings == ()
        # Branched from a SHA: no upstream is configured for the item branch.
        res = subprocess.run(
            ["git", "-C", str(repo), "config", "branch.rel-item.merge"],
            capture_output=True,
        )
        assert res.returncode != 0

    def test_explicit_base_wins_over_integration_branch(self, tmp_path: Path) -> None:
        repo, main_sha, _rel_sha = _repo_with_release_branch(tmp_path / "ov")
        _git(repo, "branch", "other", "main~1")
        other_sha = _git(repo, "rev-parse", "other")
        items = _items_file(tmp_path, repo, "ov-item", integration_branch="release-1")
        config = worktree.resolve_worktree_config(
            "ov-item", base="other", items_path=items, skip_bootstrap=True
        )
        result = worktree.create_and_bootstrap_worktree(config)
        assert _git(result.worktree_path, "rev-parse", "HEAD") == other_sha != main_sha
        assert (result.base, result.base_source) == ("other", "--base")

    def test_explicit_base_for_adhoc_repo_branch(self, tmp_path: Path) -> None:
        repo, _main_sha, rel_sha = _repo_with_release_branch(tmp_path / "adhoc")
        config = worktree.resolve_worktree_config(
            repo=repo, branch="adhoc", base="release-1", skip_bootstrap=True
        )
        result = worktree.create_and_bootstrap_worktree(config)
        assert _git(result.worktree_path, "rev-parse", "HEAD") == rel_sha
        assert result.base_source == "--base"

    def test_default_base_is_head(self, tmp_path: Path) -> None:
        repo, main_sha, _rel_sha = _repo_with_release_branch(tmp_path / "def")
        items = _items_file(tmp_path, repo, "plain-item")
        config = worktree.resolve_worktree_config(
            "plain-item", items_path=items, skip_bootstrap=True
        )
        result = worktree.create_and_bootstrap_worktree(config)
        assert _git(result.worktree_path, "rev-parse", "HEAD") == main_sha
        assert (result.base, result.base_source, result.base_commit) == (
            "HEAD",
            "HEAD",
            main_sha,
        )

    def test_empty_integration_branch_is_unset(self, tmp_path: Path) -> None:
        repo, main_sha, _rel_sha = _repo_with_release_branch(tmp_path / "empty")
        items = _items_file(tmp_path, repo, "e-item", integration_branch="")
        config = worktree.resolve_worktree_config(
            "e-item", items_path=items, skip_bootstrap=True
        )
        result = worktree.create_and_bootstrap_worktree(config)
        assert result.base_source == "HEAD"
        assert _git(result.worktree_path, "rev-parse", "HEAD") == main_sha

    def test_reuse_and_attach_report_no_base(self, tmp_path: Path) -> None:
        repo, _main_sha, _rel_sha = _repo_with_release_branch(tmp_path / "ra")
        items = _items_file(tmp_path, repo, "ra-item", integration_branch="release-1")
        config = worktree.resolve_worktree_config(
            "ra-item", items_path=items, skip_bootstrap=True
        )
        worktree.create_and_bootstrap_worktree(config)
        reused = worktree.create_and_bootstrap_worktree(config)
        assert reused.reused
        assert (reused.base, reused.base_source, reused.base_commit) == (None, None, None)
        assert reused.warnings == ()

    def test_attach_with_implied_base_is_diagnostic_not_warning(
        self, tmp_path: Path
    ) -> None:
        repo, main_sha, _rel_sha = _repo_with_release_branch(tmp_path / "att")
        _git(repo, "branch", "att-item")  # pre-created off main
        items = _items_file(tmp_path, repo, "att-item", integration_branch="release-1")
        config = worktree.resolve_worktree_config(
            "att-item", items_path=items, skip_bootstrap=True
        )
        result = worktree.create_and_bootstrap_worktree(config)
        assert _git(result.worktree_path, "rev-parse", "HEAD") == main_sha
        assert result.base is None
        assert result.warnings == ()
        assert any("release-1" in d for d in result.diagnostics)

    def test_attach_with_explicit_base_warns(self, tmp_path: Path) -> None:
        repo, main_sha, _rel_sha = _repo_with_release_branch(tmp_path / "attw")
        _git(repo, "branch", "existing")
        config = worktree.resolve_worktree_config(
            repo=repo, branch="existing", base="release-1", skip_bootstrap=True
        )
        result = worktree.create_and_bootstrap_worktree(config)
        assert _git(result.worktree_path, "rev-parse", "HEAD") == main_sha
        assert len(result.warnings) == 1
        assert "release-1" in result.warnings[0]

    def test_unresolvable_base_errors_before_worktree_add(
        self, tmp_path: Path
    ) -> None:
        repo = _init_repo(tmp_path / "missing")
        items = _items_file(tmp_path, repo, "m-item", integration_branch="release-9")
        config = worktree.resolve_worktree_config(
            "m-item", items_path=items, skip_bootstrap=True
        )
        with pytest.raises(worktree.WorktreeError, match="release-9") as exc:
            worktree.create_and_bootstrap_worktree(config)
        assert exc.value.state == "base-unresolvable"
        assert "integration_branch" in str(exc.value)
        assert "git branch release-9 origin/release-9" in str(exc.value)
        assert not (tmp_path / "missing-m-item").exists()
        res = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "refs/heads/m-item"],
            capture_output=True,
        )
        assert res.returncode != 0

    @pytest.mark.parametrize("entry", ["worktree.py", "work_tracker.py"])
    def test_cli_base_flag_and_json_keys(self, tmp_path: Path, entry: str) -> None:
        repo, _main_sha, rel_sha = _repo_with_release_branch(tmp_path / "cli")
        cmd = [sys.executable, str(REPO_ROOT / "agent-scripts" / entry)]
        if entry == "work_tracker.py":
            cmd.append("worktree")
        cmd += ["--repo", str(repo), "--branch", "cli-b", "--base", "release-1",
                "--skip-bootstrap", "--json"]
        res = subprocess.run(cmd, capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
        data = json.loads(res.stdout)
        assert data["base"] == "release-1"
        assert data["base_source"] == "--base"
        assert data["base_commit"] == rel_sha
        assert data["warnings"] == []


class TestUnansweredGitProbes:
    """A git probe that could not run must never be read as an answer.

    ``cli_common.run_git`` answers ``None`` when git cannot be started or
    exceeds its bound. Reading that as "branch absent" or "not a worktree"
    would turn an unanswered question into a mutation, so each probe here
    aborts instead.
    """

    def _config(self, tmp_path: Path, *, worktree_path: Path | None = None):
        # No real repository: every git answer in these tests comes from the
        # patched runner, so a plain directory is enough (and keeps pytest's
        # subprocess guard active as a check that no probe bypasses run_git).
        repo = tmp_path / "repo"
        repo.mkdir()
        return worktree.WorktreeConfig(
            repo=repo,
            branch="feat-x",
            worktree_path=worktree_path or (tmp_path / "wt-feat-x"),
            skip_bootstrap=True,
        )

    def test_new_worktree_branch_existence_probe_unanswered_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = self._config(tmp_path)
        monkeypatch.setattr(cli_common, "run_git", lambda *a, **k: None)
        with pytest.raises(worktree.WorktreeError, match="Could not check whether branch") as exc:
            worktree.create_and_bootstrap_worktree(config)
        assert exc.value.state == "git-failed"
        # Nothing was created: the probe never answered, so no add was issued.
        assert not config.worktree_path.exists()

    def test_existing_worktree_toplevel_probe_unanswered_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "wt-feat-x"
        target.mkdir()
        config = self._config(tmp_path, worktree_path=target)
        monkeypatch.setattr(cli_common, "run_git", lambda *a, **k: None)
        with pytest.raises(worktree.WorktreeError, match="Could not inspect") as exc:
            worktree.create_and_bootstrap_worktree(config)
        assert exc.value.state == "git-failed"

    def test_existing_worktree_branch_probe_unanswered_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "wt-feat-x"
        target.mkdir()
        config = self._config(tmp_path, worktree_path=target)
        common = subprocess.CompletedProcess([], 0, stdout="/repo/.git\n", stderr="")

        def fake_run(args, **kwargs):
            if args == ["rev-parse", "--show-toplevel"]:
                return subprocess.CompletedProcess(
                    [], 0, stdout=f"{target}\n", stderr=""
                )
            if args == ["rev-parse", "--git-common-dir"]:
                return common
            assert args == ["branch", "--show-current"], args
            return None

        monkeypatch.setattr(cli_common, "run_git", fake_run)
        with pytest.raises(worktree.WorktreeError, match="Could not read the current branch") as exc:
            worktree.create_and_bootstrap_worktree(config)
        assert exc.value.state == "git-failed"

    def test_git_common_dir_and_git_dir_are_none(self, monkeypatch) -> None:
        monkeypatch.setattr(cli_common, "run_git", lambda *a, **k: None)
        assert worktree._git_common_dir(Path("/repo")) is None
        assert worktree._git_dir(Path("/repo")) is None

    def test_show_toplevel_is_none(self, monkeypatch) -> None:
        monkeypatch.setattr(cli_common, "run_git", lambda *a, **k: None)
        assert worktree._show_toplevel(Path("/repo")) is None

    def test_resolve_commit_raises_on_none_process(self, monkeypatch) -> None:
        # A None process has no .stdout: the guard must come first, and the
        # failure must be classified as git-failed, never "not found".
        monkeypatch.setattr(cli_common, "run_git", lambda *a, **k: None)
        with pytest.raises(worktree.WorktreeError) as exc:
            worktree._resolve_commit(Path("/repo"), "HEAD")
        assert exc.value.state == "git-failed"

    def test_worktree_add_that_cannot_finish_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = self._config(tmp_path)

        def fake_run(args, **kwargs):
            if args[:2] == ["rev-parse", "--verify"] and args[-1].startswith(
                "refs/heads/"
            ):
                # The branch does not exist yet: proceed to create it.
                return subprocess.CompletedProcess([], 1, stdout="", stderr="")
            if args[:2] == ["rev-parse", "--verify"]:
                # HEAD resolves, so the add is attempted.
                return subprocess.CompletedProcess([], 0, stdout="a" * 40, stderr="")
            assert args[:2] == ["worktree", "add"], args
            seen["timeout"] = kwargs.get("timeout")
            return None

        seen: dict[str, object] = {}
        monkeypatch.setattr(cli_common, "run_git", fake_run)
        with pytest.raises(worktree.WorktreeError) as exc:
            worktree.create_and_bootstrap_worktree(config)
        assert exc.value.state == "worktree-add-timeout"
        # The one write gets the large budget, not the read-only default.
        assert seen["timeout"] == worktree.WORKTREE_ADD_TIMEOUT_SECONDS
        message = str(exc.value)
        # Says what may already exist (and how to recover), rather than
        # claiming nothing happened.
        assert "did not finish" in message
        assert "may already exist" in message
        assert f"git -C {config.repo} worktree remove --force" in message
