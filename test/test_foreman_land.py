#!/usr/bin/env python3
"""Tests for agent-scripts/foreman_land.py."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "agent-scripts"))  # noqa: E402 — must follow insert

import failure_contract  # noqa: E402
import foreman_land  # noqa: E402
import migration_lock  # noqa: E402
import work_tracker_storage  # noqa: E402

# The fake ``work_tracker.py`` reads a JSON control file named by
# FAKE_WT_CONTROL and dispatches on the subcommand. ``run`` actually executes
# the evidence command so exit codes are real, and writes the result file
# (unless ``no_result_file``), so ``land``'s machine-read path is exercised.
FAKE_WORK_TRACKER = """#!/usr/bin/env python3
import json, os, subprocess, sys

def control():
    path = os.environ.get("FAKE_WT_CONTROL")
    if path and os.path.exists(path):
        return json.load(open(path))
    return {}

cmd = sys.argv[1]
log = os.environ.get("FAKE_WT_LOG")
if log:
    line = json.dumps(sys.argv[1:]) if cmd == "verifier-check" else cmd
    with open(log, "a") as fh:
        fh.write(line + "\\n")
if cmd == "show":
    slug = sys.argv[2]
    c = control()
    item = c.get("item") or {
        "id": slug, "status": "in-progress", "integration_branch": None,
        "gate": {"required": True, "criteria": ["criterion one", "criterion two"]},
    }
    if c.get("show_exit") is not None:
        print(json.dumps(item))
        sys.exit(c["show_exit"])
    if c.get("show_raw") is not None:
        print(c["show_raw"])
        sys.exit(0)
    print(json.dumps(item))
elif cmd == "run":
    c = control()
    if c.get("run_exit") is not None:
        sys.exit(c["run_exit"])
    slug = sys.argv[2]
    argv = sys.argv[3:]
    cwd = None; result_file = None; rest = []
    i = 0
    while i < len(argv):
        if argv[i] == "--cwd":
            cwd = argv[i + 1]; i += 2
        elif argv[i] == "--result-file":
            result_file = argv[i + 1]; i += 2
        elif argv[i] == "--":
            rest = argv[i + 1:]; i = len(argv)
        else:
            i += 1
    if "head" in c:
        head = c["head"]
    elif cwd:
        sampled = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "HEAD"], capture_output=True, text=True
        )
        head = sampled.stdout.strip() if sampled.returncode == 0 else None
    else:
        head = None
    proc = subprocess.run(rest, cwd=cwd)
    if c.get("exit_after_run") is not None:
        sys.exit(c["exit_after_run"])
    if not c.get("no_result_file"):
        result = {
            "run_id": c.get("run_id", "run-1234"),
            "item": slug,
            "command": " ".join(rest),
            "exit_code": c["exit_code"] if "exit_code" in c else proc.returncode,
            "timed_out": bool(c.get("timed_out", False)),
            "started_at": "2026-01-01T00:00:00+00:00",
            "duration_s": 0.1,
            "cwd": cwd,
            "appended": c.get("appended", True),
            "head": head,
        }
        if result_file:
            with open(result_file, "w") as fh:
                if c.get("result_json") is not None:
                    fh.write(c["result_json"])
                else:
                    fh.write(json.dumps(result))
    sys.exit(0)
elif cmd == "verifier-check":
    c = control()
    print(c.get("verifier_check_stderr", ""), file=sys.stderr)
    sys.exit(c.get("verifier_check_exit", 0))
elif cmd in ("gate-pass", "review", "approve"):
    sys.exit(control().get(cmd.replace("-", "_") + "_exit", 0))
elif cmd == "cited-by":
    c = control()
    if c.get("cited_stdout"):
        print(c["cited_stdout"])
    if c.get("cited_stderr"):
        print(c["cited_stderr"], file=sys.stderr)
    sys.exit(c.get("cited_by_exit", 0))
else:
    sys.exit(2)
"""

FAKE_HERDR = """#!/usr/bin/env python3
import json, os, sys
if sys.argv[1] == "close":
    log = os.environ.get("FAKE_HERDR_LOG")
    if log:
        with open(log, "a") as fh:
            print(json.dumps(sys.argv[1:]), file=fh)
    path = os.environ.get("FAKE_HERDR_CONTROL")
    code = 0
    if path and os.path.exists(path):
        code = json.load(open(path)).get("close_exit", 0)
    if code == 0:
        print(json.dumps({"agent": sys.argv[2], "closed_tab": "tab-1"}))
    sys.exit(code)
sys.exit(2)
"""


def _init_repo(path: Path) -> tuple[Path, Path]:
    """A temp repo on `main` with a local bare remote as `origin`."""
    bare = path.parent / f"{path.name}-origin.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "gc.auto", "0"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "maintenance.auto", "false"], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", str(bare)], check=True)
    (path / "README.md").write_text("# repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True)
    subprocess.run(
        ["git", "-C", str(path), "push", "-u", "origin", "main"], check=True, capture_output=True
    )
    return path, bare


def _add_worktree(repo: Path, slug: str) -> tuple[Path, str]:
    """Add a worktree on branch ``slug`` with one commit; return (path, sha)."""
    worktree = repo.parent / f"{repo.name}-{slug}"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-b", slug, str(worktree)],
        check=True,
        capture_output=True,
    )
    (worktree / "work.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(worktree), "add", "work.py"], check=True)
    subprocess.run(["git", "-C", str(worktree), "commit", "-m", "work"], check=True)
    sha = subprocess.run(
        ["git", "-C", str(worktree), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return worktree, sha


def _tool_paths(tmp_path: Path) -> foreman_land.ToolPaths:
    wt = tmp_path / "fake_work_tracker.py"
    wt.write_text(FAKE_WORK_TRACKER, encoding="utf-8")
    herdr = tmp_path / "fake_herdr.py"
    herdr.write_text(FAKE_HERDR, encoding="utf-8")
    return foreman_land.ToolPaths(work_tracker=wt, herdr=herdr)


def _coverage(tmp_path: Path) -> Path:
    path = tmp_path / "coverage.json"
    path.write_text(json.dumps({"coverage": {"1": "run:0", "2": "run:0"}}), encoding="utf-8")
    return path


def _land_kwargs(repo: Path, wt: Path, sha: str, tmp_path: Path, **overrides):
    kwargs = dict(
        slug="atk-x",
        sha=sha,
        agent="atk-x",
        pane="pane-1",
        coverage_path=_coverage(tmp_path),
        verifier_token_file=str(tmp_path / "token"),
        evidence=["true"],
        worktree=wt,
        tool_paths=_tool_paths(tmp_path),
        cwd=repo,
    )
    kwargs.update(overrides)
    return kwargs


def _verifier_setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_code: int = 0,
    stderr: str = "",
) -> tuple[Path, Path, str, Path]:
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    _set_control(tmp_path, monkeypatch, {
        "item": {
            "id": "atk-x", "status": "in-progress", "integration_branch": None,
            "gate": {"required": True, "criteria": ["c1", "c2"]},
            "acceptance": {"independent_verifier": True},
        },
        "verifier_check_exit": exit_code,
        "verifier_check_stderr": stderr,
    })
    log = tmp_path / "wt.log"
    monkeypatch.setenv("FAKE_WT_LOG", str(log))
    return repo, worktree, sha, log


def _set_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, control: dict
) -> None:
    path = tmp_path / "control.json"
    path.write_text(json.dumps(control), encoding="utf-8")
    monkeypatch.setenv("FAKE_WT_CONTROL", str(path))


def _herdr_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, control: dict
) -> None:
    path = tmp_path / "herdr-control.json"
    path.write_text(json.dumps(control), encoding="utf-8")
    monkeypatch.setenv("FAKE_HERDR_CONTROL", str(path))


def _rev(repo: Path, ref: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", ref],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit_files(worktree: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        (worktree / name).parent.mkdir(parents=True, exist_ok=True)
        (worktree / name).write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(worktree), "add", *files], check=True)
    subprocess.run(
        ["git", "-C", str(worktree), "commit", "-q", "-m", "fixtures"], check=True
    )


def _size_args(
    tmp_path: Path, worktree: Path, base: str, **overrides: int | bool
) -> list[str]:
    budget = tmp_path / "budget.json"
    contents = json.dumps({
        "base": base,
        "production_added": 1,
        "test_added": 1,
        "test_roots": ["tests", "tests/nested"],
        "no_new_test_files": True,
        **overrides,
    }).encode()
    budget.write_bytes(contents)
    return [
        "size-check", "--worktree", str(worktree), "--budget", str(budget),
        "--budget-sha256", hashlib.sha256(contents).hexdigest(),
    ]


@pytest.mark.allow_real_subprocess  # Git and the CLI run only against temp files.
def test_size_check_counts_the_staged_change_from_the_budget_base(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path / "repo")
    base = _rev(repo, "HEAD")
    worktree, _ = _add_worktree(repo, "size-fixture")
    args = _size_args(tmp_path, worktree, base)
    program = [sys.executable, str(REPO_ROOT / "agent-scripts" / "foreman_land.py")]

    def run(*extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([*program, *args, *extra], capture_output=True, text=True)

    first = run()
    assert first.returncode == 0, first.stderr
    original = json.loads(first.stdout)
    assert original["status"] == "within-target"
    assert original["production"]["added"] == 1

    test_path = "tests/nested/test\tnew.py"
    (worktree / test_path).parent.mkdir(parents=True)
    (worktree / test_path).write_text("one\ntwo\n", encoding="utf-8")
    (worktree / "asset").write_bytes(b"\x00binary")
    subprocess.run(
        ["git", "-C", str(worktree), "add", "--", test_path, "asset"], check=True
    )
    # Unstaged lines must not count.
    (worktree / test_path).write_text("one\ntwo\nthree\n", encoding="utf-8")
    changed = run()
    assert changed.returncode == 0, changed.stderr
    report = json.loads(changed.stdout)
    assert report["status"] == "prohibited-test-files"
    assert report["production"] == {
        "added": 1, "limit": 1, "over_by": 0, "unmeasured": ["asset"],
    }
    assert report["tests"] == {"added": 2, "limit": 1, "over_by": 1, "unmeasured": []}
    assert report["new_test_files"] == [test_path]
    assert report["fingerprint"] != original["fingerprint"]
    assert run("--expect-fingerprint", report["fingerprint"]).returncode == 0
    stale = run("--expect-fingerprint", original["fingerprint"])
    assert stale.returncode == 2
    assert "reason=size-snapshot-changed\n" in stale.stderr

    # Equal numstat counts do not make a changed staged blob the reviewed diff.
    (worktree / test_path).write_text("new\ntext\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(worktree), "add", "--", test_path], check=True
    )
    assert run("--expect-fingerprint", report["fingerprint"]).returncode == 2

    # A worker cannot replace the originally provisioned budget.
    budget_path = tmp_path / "budget.json"
    revised = json.loads(budget_path.read_bytes())
    revised["no_new_test_files"] = False
    contents = json.dumps(revised).encode()
    budget_path.write_bytes(contents)
    invalid = run()
    assert invalid.returncode == 2
    assert "reason=invalid-size-budget\n" in invalid.stderr

    args[-1] = hashlib.sha256(contents).hexdigest()
    allowed = run()
    assert allowed.returncode == 0, allowed.stderr
    assert json.loads(allowed.stdout)["status"] == "needs-justification"


@pytest.mark.parametrize(
    ("production", "tests", "prohibit", "status"),
    [
        ((514, 260), (0, 200), False, "far-over-target"),
        ((273, 260), (0, 200), False, "needs-justification"),
        ((390, 260), (0, 200), False, "needs-justification"),
        ((391, 260), (0, 200), False, "far-over-target"),
        ((20, 0), (0, 200), False, "needs-justification"),
        ((21, 0), (0, 200), False, "far-over-target"),
        ((32, 12), (0, 200), False, "needs-justification"),
        ((1, 260), (160, 70), False, "far-over-target"),
        ((514, 260), (160, 70), True, "prohibited-test-files"),
    ],
)
@pytest.mark.allow_real_subprocess  # Git runs only against temp repositories.
def test_size_check_separates_a_large_overrun_from_a_small_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    production: tuple[int, int], tests: tuple[int, int], prohibit: bool, status: str,
) -> None:
    repo, _ = _init_repo(tmp_path / "repo")
    files = {"big.py": production[0], "tests/test_big.py": tests[0]}
    for name, count in files.items():
        if count:
            (repo / name).parent.mkdir(exist_ok=True)
            (repo / name).write_text("x\n" * count, encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", name], check=True)
    args = _size_args(
        tmp_path, repo, _rev(repo, "HEAD"), production_added=production[1],
        test_added=tests[1], no_new_test_files=prohibit,
    )
    monkeypatch.setattr(sys, "argv", ["foreman_land.py", *args])
    capsys.readouterr()

    foreman_land.main()

    report = json.loads(capsys.readouterr().out)
    assert report["status"] == status
    assert report["production"]["added"] == production[0]
    assert report["tests"]["added"] == tests[0]


def test_size_check_refuses_malformed_git_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    args = _size_args(tmp_path, tmp_path, "a" * 40)
    monkeypatch.setattr(sys, "argv", ["foreman_land.py", *args])
    monkeypatch.setattr(
        foreman_land.cli_common, "run_git",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            [], 0, b"1\t0\tfile.py\x00", b""
        ),
    )
    with pytest.raises(SystemExit) as error:
        foreman_land.main()
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "reason=size-snapshot-unreadable\n" in captured.err


@pytest.fixture(autouse=True)
def _toolkit_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Per-test toolkit home whose config allows the fixture repos."""
    home = tmp_path / "toolkit-home"
    config = home / "data" / "backlog" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps({"land_allowed_repos": ["repo", "other", "quiet-repo"]}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_TOOLKIT_HOME", str(home))
    return config


def _seed_items(*slugs: str) -> Path:
    store = work_tracker_storage.data_dir()
    (store / "items.json").write_text(json.dumps({"schema_version": 2, "items": [{"id": s} for s in slugs]}), encoding="utf-8")
    directory = foreman_land.foreman_dir()
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _land_cleanup(tmp_path: Path, slug: str = "atk-x") -> None:
    repo, _bare = _init_repo(tmp_path / ("repo" if slug == "atk-x" else "other"))
    worktree, sha = _add_worktree(repo, slug)
    foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path, slug=slug, agent=slug))


def _write(directory: Path, *names: str) -> list[Path]:
    paths = [directory / name for name in names]
    for path in paths:
        path.write_text("{}", encoding="utf-8")
    return paths


@pytest.mark.allow_real_subprocess  # git against temp repos; fake tool executables
def test_wrong_sha_refuses_before_merge(tmp_path: Path) -> None:
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    main_before = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    marker = tmp_path / "evidence-ran"
    kwargs = _land_kwargs(
        repo, worktree, main_before, tmp_path, evidence=[f"touch {marker}"]
    )
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**kwargs)
    assert ctx.value.state == foreman_land.LandState.WRONG_CHECKOUT
    assert not marker.exists()  # the evidence command never ran
    assert subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip() == main_before


@pytest.mark.allow_real_subprocess
def test_failing_evidence_stops_before_push(tmp_path: Path) -> None:
    repo, bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    kwargs = _land_kwargs(repo, worktree, sha, tmp_path, evidence=["exit 1"])
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**kwargs)
    assert ctx.value.state == foreman_land.LandState.EVIDENCE_FAILED
    remote = subprocess.run(
        ["git", "-C", str(bare), "rev-parse", "main"], check=True, capture_output=True, text=True
    ).stdout.strip()
    # main was not advanced: the push never ran.
    assert subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "main"], check=True, capture_output=True, text=True
    ).stdout.strip() != sha
    assert remote != sha


@pytest.mark.allow_real_subprocess
def test_run_not_recorded_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    control = tmp_path / "control.json"
    control.write_text(json.dumps({"appended": False}), encoding="utf-8")
    monkeypatch.setenv("FAKE_WT_CONTROL", str(control))
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == foreman_land.LandState.RUN_NOT_RECORDED


@pytest.mark.allow_real_subprocess
def test_run_result_unreadable_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    control = tmp_path / "control.json"
    control.write_text(json.dumps({"no_result_file": True}), encoding="utf-8")
    monkeypatch.setenv("FAKE_WT_CONTROL", str(control))
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == foreman_land.LandState.RUN_RESULT_UNREADABLE


@pytest.mark.allow_real_subprocess
def test_digest_printed_before_cleanup(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    digest = foreman_land.foreman_dir() / "atk-x-digest.json"
    digest.parent.mkdir(parents=True, exist_ok=True)
    digest.write_text('{"offers": [{"kind": "backlog", "id": "x"}]}', encoding="utf-8")
    budget = digest.with_name("atk-x-size-budget.json")
    budget.write_text("{}", encoding="utf-8")
    foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    out = capsys.readouterr().out
    assert "backlog" in out
    assert not digest.exists()  # deleted at cleanup, but only after being printed
    assert not budget.exists()


@pytest.mark.allow_real_subprocess
def test_full_happy_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    log = tmp_path / "herdr.log"
    monkeypatch.setenv("FAKE_HERDR_LOG", str(log))
    foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    # merged into main and pushed
    assert subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "main"], check=True, capture_output=True, text=True
    ).stdout.strip() == sha
    assert subprocess.run(
        ["git", "-C", str(bare), "rev-parse", "main"], check=True, capture_output=True, text=True
    ).stdout.strip() == sha
    # worktree removed and branch deleted
    assert not worktree.exists()
    branches = subprocess.run(
        ["git", "-C", str(repo), "branch", "--list", "atk-x"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert branches == ""
    # the worker tab was closed once, without --force
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(calls) == 1
    assert calls[0] == ["close", "atk-x", "--expect-pane", "pane-1"]


@pytest.mark.allow_real_subprocess  # git against temp repos; fake tool executables
def test_land_with_worktree_from_other_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--worktree from another repo lands in the worktree's repo only."""
    repo, bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    caller, caller_bare = _init_repo(tmp_path / "other")
    caller_main = _rev(caller, "main")
    caller_remote_main = _rev(caller_bare, "main")
    log = tmp_path / "herdr.log"
    monkeypatch.setenv("FAKE_HERDR_LOG", str(log))

    foreman_land.land(**_land_kwargs(caller, worktree, sha, tmp_path))

    assert _rev(repo, "main") == sha
    assert _rev(bare, "main") == sha
    assert _rev(caller, "main") == caller_main
    assert _rev(caller_bare, "main") == caller_remote_main
    assert not worktree.exists()
    branches = subprocess.run(
        ["git", "-C", str(repo), "branch", "--list", "atk-x"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert branches == ""
    listed = subprocess.run(
        ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
        check=True, capture_output=True, text=True,
    ).stdout
    assert str(worktree) not in listed
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert calls == [["close", "atk-x", "--expect-pane", "pane-1"]]


@pytest.mark.allow_real_subprocess  # git against temp repos; fake tool executables
def test_land_without_worktree_from_other_repo_names_searched_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """No --worktree from another repo refuses and names that repo."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    caller, _caller_bare = _init_repo(tmp_path / "other")
    wt_log = tmp_path / "wt.log"
    monkeypatch.setenv("FAKE_WT_LOG", str(wt_log))

    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(
            **_land_kwargs(caller, worktree, sha, tmp_path, worktree=None)
        )

    assert ctx.value.state == foreman_land.LandState.WRONG_CHECKOUT
    assert ctx.value.code == 2
    assert str(caller.resolve()) in capsys.readouterr().err
    assert wt_log.read_text().splitlines() == ["show"]


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    ("has_remote", "push_note"),
    [(True, "pushed"), (False, "push skipped (no remote)")],
)
def test_land_step_records_and_quiet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    has_remote: bool,
    push_note: str,
) -> None:
    """Guard: a successful landing names each completed step on stderr in
    order, and --quiet suppresses the records after full completion."""
    repo, _bare = _init_repo(tmp_path / "repo")
    quiet_repo, _quiet_bare = _init_repo(tmp_path / "quiet-repo")
    if not has_remote:
        for path in (repo, quiet_repo):
            subprocess.run(
                ["git", "-C", str(path), "remote", "remove", "origin"], check=True
            )
    worktree, sha = _add_worktree(repo, "atk-x")
    # Pass a short sha so the marker must use the resolved commit, not the
    # caller's argument.
    foreman_land.land(**_land_kwargs(repo, worktree, sha[:6], tmp_path))
    captured = capsys.readouterr()
    records = [
        line.split(maxsplit=1)[1]
        for line in captured.err.splitlines()
        if line.startswith("[land] ")
    ]
    assert records == [
        "gate-pass",
        f"merged {sha[:7]}",
        push_note,
        "approved",
        "worktree removed",
        "tab closed",
    ]
    assert "[land]" not in captured.out

    quiet_worktree, quiet_sha = _add_worktree(quiet_repo, "atk-x")
    foreman_land.land(
        **_land_kwargs(quiet_repo, quiet_worktree, quiet_sha, tmp_path, quiet=True)
    )
    quiet_captured = capsys.readouterr()
    # The quiet run really landed, so zero records is suppression, not an
    # early refusal; the loud run above is the positive control.
    assert _rev(quiet_repo, "main") == quiet_sha
    assert not quiet_worktree.exists()
    assert "[land]" not in quiet_captured.err
    assert "[land]" not in quiet_captured.out

    cli_args = [
        "land", "atk-x", "--sha", "x", "--agent", "a", "--pane", "p",
        "--coverage", "c", "--verifier-token-file", "t",
    ]
    parser = foreman_land.build_parser()
    forwarded: dict = {}
    monkeypatch.setattr(foreman_land, "land", lambda **kw: forwarded.update(kw))
    foreman_land.cmd_land(parser.parse_args([*cli_args, "-q"]))
    assert forwarded["quiet"] is True
    foreman_land.cmd_land(parser.parse_args(cli_args))
    assert forwarded["quiet"] is False


def _mutants_repo(tmp_path: Path) -> tuple[Path, Path, str]:
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    (worktree / "mod.py").write_text('VERSION = "1.0"\n\ndef value():\n    return 1\n', encoding="utf-8")
    (worktree / "test_sample.py").write_text(
        "from mod import value\n\ndef test_value():\n    assert value() == 1\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(worktree), "add", "mod.py", "test_sample.py"], check=True)
    subprocess.run(["git", "-C", str(worktree), "commit", "-m", "mutant fixtures"], check=True)
    sha = subprocess.run(
        ["git", "-C", str(worktree), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    return repo, worktree, sha


@pytest.mark.allow_real_subprocess
def test_mutant_caught(tmp_path: Path) -> None:
    _repo, worktree, sha = _mutants_repo(tmp_path)
    results = foreman_land.mutants(
        worktree=worktree,
        tests=["test_sample.py"],
        mutants=[("mod.py", "return 1", "return 2")],
        python=Path(sys.executable),
    )
    assert results == [("mod.py", True, "caught")]


@pytest.mark.allow_real_subprocess
def test_mutant_survives_all_passed(tmp_path: Path) -> None:
    _repo, worktree, sha = _mutants_repo(tmp_path)
    results = foreman_land.mutants(
        worktree=worktree,
        tests=["test_sample.py"],
        mutants=[("mod.py", 'VERSION = "1.0"', 'VERSION = "2.0"')],
        python=Path(sys.executable),
    )
    assert results == [("mod.py", False, "all-passed")]


def _command_repo(base: Path) -> Path:
    repo, _bare = _init_repo(base / "repo")
    worktree, _sha = _add_worktree(repo, "atk-x")
    _commit_files(worktree, {"value.txt": "1\n", "other.txt": "keep\n"})
    return worktree


def _run_command(worktree: Path, mutants: list[tuple[str, str, str]], **overrides: object) -> list[tuple[str, bool, str]]:
    base: dict[str, object] = {"worktree": worktree, "tests": ["value.txt"], "runner": "command",
        "build": 'cat value.txt > "$OUT/result"', "test_cmd": 'test "$(cat "$OUT/result")" = 1'}
    base.update(overrides)
    return foreman_land.mutants(**base, mutants=mutants)


@pytest.mark.allow_real_subprocess
def test_command_runner_classifications(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wt = _command_repo(tmp_path)
    caught = [("value.txt", "1", "2")]
    assert _run_command(wt, caught) == [("value.txt", True, "caught")]
    assert _run_command(wt, [("other.txt", "keep", "changed")]) == [("other.txt", False, "all-passed")]
    assert _run_command(wt, caught, build=None, test_cmd="grep -qx 1 value.txt || exit 1") == [("value.txt", True, "caught")]
    assert _run_command(wt, caught, build=None, test_cmd='if grep -qx 2 value.txt; then kill -ABRT $$; fi') == [("value.txt", True, "caught")]
    for cmd in ('if grep -qx 2 value.txt; then ./value.txt; fi', 'if grep -qx 2 value.txt; then no-such-command; fi'):
        assert _run_command(wt, caught, build=None, test_cmd=cmd) == [("value.txt", False, "test-error")]
    marker = tmp_path / "mutant-ran"
    monkeypatch.setenv("MARKER", str(marker))
    for build, test_cmd in (
        ('grep -qx 2 value.txt && touch "$MARKER"; exit 1', "true"),
        ('grep -qx 2 value.txt && touch "$MARKER"; cat value.txt > "$OUT/result"', "exit 1"),
    ):
        with pytest.raises(failure_contract.FailureExit) as ctx:
            _run_command(wt, caught, build=build, test_cmd=test_cmd)
        assert ctx.value.state == foreman_land.MutantState.BASELINE_FAILED and not marker.exists()


@pytest.mark.allow_real_subprocess
def test_command_runner_fresh_out_and_build_error_after_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    logs = tmp_path / "logs"
    monkeypatch.setenv("LOGS", str(logs))
    build = 'test -z "$(ls -A "$OUT")" || exit 9; echo "B$OUT" >> "$LOGS"; if grep -qx fail value.txt; then exit 1; fi; cat value.txt > "$OUT/result"'
    test_cmd = 'echo "T$OUT" >> "$LOGS"; test "$(cat "$OUT/result")" = 1'
    results = _run_command(_command_repo(tmp_path), [("value.txt", "1", "2"), ("other.txt", "keep", "changed"), ("value.txt", "1", "fail")], build=build, test_cmd=test_cmd)
    assert results == [("value.txt", True, "caught"), ("other.txt", False, "all-passed"), ("value.txt", False, "build-error")]
    entries = logs.read_text().splitlines()
    builds = [line[1:] for line in entries if line.startswith("B")]
    assert len(builds) == 4 and len(set(builds)) == 4 and [line[1:] for line in entries if line.startswith("T")] == builds[:3]


@pytest.mark.allow_real_subprocess
def test_command_runner_timeout_kills_child_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    monkeypatch.setenv("FIFO", str(fifo))
    monkeypatch.setenv("BUILDPID", str(tmp_path / "build.pid"))
    monkeypatch.setenv("TESTPID", str(tmp_path / "test.pid"))
    monkeypatch.setattr(foreman_land, "_MUTANT_TIMEOUT", 1.0)
    seen: list[int] = []
    real = os.killpg
    monkeypatch.setattr(foreman_land.os, "killpg", lambda p, s: (seen.append(p), real(p, s)))
    build = 'if grep -qx 2 value.txt; then echo $$ > "$BUILDPID"; cat "$FIFO" & fi; cat value.txt > "$OUT/result"'
    test_cmd = 'if grep -qx 2 value.txt; then echo $$ > "$TESTPID"; cat "$FIFO" & cat "$FIFO"; fi'
    try:
        with pytest.raises(failure_contract.FailureExit) as ctx:
            _run_command(_command_repo(tmp_path), [("value.txt", "1", "2")], build=build, test_cmd=test_cmd)
        assert ctx.value.state == foreman_land.MutantState.MUTANT_TIMEOUT
        assert seen[-2:] == [int(Path(os.environ[name]).read_text().strip()) for name in ("BUILDPID", "TESTPID")]
    finally:
        for path in (Path(os.environ["BUILDPID"]), Path(os.environ["TESTPID"])):
            with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                real(int(path.read_text().strip()), 9)


@pytest.mark.allow_real_subprocess
def test_command_runner_cli_flag_mixes_and_valid_invocation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    _commit_files(worktree, {"value.txt": "1\n"})
    (worktree / "dirty.txt").write_text("x\n")
    base = ["foreman_land.py", "mutants", "--worktree", str(worktree), "--tests", "value.txt"]
    for extra in (["--build", "true"], ["--test-cmd", "true"], ["--runner", "command"], ["--runner", "command", "--test-cmd", "  "], ["--runner", "command", "--test-cmd", "true", "--serial"], ["--runner", "command", "--test-cmd", "true", "--generate"]):
        argv = [*base, *extra] if "--generate" in extra else [*base, *extra, "--mutant", "value.txt", "1", "2"]
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exc:
            foreman_land.main()
        assert exc.value.code == 2
        lines = capsys.readouterr().err.splitlines()
        footer = [line for line in lines if line.startswith(("[foreman_land] next:", "[foreman_land] reason="))]
        assert len(footer) == 2 and lines[-2:] == footer and lines[-1] == "[foreman_land] reason=usage"
    monkeypatch.setattr(sys, "argv", [*base, "--staged", "--runner", "command", "--build", 'cp value.txt "$OUT/v"', "--test-cmd", 'test "$(cat "$OUT/v")" = 1', "--mutant", "value.txt", "1", "2"])
    foreman_land.main()
    assert capsys.readouterr().out == "caught: value.txt\n"
    monkeypatch.setattr(sys, "argv", [*base, "--staged", "--runner", "command", "--build", 'test "$(cat value.txt)" = 1', "--test-cmd", "true", "--mutant", "value.txt", "1", "2"])
    with pytest.raises(SystemExit) as bad:
        foreman_land.main()
    captured = capsys.readouterr()
    assert bad.value.code == 1 and captured.out == "not caught:build-error: value.txt\n" and captured.err == ""


@pytest.mark.allow_real_subprocess  # pytest runs only in a throwaway copy
def test_mutants_serial_catches_an_order_dependent_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The leak shows only when test_z runs before test_a in the same process."""
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    _commit_files(worktree, {
        ".gitignore": ".venv\n",
        "pytest.ini": "[pytest]\naddopts = -n 2 --dist loadfile\n",
        "mod.py": "SEEN = []\n\n\ndef use():\n    SEEN.append(1)\n    SEEN.clear()\n",
        "test_z.py": "import mod\n\n\ndef test_use():\n    mod.use()\n",
        "test_a.py": "import mod\n\n\ndef test_clean():\n    assert mod.SEEN == []\n",
    })
    python = worktree / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    python.chmod(0o755)
    argv = [
        "foreman_land.py", "mutants", "--worktree", str(worktree),
        "--tests", "test_z.py", "--tests", "test_a.py",
        "--mutant", "mod.py", "    SEEN.clear()\n", "",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as survived:
        foreman_land.main()
    assert survived.value.code == 1
    assert capsys.readouterr().out == "not caught:all-passed: mod.py\n"

    monkeypatch.setattr(sys, "argv", [*argv, "--serial"])
    foreman_land.main()
    assert capsys.readouterr().out == "caught: mod.py\n"


@pytest.mark.allow_real_subprocess
def test_mutant_missing_and_ambiguous_target(tmp_path: Path) -> None:
    _repo, worktree, sha = _mutants_repo(tmp_path)
    results = foreman_land.mutants(
        worktree=worktree,
        tests=["test_sample.py"],
        mutants=[
            ("mod.py", "DOES NOT EXIST", "x"),
            ("mod.py", "1", "2"),
        ],
        python=Path(sys.executable),
    )
    assert [r[1:] for r in results] == [(False, "missing-target"), (False, "ambiguous-target")]


@pytest.mark.allow_real_subprocess
def test_mutants_missing_test_file_baseline_fails(tmp_path: Path) -> None:
    _repo, worktree, sha = _mutants_repo(tmp_path)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(
            worktree=worktree,
            tests=["no_such_test.py"],
            mutants=[("mod.py", "return 1", "return 2")],
            python=Path(sys.executable),
        )
    assert ctx.value.state == foreman_land.MutantState.BASELINE_FAILED


@pytest.mark.allow_real_subprocess
def test_mutants_collection_error_baseline_fails(tmp_path: Path) -> None:
    _repo, worktree, sha = _mutants_repo(tmp_path)
    # A test file pytest cannot collect (syntax error) fails the baseline.
    (worktree / "test_broken.py").write_text("def broken(:\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(worktree), "add", "test_broken.py"], check=True)
    subprocess.run(["git", "-C", str(worktree), "commit", "-m", "broken"], check=True)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(
            worktree=worktree,
            tests=["test_broken.py"],
            mutants=[("mod.py", "return 1", "return 2")],
            python=Path(sys.executable),
        )
    assert ctx.value.state == foreman_land.MutantState.BASELINE_FAILED


@pytest.mark.allow_real_subprocess
def test_mutants_survivor_exits_declared_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import argparse

    monkeypatch.setattr(
        foreman_land, "mutants", lambda **kw: [("mod.py", False, "all-passed")]
    )
    args = argparse.Namespace(worktree="x", tests=[], mutant=[])
    with pytest.raises(failure_contract.DeclaredResult):
        foreman_land.cmd_mutants(args)


def _spy_git_and_forbid_past_clean_check(
    monkeypatch: pytest.MonkeyPatch,
) -> list[list[str]]:
    """Record git calls and raise if mutants goes past the clean-worktree refusal."""
    seen: list[list[str]] = []
    real_git = foreman_land._git

    def spy_git(argv, cwd):
        seen.append(list(argv))
        return real_git(argv, cwd)

    def forbidden(*args, **kwargs):
        raise AssertionError("mutants reached past the dirty-worktree refusal")

    monkeypatch.setattr(foreman_land, "_git", spy_git)
    monkeypatch.setattr(foreman_land.tempfile, "mkdtemp", forbidden)
    monkeypatch.setattr(foreman_land.worktree_provenance, "read_head", forbidden)
    monkeypatch.setattr(foreman_land, "_select_runner", forbidden)
    monkeypatch.setattr(foreman_land, "_run_pytest", forbidden)
    monkeypatch.setattr(foreman_land, "_run_bun", forbidden)
    return seen


@pytest.mark.allow_real_subprocess
def test_mutants_dirty_tracked_edit_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: the dirty-worktree refusal runs before snapshot, HEAD read and
    runner selection; mutant (drop the check) reaches the forbidden spies."""
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    (worktree / "mod.py").write_text(
        'VERSION = "1.0"\n\ndef value():\n    return 2\n', encoding="utf-8"
    )
    seen = _spy_git_and_forbid_past_clean_check(monkeypatch)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(
            worktree=worktree,
            tests=["test_sample.py"],
            mutants=[("mod.py", "return 1", "return 2")],
            python=tmp_path / "no-python",
        )
    assert ctx.value.state == foreman_land.LandState.WORKTREE_DIRTY
    assert seen == [["status", "--porcelain", "--untracked-files=all"]]


@pytest.mark.allow_real_subprocess
def test_mutants_untracked_file_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: an untracked file refuses before snapshot and runner; mutant
    (drop the check) reaches the forbidden spies."""
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    (worktree / "untracked.txt").write_text("x\n", encoding="utf-8")
    seen = _spy_git_and_forbid_past_clean_check(monkeypatch)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(
            worktree=worktree,
            tests=["test_sample.py"],
            mutants=[("mod.py", "return 1", "return 2")],
            python=tmp_path / "no-python",
        )
    assert ctx.value.state == foreman_land.LandState.WORKTREE_DIRTY
    assert seen == [["status", "--porcelain", "--untracked-files=all"]]


@pytest.mark.allow_real_subprocess
def test_mutants_cli_dirty_worktree_footer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Guard: the mutants CLI exits 2 with one worktree-dirty footer and the
    standard advice line on stderr for a dirty worktree."""
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    (worktree / "untracked.txt").write_text("x\n", encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "foreman_land.py",
            "mutants",
            "--worktree",
            str(worktree),
            "--tests",
            "test_sample.py",
            "--mutant",
            "mod.py",
            "return 1",
            "return 2",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        foreman_land.main()
    assert exc.value.code == 2
    lines = capsys.readouterr().err.splitlines()
    assert any("worktree is not clean" in line for line in lines)
    footer = [
        line
        for line in lines
        if line.startswith("[foreman_land] next:")
        or line.startswith("[foreman_land] reason=")
    ]
    expected_footer = [
        f"[foreman_land] next: {foreman_land._ADVICE[foreman_land.LandState.WORKTREE_DIRTY]}",
        "[foreman_land] reason=worktree-dirty",
    ]
    assert footer == expected_footer
    assert lines[-2:] == expected_footer


def _flips(source: str, lines: set[int]) -> list[tuple[int, str, str]]:
    """``(line, old, new)`` per generated mutant, checking each still compiles."""
    data = source.encode()
    found = []
    for m in foreman_land.generate_mutants(source, lines):
        compile(data[: m.start] + m.new.encode() + data[m.end :], "mutant", "exec")
        found.append((m.line, data[m.start : m.end].decode(), m.new))
    return found


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("a == b", "a != b"),
        ("a < b", "a <= b"),
        ("a > b", "a >= b"),
        ("a is b", "a is not b"),
        ("a in b", "a not in b"),
        ("a and b", "a or b"),
        ("True", "False"),
        ("0", "1"),
    ],
)
def test_generated_mutants_flip_each_operator_both_ways(old: str, new: str) -> None:
    assert _flips(f"x = {old}\n", {1}) == [(1, old, new)]
    assert _flips(f"x = {new}\n", {1}) == [(1, new, old)]


def test_generated_mutants_come_only_from_code_on_the_given_lines() -> None:
    source = (
        '"""doc: a == b and True"""\n'
        "# comment: 0 or False\n"
        "\u00e9 = 'True == 0'; x = a < b < c  # and True\n"
        "for q in w: n = 2\n"
        "y = a not \\\n  in b\n"
        "z = True\n"
    )
    assert _flips(source, {1, 2, 3, 4, 5, 6}) == [
        (3, "a < b < c", "a <= b < c"),
        (3, "a < b < c", "a < b <= c"),
        (5, "a not \\\n  in b", "a in b"),
    ]
    assert _flips("x = a and b and c\n", {1}) == [
        (1, "a and b and c", "a or (b and c)"),
        (1, "a and b and c", "a and b or c"),
    ]
    assert _flips("x = (a\n    < b)\n", {2}) == [(1, "a\n    < b", "a <= b")]


def _generate(worktree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    argv = ["mutants", "--generate", "--worktree", str(worktree)]
    argv += ["--tests", "test_sample.py", "--runner", "pytest"]
    monkeypatch.setattr(sys, "argv", ["foreman_land.py", *argv])
    foreman_land.main()


def _stage_generated(worktree: Path) -> None:
    """Stage three flips over two source files and one in a test file."""
    python = worktree / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o755)
    for name, text in {
        "mod.py": "def value():\n    return 1\n\nUNTESTED = 1 > 2\n",
        "other.py": "FLAG = True\n",
        "test_other.py": "FLAG = True\n",
    }.items():
        (worktree / name).write_text(text)
    subprocess.run(["git", "-C", str(worktree), "add", "*.py"], check=True)
    (worktree / "mod.py").write_text("unstaged = True\n")


@pytest.mark.allow_real_subprocess  # git and pytest in a temp repo only
def test_generate_reports_survivors_and_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    subprocess.run(["git", "-C", str(worktree), "rm", "-q", "--cached", "mod.py"], check=True)
    subprocess.run(["git", "-C", str(worktree), "commit", "-qm", "drop"], check=True)
    _stage_generated(worktree)
    monkeypatch.setattr(foreman_land, "_GENERATED_LIMIT", 3)
    _generate(worktree, monkeypatch)
    *survivors, total = capsys.readouterr().out.splitlines()
    assert [line.split(": ", 1)[1] for line in survivors] == [
        "other.py:1: True -> False",
        "mod.py:4: 1 > 2 -> 1 >= 2",
    ]
    assert re.findall(r"\d+", total) == ["3", "1", "1"]
    parser = foreman_land.build_parser()
    base = ["mutants", "--worktree", "w", "--tests", "t.py"]
    assert parser.parse_args([*base, "--generate"]).generate is True
    for extra in ([], ["--generate", "--mutant", "a", "b", "c"]):
        with pytest.raises(SystemExit):
            parser.parse_args([*base, *extra])


@pytest.mark.allow_real_subprocess  # git in a temp repo only
@pytest.mark.parametrize(("finished", "ran"), [(0, 0), (2, 1)])
def test_generate_stops_at_the_time_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    finished: int,
    ran: int,
) -> None:
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    _stage_generated(worktree)
    passed = ET.fromstring("<testsuite><testcase/></testsuite>")
    limits: list[float] = []

    def fake_run_pytest(python, copy, tests, junit, timeout):
        limits.append(timeout)
        clock[0] += 50
        return (0, passed) if len(limits) <= finished else (-1, None)

    clock = [0.0]
    monkeypatch.setattr(foreman_land.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(foreman_land, "_run_pytest", fake_run_pytest)
    _generate(worktree, monkeypatch)
    total = capsys.readouterr().out.splitlines()[-1]
    assert re.findall(r"\d+", total) == [str(ran), "0", str(3 - ran)]
    assert limits == [120 - 50 * index for index in range(len(limits))]


@pytest.mark.allow_real_subprocess  # git in a temp repo only
def test_staged_mutants_exclude_selected_test_and_skip_unhunked(
    tmp_path: Path,
) -> None:
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    _stage_generated(worktree)
    (worktree / "checks.py").write_text("CHECK = 1 == 2\n")
    subprocess.run(["git", "-C", str(worktree), "add", "checks.py"], check=True)
    found = foreman_land._staged_mutants(worktree, ["./checks.py"])
    assert {name for name, _source, _mutant in found} == {"mod.py", "other.py"}
    _commit_files(worktree, {"bad.py": "def broken(:\n"})
    (worktree / "bad.py").chmod(0o755)
    subprocess.run(["git", "-C", str(worktree), "add", "bad.py"], check=True)
    assert foreman_land._staged_mutants(worktree, []) == []


@pytest.mark.allow_real_subprocess  # git in a temp repo only
def test_generate_with_no_candidates_exits_zero_without_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    _generate(worktree, monkeypatch)
    assert "0 run, 0 caught, 0 skipped" in capsys.readouterr().out


def test_run_pytest_signal_return_is_error_not_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        foreman_land.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, -1, "", ""),
    )
    code, root = foreman_land._run_pytest(
        tmp_path / "python", tmp_path, ["t.py"], tmp_path / "j.xml", 5.0
    )
    assert (code, root) == (129, None)


# ── guard tests ──────────────────────────────────────────────────────────────
# Each test below pins one remaining guard. For this behaviour-preserving
# refactor the test passes on the pre-change code by construction; its red
# proof is a mutant run in a throwaway copy with that guard alone disabled and
# the test failing. Each comment names its guard and the observed mutant
# failure.


@pytest.mark.allow_real_subprocess
def test_dirty_worktree_refused_before_evidence(tmp_path: Path) -> None:
    """Guard: pre-evidence clean-worktree check. Mutant (drop the pre-check)
    still refuses after running evidence, but the marker from that first
    command exists."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    (worktree / "untracked.txt").write_text("x\n", encoding="utf-8")
    marker = tmp_path / "evidence-ran"
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(
            **_land_kwargs(repo, worktree, sha, tmp_path, evidence=[f"touch {marker}"])
        )
    assert ctx.value.state == foreman_land.LandState.WORKTREE_DIRTY
    assert not marker.exists()


@pytest.mark.allow_real_subprocess
def test_evidence_moving_head_stops_before_next_command(tmp_path: Path) -> None:
    """Guard: post-evidence reviewed-commit re-check. Mutant (drop it) runs the
    second evidence command and lands."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    main_before = _rev(repo, "main")
    marker = tmp_path / "second-ran"
    move = "git commit --allow-empty --no-verify -m moved"
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(
            **_land_kwargs(
                repo, worktree, sha, tmp_path, evidence=[move, f"touch {marker}"]
            )
        )
    assert ctx.value.state == foreman_land.LandState.WRONG_CHECKOUT
    assert not marker.exists()
    assert worktree.exists()
    assert _rev(repo, "main") == main_before


@pytest.mark.allow_real_subprocess
def test_evidence_dirtying_worktree_refused(tmp_path: Path) -> None:
    """Guard: post-evidence clean-worktree re-check. Mutant (drop it) runs the
    second evidence command and merges."""
    repo, bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    main_before = _rev(repo, "main")
    marker = tmp_path / "second-ran"
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(
            **_land_kwargs(
                repo,
                worktree,
                sha,
                tmp_path,
                evidence=["touch dirt.txt", f"touch {marker}"],
            )
        )
    assert ctx.value.state == foreman_land.LandState.WORKTREE_DIRTY
    assert not marker.exists()
    assert _rev(repo, "main") == main_before
    assert _rev(bare, "main") == main_before


@pytest.mark.allow_real_subprocess
def test_main_on_other_branch_refused(tmp_path: Path) -> None:
    """Guard: main-checkout merge-target check. Mutant (drop it) lands from the
    wrong branch."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    subprocess.run(
        ["git", "-C", str(repo), "checkout", "-q", "-b", "other"],
        check=True,
        capture_output=True,
    )
    marker = tmp_path / "evidence-ran"
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(
            **_land_kwargs(repo, worktree, sha, tmp_path, evidence=[f"touch {marker}"])
        )
    assert ctx.value.state == foreman_land.LandState.WRONG_CHECKOUT
    assert not marker.exists()


@pytest.mark.allow_real_subprocess
def test_main_detached_head_refused(tmp_path: Path) -> None:
    """Guard: readable current branch in main (masked by the merge-target
    comparison: empty branch still refuses WRONG_CHECKOUT)."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    subprocess.run(
        ["git", "-C", str(repo), "checkout", "-q", "--detach", "HEAD"],
        check=True,
        capture_output=True,
    )
    marker = tmp_path / "evidence-ran"
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(
            **_land_kwargs(repo, worktree, sha, tmp_path, evidence=[f"touch {marker}"])
        )
    assert ctx.value.state == foreman_land.LandState.WRONG_CHECKOUT
    assert not marker.exists()


@pytest.mark.allow_real_subprocess
def test_missing_integration_branch_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: declared integration branch must exist locally (masked by
    _merge_target's problem/ref halves, same state)."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    _set_control(
        tmp_path,
        monkeypatch,
        {
            "item": {
                "id": "atk-x",
                "status": "in-progress",
                "integration_branch": "release-1",
                "gate": {"required": True, "criteria": ["one", "two"]},
            }
        },
    )
    marker = tmp_path / "evidence-ran"
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(
            **_land_kwargs(repo, worktree, sha, tmp_path, evidence=[f"touch {marker}"])
        )
    assert ctx.value.state == foreman_land.LandState.WRONG_CHECKOUT
    assert not marker.exists()


@pytest.mark.allow_real_subprocess
def test_unattributed_worktree_branch_refused(tmp_path: Path) -> None:
    """Guard: unmarked worktree must sit on the slug branch. Passes the
    worktree's own clean HEAD as --sha so the attribution check is what
    refuses; mutant (drop it) lands."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    subprocess.run(
        ["git", "-C", str(worktree), "checkout", "-q", "-b", "other-branch"],
        check=True,
        capture_output=True,
    )
    marker = tmp_path / "evidence-ran"
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(
            **_land_kwargs(repo, worktree, sha, tmp_path, evidence=[f"touch {marker}"])
        )
    assert ctx.value.state == foreman_land.LandState.WRONG_CHECKOUT
    assert not marker.exists()


@pytest.mark.allow_real_subprocess
def test_foreign_marker_refused(tmp_path: Path) -> None:
    """Guard: a devstatus_item marker naming another slug refuses. Mutant
    (drop it) lands on the slug branch despite the marker."""
    import worktree_provenance

    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    assert worktree_provenance.write_marker(worktree, "other-item")
    marker = tmp_path / "evidence-ran"
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(
            **_land_kwargs(repo, worktree, sha, tmp_path, evidence=[f"touch {marker}"])
        )
    assert ctx.value.state == foreman_land.LandState.WRONG_CHECKOUT
    assert not marker.exists()


@pytest.mark.allow_real_subprocess
def test_missing_worktree_refused(tmp_path: Path) -> None:
    """Guard: no worktree on the slug branch refuses (masked by the
    attribution check when the branch was renamed)."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    subprocess.run(
        ["git", "-C", str(worktree), "branch", "-m", "other-branch"],
        check=True,
        capture_output=True,
    )
    marker = tmp_path / "evidence-ran"
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(
            **_land_kwargs(
                repo,
                worktree,
                sha,
                tmp_path,
                worktree=None,
                evidence=[f"touch {marker}"],
            )
        )
    assert ctx.value.state == foreman_land.LandState.WRONG_CHECKOUT
    assert not marker.exists()


@pytest.mark.allow_real_subprocess
def test_prunable_worktree_path_refused(tmp_path: Path) -> None:
    """Guard: an explicit --worktree path that is no longer a directory
    refuses (masked by read_head's WRONG_CHECKOUT when it is disabled)."""
    import shutil

    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    shutil.rmtree(worktree)
    marker = tmp_path / "evidence-ran"
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(
            **_land_kwargs(repo, worktree, sha, tmp_path, evidence=[f"touch {marker}"])
        )
    assert ctx.value.state == foreman_land.LandState.WRONG_CHECKOUT
    assert not marker.exists()


@pytest.mark.allow_real_subprocess
def test_unresolvable_sha_refused(tmp_path: Path) -> None:
    """Guard: --sha must resolve to a commit (masked by the HEAD comparison,
    same state and no evidence run)."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, _sha = _add_worktree(repo, "atk-x")
    marker = tmp_path / "evidence-ran"
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(
            **_land_kwargs(
                repo,
                worktree,
                "f" * 40,
                tmp_path,
                evidence=[f"touch {marker}"],
            )
        )
    assert ctx.value.state == foreman_land.LandState.WRONG_CHECKOUT
    assert not marker.exists()


@pytest.mark.allow_real_subprocess
def test_show_refusal_item_unready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: work_tracker show non-zero → ITEM_UNREADY. Mutant (drop the
    returncode check) parses the printed item and lands."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    _set_control(tmp_path, monkeypatch, {"show_exit": 3})
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == foreman_land.LandState.ITEM_UNREADY


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    "item",
    [
        {
            "id": "atk-x",
            "status": "open",
            "gate": {"required": True, "criteria": ["one", "two"]},
        },
        {
            "id": "atk-x",
            "status": "in-progress",
            "gate": {"required": False, "criteria": ["one", "two"]},
        },
        {
            "id": "atk-x",
            "status": "in-progress",
            "gate": {"required": True, "criteria": []},
        },
    ],
    ids=["wrong-status", "gate-not-required", "no-criteria"],
)
def test_item_validation_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, item: dict
) -> None:
    """Guard: _validate_item status/gate/criteria branches. Each mutant (drop
    one branch) lands."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    _set_control(tmp_path, monkeypatch, {"item": item})
    marker = tmp_path / "evidence-ran"
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(
            **_land_kwargs(repo, worktree, sha, tmp_path, evidence=[f"touch {marker}"])
        )
    assert ctx.value.state == foreman_land.LandState.ITEM_UNREADY
    assert not marker.exists()


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    "coverage",
    [
        [],
        {"coverage": []},
        {"coverage": {"1": "run:0"}},
        {"coverage": {"1": 5, "2": "run:0"}},
        {"coverage": {"1": "run:x", "2": "run:0"}},
        {"coverage": {"1": "run:5", "2": "run:0"}},
        {"coverage": {"1": "manual: ", "2": "run:0"}},
        {"coverage": {"1": "nope", "2": "run:0"}},
        None,
    ],
    ids=[
        "not-object",
        "coverage-not-object",
        "key-mismatch",
        "non-string",
        "bad-run-index",
        "run-index-out-of-range",
        "empty-manual",
        "unknown-prefix",
        "unreadable-file",
    ],
)
def test_coverage_validation_refuses(
    tmp_path: Path, coverage: object
) -> None:
    """Guard: _validate_coverage branches + unreadable coverage file. Each
    mutant (drop one branch) runs evidence."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    cov_path = tmp_path / "bad-coverage.json"
    if coverage is not None:
        cov_path.write_text(json.dumps(coverage), encoding="utf-8")
    kwargs = _land_kwargs(
        repo,
        worktree,
        sha,
        tmp_path,
        coverage_path=cov_path,
        evidence=[f"touch {tmp_path / 'evidence-ran'}"],
    )
    marker = tmp_path / "evidence-ran"
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**kwargs)
    assert ctx.value.state == foreman_land.LandState.COVERAGE_MISMATCH
    assert not marker.exists()


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    ("control", "state"),
    [
        ({"run_exit": 2}, foreman_land.LandState.RUN_REFUSED),
        ({"result_json": "[]"}, foreman_land.LandState.RUN_RESULT_UNREADABLE),
        ({"run_id": ""}, foreman_land.LandState.RUN_RESULT_UNREADABLE),
        ({"timed_out": True}, foreman_land.LandState.EVIDENCE_FAILED),
        ({"exit_code": False}, foreman_land.LandState.EVIDENCE_FAILED),
    ],
    ids=["run-refused", "non-object-result", "no-run-id", "timed-out", "bool-exit"],
)
def test_evidence_result_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    control: dict,
    state: object,
) -> None:
    """Guards: each _record_evidence result check refuses with its state.
    Mutants (drop one check) misclassify the run or surface an AttributeError."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    _set_control(tmp_path, monkeypatch, control)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == state
    assert ctx.value.code == 2


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    ("control", "state"),
    [
        ({"run_id": ""}, foreman_land.LandState.RUN_RESULT_UNREADABLE),
        ({"exit_code": 1}, foreman_land.LandState.EVIDENCE_FAILED),
    ],
    ids=["run-id-before-dirty", "exit-code-before-dirty"],
)
def test_evidence_result_precedes_worktree_state_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    control: dict,
    state: object,
) -> None:
    """Guard: result checks run before the post-evidence state re-check; a
    command that dirties the tree reports its result state. Mutant (move the
    state re-check ahead of the result checks) reports WORKTREE_DIRTY."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    _set_control(tmp_path, monkeypatch, control)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(
            **_land_kwargs(repo, worktree, sha, tmp_path, evidence=["touch dirt.txt"])
        )
    assert ctx.value.state == state


@pytest.mark.allow_real_subprocess
def test_evidence_temp_file_in_worktree_is_not_dirt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: the run-result temp file is cleaned before the post-evidence
    state check, so TMPDIR inside the reviewed worktree does not make the
    worktree look dirty (pre-fix code checked inside the temp dir)."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    monkeypatch.setenv("TMPDIR", str(worktree))
    monkeypatch.setattr(tempfile, "tempdir", str(worktree))
    foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert not worktree.exists()


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    ("control", "state"),
    [
        ({"gate_pass_exit": 1}, foreman_land.LandState.GATE_PASS_FAILED),
        ({"review_exit": 1}, foreman_land.LandState.REVIEW_FAILED),
        ({"approve_exit": 1}, foreman_land.LandState.APPROVE_FAILED),
    ],
    ids=["gate-pass", "review", "approve"],
)
def test_step_failure_states(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    control: dict,
    state: object,
) -> None:
    """Guards: gate-pass/review/approve child failures map to their states.
    Mutant (drop the child-returncode check) lands with exit 0."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    _set_control(tmp_path, monkeypatch, control)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == state


@pytest.mark.allow_real_subprocess
def test_close_failure_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: herdr close failure → CLOSE_FAILED after cleanup. Mutant (drop
    the returncode check) succeeds."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    _herdr_control(tmp_path, monkeypatch, {"close_exit": 1})
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == foreman_land.LandState.CLOSE_FAILED
    assert not worktree.exists()


@pytest.mark.allow_real_subprocess
def test_merge_failure_stops_before_push(tmp_path: Path) -> None:
    """Guard: non-fast-forward merge → MERGE_FAILED, nothing pushed.
    Mutant (drop the _git_ok check) pushes/continues."""
    repo, bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    (repo / "other.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "other.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "main moved"], check=True
    )
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == foreman_land.LandState.MERGE_FAILED
    assert _rev(bare, "main") != sha


@pytest.mark.allow_real_subprocess
def test_push_failure_refused(tmp_path: Path) -> None:
    """Guard: failed push → PUSH_FAILED, main already fast-forwarded.
    Mutant (drop the _git_ok check) succeeds despite no push."""
    repo, bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "remote",
            "set-url",
            "origin",
            str(tmp_path / "missing-remote.git"),
        ],
        check=True,
    )
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == foreman_land.LandState.PUSH_FAILED
    assert _rev(repo, "main") == sha
    assert _rev(bare, "main") != sha


@pytest.mark.allow_real_subprocess
def test_no_remote_lands_without_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: a repository with no remote still merges, closes and cleans up.
    Mutant (always push) stops at PUSH_FAILED after the merge."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    subprocess.run(["git", "-C", str(repo), "remote", "remove", "origin"], check=True)
    wt_log, herdr_log = tmp_path / "wt.log", tmp_path / "herdr.log"
    monkeypatch.setenv("FAKE_WT_LOG", str(wt_log))
    monkeypatch.setenv("FAKE_HERDR_LOG", str(herdr_log))
    foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert _rev(repo, "main") == sha
    assert wt_log.read_text().splitlines()[-2:] == ["review", "approve"]
    assert not worktree.exists()
    branches = subprocess.run(
        ["git", "-C", str(repo), "branch", "--format=%(refname:short)"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    assert branches == ["main"]
    assert len(herdr_log.read_text().splitlines()) == 1


@pytest.mark.allow_real_subprocess
def test_remote_not_named_origin_still_fails(tmp_path: Path) -> None:
    """Guard: only a repository with no remote at all skips the push.
    Mutant (skip when origin is missing) lands unpushed work silently."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    subprocess.run(
        ["git", "-C", str(repo), "remote", "rename", "origin", "upstream"], check=True
    )
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == foreman_land.LandState.PUSH_FAILED
    assert worktree.exists()


@pytest.mark.allow_real_subprocess
def test_unreadable_remotes_stop_before_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: a failed `git remote` is never read as "no remote".
    Mutant (ignore its exit status) merges and skips the push."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    before = _rev(repo, "main")
    wt_log = tmp_path / "wt.log"
    monkeypatch.setenv("FAKE_WT_LOG", str(wt_log))
    real = foreman_land._git

    def fake(argv: list[str], cwd: Path, **kw: object) -> object:
        if list(argv) == ["remote"]:
            return subprocess.CompletedProcess(argv, 128, "", "fatal: bad config")
        return real(argv, cwd, **kw)

    monkeypatch.setattr(foreman_land, "_git", fake)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == foreman_land.LandState.WRONG_CHECKOUT
    assert _rev(repo, "main") == before
    assert wt_log.read_text().splitlines() == ["show"]


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    ("failing", "state"),
    [
        (
            ["worktree", "remove"],
            foreman_land.LandState.WORKTREE_REMOVE_FAILED,
        ),
        (["branch", "-d"], foreman_land.LandState.BRANCH_DELETE_FAILED),
    ],
    ids=["worktree-remove", "branch-delete"],
)
def test_cleanup_git_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing: list[str],
    state: object,
) -> None:
    """Guards: cleanup git failures map to their states (only the named git
    call fails; every other call delegates to real git). Mutant (drop the
    _git_ok check) removes/closes without refusing."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    real_git = foreman_land._git

    def fake_git(argv, cwd):
        if list(argv[: len(failing)]) == failing:
            return subprocess.CompletedProcess(list(argv), 1, "", "boom")
        return real_git(argv, cwd)

    monkeypatch.setattr(foreman_land, "_git", fake_git)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == state


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    "raw", ["not-json{", "[]"], ids=["non-json", "non-object"]
)
def test_show_unreadable_item_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    """Guards: non-JSON and non-object show output → ITEM_UNREADY. Mutants
    (drop the decode/object checks) leak JSONDecodeError/AttributeError."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    _set_control(tmp_path, monkeypatch, {"show_raw": raw})
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == foreman_land.LandState.ITEM_UNREADY


@pytest.mark.allow_real_subprocess
def test_git_status_failure_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: an unreadable git status refuses WORKTREE_DIRTY before evidence.
    Mutant (drop it) raises AttributeError on proc."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    real_git = foreman_land._git

    def fake_git(argv, cwd):
        if list(argv[:1]) == ["status"]:
            return None
        return real_git(argv, cwd)

    monkeypatch.setattr(foreman_land, "_git", fake_git)
    marker = tmp_path / "evidence-ran"
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(
            **_land_kwargs(repo, worktree, sha, tmp_path, evidence=[f"touch {marker}"])
        )
    assert ctx.value.state == foreman_land.LandState.WORKTREE_DIRTY
    assert not marker.exists()


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    "control",
    [{"show_exit": 75}, {"gate_pass_exit": 75}],
    ids=["show", "gate-pass"],
)
def test_child_75_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, control: dict
) -> None:
    """Guard: show/gate-pass child exit 75 raises MigrationLockBusy, not a
    generic failure. Mutant (drop _raise_on_child_75) reports the generic state
    instead."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    _set_control(tmp_path, monkeypatch, control)
    with pytest.raises(migration_lock.MigrationLockBusy):
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))


@pytest.mark.allow_real_subprocess
@pytest.mark.regression(
    "foreman-land-exit75-after-evidence-no-rerun",
    "AssertionError: assert 'migration-lock' == 'run-outcome-unknown'",
)
def test_run_exit_75_after_evidence_runs_prints_safe_footer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A migration-lock exit 75 after the evidence command ran must report an
    unknown outcome with exit 75, not advise rerunning the command."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    marker = tmp_path / "evidence-ran"
    _set_control(tmp_path, monkeypatch, {"exit_after_run": 75})
    monkeypatch.chdir(repo)
    monkeypatch.setattr(
        foreman_land, "default_tool_paths", lambda: _tool_paths(tmp_path)
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "foreman_land.py",
            "land",
            "atk-x",
            "--sha",
            sha,
            "--agent",
            "atk-x",
            "--pane",
            "pane-1",
            "--coverage",
            str(_coverage(tmp_path)),
            "--verifier-token-file",
            str(tmp_path / "token"),
            "--worktree",
            str(worktree),
            "--evidence",
            f"echo ran >> {shlex.quote(str(marker))}",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        foreman_land.main()
    assert exc.value.code == 75
    lines = capsys.readouterr().err.rstrip("\n").splitlines()
    assert lines[-2].startswith("[foreman_land] next: ")
    assert lines[-1].split("reason=")[1] == "run-outcome-unknown"
    assert sum(line.startswith("[foreman_land] reason=") for line in lines) == 1
    assert marker.read_text(encoding="utf-8").splitlines() == ["ran"]


@pytest.mark.allow_real_subprocess
def test_herdr_close_75_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: herdr close exit 75 raises MigrationLockBusy. Mutant (drop
    _raise_on_child_75) reports CLOSE_FAILED instead."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    _herdr_control(tmp_path, monkeypatch, {"close_exit": 75})
    with pytest.raises(migration_lock.MigrationLockBusy):
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    ("control", "token"),
    [
        ({"cited_by_exit": 1, "cited_stdout": "CITED-KEEP-ONE"}, "CITED-KEEP-ONE"),
        ({"cited_by_exit": 2, "cited_stderr": "CITED-KEEP-TWO"}, "CITED-KEEP-TWO"),
    ],
    ids=["cited-by-exit-1", "cited-by-exit-2"],
)
def test_cited_by_nonzero_keeps_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    control: dict,
    token: str,
) -> None:
    """Guards: cited-by exit 1 and other non-zero keep the artifacts and
    forward the matching stream to stderr. Mutants (drop either branch) lose
    the forwarded token."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    digest = foreman_land.foreman_dir() / "atk-x-digest.json"
    digest.parent.mkdir(parents=True, exist_ok=True)
    digest.write_text('{"offers": []}', encoding="utf-8")
    budget = digest.with_name("atk-x-size-budget.json")
    budget.write_text("{}", encoding="utf-8")
    _set_control(tmp_path, monkeypatch, control)
    foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert digest.exists()
    assert budget.exists()
    assert token in capsys.readouterr().err


@pytest.mark.allow_real_subprocess
def test_no_artifacts_skips_cited_by(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: no foreman artifacts → cited-by is never invoked. Mutant (drop
    the early return) calls cited-by with an empty file list."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    (foreman_land.foreman_dir() / "atk-x-digest.json").unlink(missing_ok=True)
    log = tmp_path / "wt.log"
    monkeypatch.setenv("FAKE_WT_LOG", str(log))
    foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert "cited-by" not in log.read_text(encoding="utf-8").split()


@pytest.mark.allow_real_subprocess
def test_cleanup_removes_every_owned_file(tmp_path: Path) -> None:
    """Guard: every <slug>-<purpose> file, folder and lock is removed."""
    directory = _seed_items("atk-x")
    files = _write(directory, "atk-x-launch.json", "atk-x-launch.err", "atk-x-digest.json", "atk-x.lock", "atk-x-hud-compare.sh")
    folder = directory / "atk-x"
    folder.mkdir()
    _land_cleanup(tmp_path)
    assert not any(path.exists() for path in files)
    assert not folder.exists()


@pytest.mark.allow_real_subprocess
def test_cleanup_keeps_longer_slug_files(tmp_path: Path) -> None:
    """Guard: another item whose slug extends this one keeps its files."""
    directory = _seed_items("atk-x", "atk-x-gen")
    owned, other, other_digest = _write(directory, "atk-x-launch.json", "atk-x-gen-launch.json", "atk-x-gen-digest.json", "atk-x-gen.lock")[:3]
    _land_cleanup(tmp_path)
    assert not owned.exists()
    assert other.exists() and other_digest.exists()
    _land_cleanup(tmp_path, "atk-x-gen")
    assert not other.exists() and not other_digest.exists()


@pytest.mark.allow_real_subprocess
def test_cleanup_keeps_run_named_files(tmp_path: Path) -> None:
    """Guard: run artifacts starting with the item's slug survive."""
    directory = _seed_items("atk-x")
    owned = _write(directory, "atk-x-launch.json")[0]
    runs = _write(directory, "atk-x-2026-12-31-handoff.md", "atk-x-2026-12-31-watch-state.json",
                  "atk-x-2026-12-31-watch-state.json.lock", "atk-x-2026-12-31-launch.err",
                  "atk-x-nightly-authority.json", "atk-x-nightly-watch-state.json.lock", "atk-x-r1-parked.jsonl", "atk-x-r2-coordinator.json", "atk-x-handoff.md")
    _land_cleanup(tmp_path)
    assert not owned.exists() and all(path.exists() for path in runs)


@pytest.mark.allow_real_subprocess
def test_corrupt_item_store_deletes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    """Guard: an unreadable item list aborts cleanup but not landing."""
    directory = _seed_items("atk-x")
    owned, digest = _write(directory, "atk-x-launch.json", "atk-x-digest.json")
    work_tracker_storage.items_file().write_text("{corrupt", encoding="utf-8")
    log = tmp_path / "wt.log"
    monkeypatch.setenv("FAKE_WT_LOG", str(log))
    _land_cleanup(tmp_path)
    assert owned.exists() and digest.exists()
    assert "cannot read item list" in capsys.readouterr().err
    assert "cited-by" not in log.read_text(encoding="utf-8").split()


@pytest.mark.allow_real_subprocess
def test_cleanup_avoids_prefixed_dirs_and_symlinks(tmp_path: Path) -> None:
    """Guard: only the exact <slug>/ directory is removed recursively."""
    directory = _seed_items("atk-x")
    owned = _write(directory, "atk-x-launch.json")[0]
    (directory / "atk-x-cache").mkdir()
    _write(directory / "atk-x-cache", "keep.txt")
    outside = tmp_path / "outside"
    outside.mkdir()
    _write(outside, "keep.txt")
    (directory / "atk-x").symlink_to(outside, target_is_directory=True)
    (directory / "atk-x-link").symlink_to(outside, target_is_directory=True)
    _land_cleanup(tmp_path)
    assert not owned.exists() and (directory / "atk-x-cache" / "keep.txt").exists()
    assert (outside / "keep.txt").exists() and (directory / "atk-x").is_symlink()
    assert not (directory / "atk-x-link").exists()


@pytest.mark.allow_real_subprocess
def test_land_step_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Guard: the landing step order the foreman skill relies on (show,
    evidence, gate-pass, review, approve, cited-by)."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    digest = foreman_land.foreman_dir() / "atk-x-digest.json"
    digest.parent.mkdir(parents=True, exist_ok=True)
    digest.write_text('{"offers": []}', encoding="utf-8")
    log = tmp_path / "wt.log"
    monkeypatch.setenv("FAKE_WT_LOG", str(log))
    foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert log.read_text(encoding="utf-8").split() == [
        "show",
        "run",
        "gate-pass",
        "review",
        "approve",
        "cited-by",
    ]


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize("config_text", [None, "{}"], ids=["missing-file", "missing-key"])
def test_land_refuses_repo_not_on_land_allowed_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _toolkit_home: Path,
    config_text: str | None,
) -> None:
    """Default-empty allow list refuses before tracker calls or side effects."""
    repo, bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    before = (_rev(repo, "main"), _rev(bare, "main"), _rev(repo, "atk-x"))
    digest = foreman_land.foreman_dir() / "atk-x-digest.json"
    digest.parent.mkdir(parents=True, exist_ok=True)
    digest.write_text('{"offers": []}', encoding="utf-8")
    if config_text is None:
        _toolkit_home.unlink(missing_ok=True)
    else:
        _toolkit_home.write_text(config_text, encoding="utf-8")
    log, herdr_log, marker = (tmp_path / n for n in ("wt.log", "herdr.log", "ran"))
    monkeypatch.setenv("FAKE_WT_LOG", str(log))
    monkeypatch.setenv("FAKE_HERDR_LOG", str(herdr_log))
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(
            **_land_kwargs(repo, worktree, sha, tmp_path, evidence=[f"touch {marker}"])
        )
    assert ctx.value.state == foreman_land.LandState.REPO_NOT_ALLOWED
    assert ctx.value.code == 2
    assert not log.exists() and not herdr_log.exists() and not marker.exists()
    assert (_rev(repo, "main"), _rev(bare, "main"), _rev(repo, "atk-x")) == before
    assert worktree.exists() and digest.exists()


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    "config_bytes", [b"{not json", None], ids=["invalid-json", "unreadable"]
)
def test_land_refuses_config_it_cannot_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _toolkit_home: Path,
    config_bytes: bytes | None,
) -> None:
    """Malformed or unreadable config refuses before tracker calls."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    if config_bytes is None:
        _toolkit_home.unlink()
        _toolkit_home.mkdir()
    else:
        _toolkit_home.write_bytes(config_bytes)
    log = tmp_path / "wt.log"
    monkeypatch.setenv("FAKE_WT_LOG", str(log))
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == foreman_land.LandState.REPO_NOT_ALLOWED
    assert ctx.value.code == 2
    assert not log.exists() and worktree.exists()


@pytest.mark.allow_real_subprocess
def test_listed_repo_lands_after_unlisted_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _toolkit_home: Path
) -> None:
    """Positive control: empty list refuses, then the listed repo lands."""
    repo, bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    _toolkit_home.write_text("{}", encoding="utf-8")
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == foreman_land.LandState.REPO_NOT_ALLOWED
    _toolkit_home.write_text('{"land_allowed_repos": ["repo"]}', encoding="utf-8")
    log = tmp_path / "wt.log"
    monkeypatch.setenv("FAKE_WT_LOG", str(log))
    foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert _rev(repo, "main") == sha and _rev(bare, "main") == sha
    assert not worktree.exists()
    assert log.read_text(encoding="utf-8").split() == [
        "show", "run", "gate-pass", "review", "approve",
    ]


@pytest.mark.allow_real_subprocess
def test_land_keys_allowlist_on_worktree_repo_not_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _toolkit_home: Path
) -> None:
    """--worktree from another repo keys the check on the worktree's repo."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, sha = _add_worktree(repo, "atk-x")
    caller, _caller_bare = _init_repo(tmp_path / "other")
    caller_main = _rev(caller, "main")
    _toolkit_home.write_text('{"land_allowed_repos": ["other"]}', encoding="utf-8")
    log = tmp_path / "wt.log"
    monkeypatch.setenv("FAKE_WT_LOG", str(log))
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(caller, worktree, sha, tmp_path))
    assert ctx.value.state == foreman_land.LandState.REPO_NOT_ALLOWED
    assert not log.exists() and _rev(caller, "main") == caller_main
    assert worktree.exists()


def test_land_cli_refusal_prints_one_footer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Guard: the CLI wrapper prints exit 2 and exactly one trailing footer."""
    def _refuse(**kwargs: object) -> None:
        raise failure_contract.FailureExit(2, foreman_land.LandState.REPO_NOT_ALLOWED)

    monkeypatch.setattr(foreman_land, "land", _refuse)
    monkeypatch.setattr(sys, "argv", [
        "foreman_land.py", "land", "atk-x", "--sha", "x", "--agent", "a",
        "--pane", "p", "--coverage", "c", "--verifier-token-file", "t",
    ])
    with pytest.raises(SystemExit) as exc:
        foreman_land.main()
    assert exc.value.code == 2
    lines = capsys.readouterr().err.splitlines()
    assert lines[-2].startswith("[foreman_land] next: ")
    assert lines[-1] == "[foreman_land] reason=repo-not-allowed"
    assert sum(line.startswith("[foreman_land] reason=") for line in lines) == 1


@pytest.mark.regression("land-verifier-token-preflight", "Failed: DID NOT RAISE FailureExit")
@pytest.mark.allow_real_subprocess
def test_verifier_token_preflight_refuses_before_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, worktree, sha, log = _verifier_setup(tmp_path, monkeypatch, exit_code=1)
    with pytest.raises(failure_contract.FailureExit) as exc:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert exc.value.state == foreman_land.LandState.VERIFIER_TOKEN_INVALID
    assert exc.value.code == 2
    assert log.read_text(encoding="utf-8").splitlines() == [
        "show",
        json.dumps(["verifier-check", "atk-x", "--verifier-token-file", str(tmp_path / "token")]),
    ]


@pytest.mark.regression("land-verifier-check-error-diagnostic", "Failed: DID NOT RAISE FailureExit")
@pytest.mark.allow_real_subprocess
def test_verifier_check_error_diagnostic_forwarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    repo, worktree, sha, log = _verifier_setup(
        tmp_path, monkeypatch, exit_code=2, stderr="store unreadable"
    )
    with pytest.raises(failure_contract.FailureExit) as exc:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert exc.value.state == foreman_land.LandState.VERIFIER_TOKEN_INVALID
    assert exc.value.code == 2
    assert log.read_text(encoding="utf-8").splitlines() == [
        "show",
        json.dumps(["verifier-check", "atk-x", "--verifier-token-file", str(tmp_path / "token")]),
    ]
    assert "store unreadable" in capsys.readouterr().err


@pytest.mark.regression("land-verifier-preflight-order", "Right contains one more item: 'cited-by'")
@pytest.mark.allow_real_subprocess
def test_verifier_item_preflight_runs_before_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, worktree, sha, log = _verifier_setup(tmp_path, monkeypatch)
    digest = foreman_land.foreman_dir() / "atk-x-digest.json"
    digest.parent.mkdir(parents=True, exist_ok=True)
    digest.write_text('{"offers": []}', encoding="utf-8")
    foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert log.read_text(encoding="utf-8").splitlines() == [
        "show",
        json.dumps(["verifier-check", "atk-x", "--verifier-token-file", str(tmp_path / "token")]),
        "run", "gate-pass", "review", "approve", "cited-by",
    ]


@pytest.mark.allow_real_subprocess
def test_provenance_mismatch_blocks_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: provenance mismatch refuses before worktree removal; mutant
    (drop it) removes the worktree and closes the tab."""
    repo, _bare = _init_repo(tmp_path / "repo")
    (repo / ".guard-rails.json").write_text(
        json.dumps({"provenance_roots": ["evidence"]}), encoding="utf-8"
    )
    (repo / ".gitignore").write_text("evidence/\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", ".guard-rails.json", ".gitignore"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "provenance roots"], check=True
    )
    worktree, sha = _add_worktree(repo, "atk-x")
    (repo / "evidence").mkdir()
    (repo / "evidence" / "note.txt").write_text("main copy\n", encoding="utf-8")
    (worktree / "evidence").mkdir()
    (worktree / "evidence" / "note.txt").write_text("worktree\n", encoding="utf-8")
    herdr_log = tmp_path / "herdr.log"
    monkeypatch.setenv("FAKE_HERDR_LOG", str(herdr_log))
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == foreman_land.LandState.PROVENANCE_UNVERIFIED
    assert worktree.exists()
    assert not herdr_log.exists()


@pytest.mark.allow_real_subprocess
def test_provenance_matching_twin_allows_removal(tmp_path: Path) -> None:
    """Positive control for the byte comparison: byte-identical ignored twins
    pass the provenance check and the worktree is removed."""
    repo, _bare = _init_repo(tmp_path / "repo")
    (repo / ".guard-rails.json").write_text(
        json.dumps({"provenance_roots": ["evidence"]}), encoding="utf-8"
    )
    (repo / ".gitignore").write_text("evidence/\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", ".guard-rails.json", ".gitignore"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "provenance roots"], check=True
    )
    worktree, sha = _add_worktree(repo, "atk-x")
    for base in (repo, worktree):
        (base / "evidence").mkdir()
        (base / "evidence" / "note.txt").write_text("same\n", encoding="utf-8")
    foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert not worktree.exists()


@pytest.mark.parametrize(
    ("rel", "require_file"),
    [
        ("{copy}/mod.py", False),
        ("sub/../mod.py", False),
        ("link.py", True),
        ("missing.py", True),
        ("sub", True),
    ],
    ids=["absolute-in-copy", "dotdot-resolves-inside", "symlink-escape", "missing", "directory"],
)
def test_inside_copy_refuses_escape_or_nonfile(
    tmp_path: Path, rel: str, require_file: bool
) -> None:
    """Guard: _inside_copy containment/file checks. Each mutant (drop one
    check) accepts its path."""
    copy = tmp_path / "copy"
    copy.mkdir()
    (copy / "mod.py").write_text("v = 1\n", encoding="utf-8")
    (copy / "sub").mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")
    (copy / "link.py").symlink_to(outside)
    target = rel.format(copy=copy) if "{copy}" in rel else rel
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land._inside_copy(copy, target, require_file=require_file)
    assert ctx.value.state == foreman_land.MutantState.SNAPSHOT_FAILED


def test_junit_counts_keeps_failure_and_error_separate() -> None:
    """Guard: a testcase with both a failure and an error child counts both
    (an elif would drop the error and mislabel the mutant as caught)."""
    root = ET.fromstring(
        '<testsuite><testcase name="t"><failure/><error/></testcase></testsuite>'
    )
    counts = foreman_land._junit_counts(root)
    assert (counts.total, counts.passing, counts.failures, counts.errors) == (
        1,
        0,
        1,
        1,
    )


@pytest.mark.allow_real_subprocess
def test_mutants_missing_python(tmp_path: Path) -> None:
    """Guard: missing interpreter → SNAPSHOT_FAILED. Mutant (drop the check)
    raises FileNotFoundError when pytest is launched."""
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(
            worktree=worktree,
            tests=["test_sample.py"],
            mutants=[("mod.py", "return 1", "return 2")],
            python=tmp_path / "no-python",
        )
    assert ctx.value.state == foreman_land.MutantState.SNAPSHOT_FAILED


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("empty-repo", foreman_land.MutantState.SNAPSHOT_FAILED),
        ("plain-dir", foreman_land.LandState.WORKTREE_DIRTY),
    ],
)
def test_mutants_unreadable_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, expected: object
) -> None:
    """Guard: no snapshot is created for an unreadable worktree. empty-repo
    pins the unreadable-HEAD refusal (mutant dropping the whole check reaches
    mkdtemp; either half alone is masked because read_head returns a problem
    together with full_sha None); plain-dir pins the clean-worktree
    refusal's precedence (mutant dropping the guard falls through to
    read_head → SNAPSHOT_FAILED, failing the state assertion)."""
    target = tmp_path / kind
    target.mkdir()
    if kind == "empty-repo":
        subprocess.run(["git", "init", "-q", str(target)], check=True)

    def forbidden(prefix: str = "") -> str:
        raise AssertionError("snapshot created for an unreadable worktree")

    monkeypatch.setattr(foreman_land.tempfile, "mkdtemp", forbidden)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(
            worktree=target,
            tests=["test_sample.py"],
            mutants=[("mod.py", "return 1", "return 2")],
            python=Path(sys.executable),
        )
    assert ctx.value.state == expected


@pytest.mark.allow_real_subprocess
def test_mutants_clone_failure_cleans_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: clone failure → SNAPSHOT_FAILED, checkout is not attempted, and
    the temp dir is removed. Mutant (drop either check/cleanup) flips an assert."""
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    scratch = tmp_path / "scratch"

    def fake_mkdtemp(prefix: str = "") -> str:
        scratch.mkdir(parents=True, exist_ok=True)
        return str(scratch)

    monkeypatch.setattr(foreman_land.tempfile, "mkdtemp", fake_mkdtemp)
    seen: list[list[str]] = []
    real_git = foreman_land._git

    def fake_git(argv, cwd):
        seen.append(list(argv))
        if argv and list(argv[:1]) == ["clone"]:
            return subprocess.CompletedProcess(list(argv), 1, "", "clone failed")
        return real_git(argv, cwd)

    monkeypatch.setattr(foreman_land, "_git", fake_git)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(
            worktree=worktree,
            tests=["test_sample.py"],
            mutants=[("mod.py", "return 1", "return 2")],
            python=Path(sys.executable),
        )
    assert ctx.value.state == foreman_land.MutantState.SNAPSHOT_FAILED
    assert not scratch.exists()
    assert not any(argv[:1] == ["checkout"] for argv in seen)


@pytest.mark.allow_real_subprocess
def test_mutants_checkout_failure_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: checkout failure → SNAPSHOT_FAILED before any baseline run.
    Mutant (drop it) reaches the baseline hook."""
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    real_git = foreman_land._git

    def fake_git(argv, cwd):
        if argv and list(argv[:2]) == ["checkout", "--detach"]:
            return subprocess.CompletedProcess(list(argv), 1, "", "checkout failed")
        return real_git(argv, cwd)

    def forbidden(python, copy, tests, junit, timeout):
        raise AssertionError("baseline ran after a failed checkout")

    monkeypatch.setattr(foreman_land, "_git", fake_git)
    monkeypatch.setattr(foreman_land, "_run_pytest", forbidden)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(
            worktree=worktree,
            tests=["test_sample.py"],
            mutants=[],
            python=Path(sys.executable),
        )
    assert ctx.value.state == foreman_land.MutantState.SNAPSHOT_FAILED


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize("failing", ["reset", "clean"])
def test_mutants_trial_reset_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """Guard: trial reset/clean failures refuse SNAPSHOT_FAILED, and clean
    still runs after reset. Mutants: ignoring reset or clean, or cleaning
    before reset, all flip this test."""
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    seen: list[list[str]] = []
    real_git = foreman_land._git

    def fake_git(argv, cwd):
        seen.append(list(argv))
        if failing == "reset" and list(argv[:2]) == ["reset", "--hard"]:
            return subprocess.CompletedProcess(list(argv), 1, "", "reset failed")
        if failing == "clean" and list(argv[:2]) == ["clean", "-fdx"]:
            return subprocess.CompletedProcess(list(argv), 1, "", "clean failed")
        return real_git(argv, cwd)

    monkeypatch.setattr(foreman_land, "_git", fake_git)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(
            worktree=worktree,
            tests=["test_sample.py"],
            mutants=[("mod.py", "return 1", "return 2")],
            python=Path(sys.executable),
        )
    assert ctx.value.state == foreman_land.MutantState.SNAPSHOT_FAILED
    reset_at = next(i for i, a in enumerate(seen) if a[:2] == ["reset", "--hard"])
    clean_at = next(i for i, a in enumerate(seen) if a[:2] == ["clean", "-fdx"])
    assert reset_at < clean_at


@pytest.mark.allow_real_subprocess
def test_mutant_identical_old_new_missing_target(tmp_path: Path) -> None:
    """Guard: old == new is reported missing-target without touching code.
    Mutant (drop the check) applies an identical replacement and runs."""
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    results = foreman_land.mutants(
        worktree=worktree,
        tests=["test_sample.py"],
        mutants=[("mod.py", "return 1", "return 1")],
        python=Path(sys.executable),
    )
    assert results == [("mod.py", False, "missing-target")]


@pytest.mark.allow_real_subprocess
def test_mutants_all_skipped_baseline_fails(tmp_path: Path) -> None:
    """Guard: baseline with no passing test → BASELINE_FAILED. Mutant (drop
    the passing count) proceeds to the mutant trial."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, _sha = _add_worktree(repo, "atk-x")
    _commit_files(
        worktree,
        {
            "test_skip.py": (
                "import pytest\n\n"
                "@pytest.mark.skip\n"
                "def test_a():\n"
                "    assert True\n"
            ),
        },
    )
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(
            worktree=worktree,
            tests=["test_skip.py"],
            mutants=[("work.py", "x = 1", "x = 2")],
            python=Path(sys.executable),
        )
    assert ctx.value.state == foreman_land.MutantState.BASELINE_FAILED


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    ("mutant_result", "state"),
    [
        ((-1, None), foreman_land.MutantState.MUTANT_TIMEOUT),
        ((1, None), foreman_land.MutantState.REPORT_UNREADABLE),
    ],
    ids=["timeout", "unreadable-report"],
)
def test_mutants_run_pytest_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutant_result: tuple[int, None],
    state: object,
) -> None:
    """Guards: mutant timeout → MUTANT_TIMEOUT; unreadable report →
    REPORT_UNREADABLE. Baseline call runs for real; mutants (drop either
    check) misclassify the run instead of refusing."""
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    real_run_pytest = foreman_land._run_pytest
    calls = {"n": 0}

    def fake_run_pytest(python, copy, tests, junit, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            return real_run_pytest(python, copy, tests, junit, timeout)
        return mutant_result

    monkeypatch.setattr(foreman_land, "_run_pytest", fake_run_pytest)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(
            worktree=worktree,
            tests=["test_sample.py"],
            mutants=[("mod.py", "return 1", "return 2")],
            python=Path(sys.executable),
        )
    assert ctx.value.state == state


@pytest.mark.allow_real_subprocess
def test_mutant_teardown_error_classified_test_error(tmp_path: Path) -> None:
    """Guard: a mutant that makes the suite error (not fail an assertion) is
    not caught — reason test-error. Mutant (drop the branch) reports
    all-passed."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, _sha = _add_worktree(repo, "atk-x")
    _commit_files(
        worktree,
        {
            "mod.py": "def value():\n    return 1\n",
            "test_teardown.py": (
                "import pytest\n"
                "from mod import value\n\n"
                "@pytest.fixture\n"
                "def f():\n"
                "    yield\n"
                "    if value() == 2:\n"
                "        raise RuntimeError('teardown')\n\n"
                "def test_ok(f):\n"
                "    assert value() >= 1\n"
            ),
        },
    )
    results = foreman_land.mutants(
        worktree=worktree,
        tests=["test_teardown.py"],
        mutants=[("mod.py", "return 1", "return 2")],
        python=Path(sys.executable),
    )
    assert results == [("mod.py", False, "test-error")]


@pytest.mark.allow_real_subprocess
def test_mutant_zero_tests_classified_zero_tests(tmp_path: Path) -> None:
    """Guard: a mutant that leaves pytest with zero tests collected is not
    caught — reason zero-tests. Mutant (drop the branch) reports all-passed."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, _sha = _add_worktree(repo, "atk-x")
    _commit_files(
        worktree,
        {
            "mod.py": "def value():\n    return 1\n",
            "test_collect.py": (
                "from mod import value\n\n"
                "if value() == 1:\n"
                "    def test_only():\n"
                "        assert True\n"
            ),
        },
    )
    results = foreman_land.mutants(
        worktree=worktree,
        tests=["test_collect.py"],
        mutants=[("mod.py", "return 1", "return 2")],
        python=Path(sys.executable),
    )
    assert results == [("mod.py", False, "zero-tests")]


@pytest.mark.allow_real_subprocess
def test_mutants_validates_all_paths_before_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: mutant paths are validated before the baseline runs. Mutant
    (drop the pre-baseline call) reaches the baseline hook."""
    _repo, worktree, _sha = _mutants_repo(tmp_path)

    def forbidden(python, copy, tests, junit, timeout):
        raise AssertionError("baseline ran before mutant paths were validated")

    monkeypatch.setattr(foreman_land, "_run_pytest", forbidden)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(
            worktree=worktree,
            tests=["test_sample.py"],
            mutants=[("missing.py", "return 1", "return 1")],
            python=Path(sys.executable),
        )
    assert ctx.value.state == foreman_land.MutantState.SNAPSHOT_FAILED


@pytest.mark.allow_real_subprocess
def test_mutants_revalidates_target_after_trial_tamper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: per-write _inside_copy re-validation. Trial code marks mod.py
    skip-worktree and swaps it for a symlink outside the copy; reset keeps the
    symlink, so the write must refuse SNAPSHOT_FAILED. Mutant (reuse the
    pre-baseline path) writes through the symlink and returns a mutant result."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, _sha = _add_worktree(repo, "atk-x")
    outside = tmp_path / "outside_mod.py"
    outside.write_text("def value():\n    return 1\n", encoding="utf-8")
    monkeypatch.setenv("OUTSIDE_MOD", str(outside))
    _commit_files(
        worktree,
        {
            "mod.py": "def value():\n    return 1\n",
            "test_tamper.py": (
                "import os, subprocess\n"
                "from pathlib import Path\n"
                "from mod import value\n\n"
                "def test_value_and_tamper():\n"
                "    assert value() == 1\n"
                "    subprocess.run(\n"
                "        ['git', 'update-index', '--skip-worktree', 'mod.py'], check=True\n"
                "    )\n"
                "    target = Path('mod.py')\n"
                "    target.unlink()\n"
                "    target.symlink_to(os.environ['OUTSIDE_MOD'])\n"
            ),
        },
    )
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(
            worktree=worktree,
            tests=["test_tamper.py"],
            mutants=[("mod.py", "return 1", "return 2")],
            python=Path(sys.executable),
        )
    assert ctx.value.state == foreman_land.MutantState.SNAPSHOT_FAILED


@pytest.mark.allow_real_subprocess
def test_mutants_test_path_containment_before_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: --tests paths are containment-checked before the baseline runs.
    Mutant (drop the tests loop) reaches the baseline hook."""
    _repo, worktree, _sha = _mutants_repo(tmp_path)

    def forbidden(python, copy, tests, junit, timeout):
        raise AssertionError("baseline ran after an escaping --tests path")

    monkeypatch.setattr(foreman_land, "_run_pytest", forbidden)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(
            worktree=worktree,
            tests=[str(tmp_path / "escape_test.py")],
            mutants=[],
            python=Path(sys.executable),
        )
    assert ctx.value.state == foreman_land.MutantState.SNAPSHOT_FAILED


@pytest.mark.allow_real_subprocess
def test_mutants_revalidates_target_after_mutant_trial_tamper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: per-write _inside_copy re-validation against a path invalidated
    by a mutant trial (not the baseline). Trial code swaps mod.py for an
    external symlink; reset keeps it, so the second mutant's write must refuse
    SNAPSHOT_FAILED. Mutant (cache the target validated after baseline) writes
    through the symlink and returns a result."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, _sha = _add_worktree(repo, "atk-x")
    outside = tmp_path / "outside_mod.py"
    outside.write_text("def value():\n    return 1\n", encoding="utf-8")
    monkeypatch.setenv("OUTSIDE_MOD", str(outside))
    _commit_files(
        worktree,
        {
            "mod.py": "def value():\n    return 1\n",
            "test_tamper.py": (
                "import os, subprocess\n"
                "from pathlib import Path\n"
                "from mod import value\n\n"
                "def test_value_and_tamper():\n"
                "    if value() == 2:\n"
                "        subprocess.run(\n"
                "            ['git', 'update-index', '--skip-worktree', 'mod.py'], check=True\n"
                "        )\n"
                "        target = Path('mod.py')\n"
                "        target.unlink()\n"
                "        target.symlink_to(os.environ['OUTSIDE_MOD'])\n"
                "        return\n"
                "    assert value() == 1\n"
            ),
        },
    )
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(
            worktree=worktree,
            tests=["test_tamper.py"],
            mutants=[
                ("mod.py", "return 1", "return 2"),
                ("mod.py", "return 1", "return 2"),
            ],
            python=Path(sys.executable),
        )
    assert ctx.value.state == foreman_land.MutantState.SNAPSHOT_FAILED


@pytest.mark.allow_real_subprocess
def test_mutant_failure_and_teardown_error_not_caught(tmp_path: Path) -> None:
    """Guard: a report carrying both a failure and an error is test-error, not
    caught. Mutant (drop no_errors from the caught branch) calls it caught."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, _sha = _add_worktree(repo, "atk-x")
    _commit_files(
        worktree,
        {
            "mod.py": "def value():\n    return 1\n",
            "test_both.py": (
                "import pytest\n"
                "from mod import value\n\n"
                "@pytest.fixture\n"
                "def f():\n"
                "    yield\n"
                "    if value() == 2:\n"
                "        raise RuntimeError('teardown')\n\n"
                "def test_fail_and_error(f):\n"
                "    assert value() == 1\n"
            ),
        },
    )
    results = foreman_land.mutants(
        worktree=worktree,
        tests=["test_both.py"],
        mutants=[("mod.py", "return 1", "return 2")],
        python=Path(sys.executable),
    )
    assert results == [("mod.py", False, "test-error")]


_BUN = shutil.which("bun")


def _bun_repo(base: Path, files: dict[str, str]) -> Path:
    repo, _bare = _init_repo(base / "repo")
    worktree, _sha = _add_worktree(repo, "atk-x")
    _commit_files(worktree, files)
    return worktree


def _bun_xml(*files: str, failing: str | None = None) -> str:
    return "<testsuites>" + "".join(
        f'<testcase file="{f}">' + ("<failure/>" if f == failing else "") + "</testcase>" for f in files
    ) + "</testsuites>"


def _fake_bun(base: Path, baseline: str, mutant: str | None = None) -> tuple[Path, Path]:
    base.mkdir(parents=True, exist_ok=True)
    log, count, script = base / "fake-bun.log", base / "fake-bun.count", base / "fake-bun"
    script.write_text(
        "#!/usr/bin/env python3\nimport sys\n" f"log, count = {str(log)!r}, {str(count)!r}\n"
        "open(log, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        "try:\n    n = int(open(count).read())\nexcept FileNotFoundError:\n    n = 0\n"
        "open(count, 'w').write(str(n + 1))\n"
        "out = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--reporter-outfile='))\n"
        f"open(out, 'w').write({baseline!r} if n == 0 else {mutant or baseline!r})\n"
        "sys.exit(0 if n == 0 else 1)\n"
    )
    script.chmod(0o755)
    return script, log


@pytest.mark.allow_real_subprocess  # pytest runs only in a throwaway copy
def test_generated_mutants_run_serially_when_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    _commit_files(worktree, {
        ".gitignore": ".venv\n",
        "pytest.ini": "[pytest]\naddopts = -n 2 --dist loadfile\n",
        "test_z.py": "import mod\n\n\ndef test_use():\n    mod.use()\n",
        "test_a.py": "import mod\n\n\ndef test_clean():\n    assert mod.SEEN == []\n",
    })
    (worktree / "mod.py").write_text(
        "SEEN = []\n\n\ndef use():\n    SEEN.append(1)\n    if True:\n        SEEN.clear()\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(worktree), "add", "mod.py"], check=True)
    python = worktree / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    python.chmod(0o755)
    argv = [
        "foreman_land.py", "mutants", "--worktree", str(worktree), "--generate",
        "--tests", "test_z.py", "--tests", "test_a.py",
    ]
    reports = []
    for extra in ([], ["--serial"]):
        monkeypatch.setattr(sys, "argv", [*argv, *extra])
        foreman_land.main()
        reports.append(capsys.readouterr().out.splitlines())
    missed = "not caught:all-passed: mod.py:6: True -> False"
    assert missed in reports[0]
    assert reports[1] == [
        "not caught:all-passed: mod.py:5: 1 -> 0",
        "generated: 2 run, 1 caught, 0 skipped",
    ]


@pytest.mark.allow_real_subprocess  # git only, against a temp repo
def test_mutants_serial_refuses_bun(tmp_path: Path) -> None:
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(
            worktree=worktree, tests=["tests/a.test.ts"], mutants=[], runner="bun", serial=True
        )
    assert ctx.value.state == failure_contract.SharedState.USAGE


@pytest.mark.allow_real_subprocess
def test_mutants_bun_runner_unavailable(tmp_path: Path) -> None:
    worktree = _bun_repo(tmp_path, {"bun.lock": "", "tests/a.test.ts": "//\n"})
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(worktree=worktree, tests=["tests/a.test.ts"], mutants=[], runner="bun", bun=tmp_path / "missing-bun")
    assert ctx.value.state == foreman_land.MutantState.RUNNER_MISSING


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize("lockfile", ["bun.lock", "bun.lockb"])
def test_mutants_bun_autodetect(tmp_path: Path, lockfile: str) -> None:
    worktree = _bun_repo(tmp_path, {lockfile: "", "tests/a.test.ts": "//\n"})
    fake, log = _fake_bun(tmp_path / "fake", _bun_xml("tests/a.test.ts"))
    assert foreman_land.mutants(worktree=worktree, tests=["tests/a.test.ts"], mutants=[], bun=fake) == []
    command = log.read_text(encoding="utf-8")
    assert "--reporter=junit" in command and "./tests/a.test.ts" in command


@pytest.mark.allow_real_subprocess
def test_mutants_bun_requires_named_regular_file(tmp_path: Path) -> None:
    worktree = _bun_repo(tmp_path, {"bun.lock": "", "tests/a.test.ts": "//\n"})
    fake, _log = _fake_bun(tmp_path / "fake", _bun_xml("tests/missing.test.ts", "tests"))
    for tests in (["tests/missing.test.ts"], ["tests"]):
        with pytest.raises(failure_contract.FailureExit) as ctx:
            foreman_land.mutants(worktree=worktree, tests=tests, mutants=[], runner="bun", bun=fake)
        assert ctx.value.state == foreman_land.MutantState.BASELINE_FAILED


@pytest.mark.allow_real_subprocess
def test_mutants_bun_partial_report_not_caught(tmp_path: Path) -> None:
    worktree = _bun_repo(tmp_path, {
        "bun.lock": "",
        "mod.ts": "export const value = 1;\n",
        "tests/a.test.ts": "//\n",
        "tests/load.test.ts": "//\n",
    })
    both = ["tests/a.test.ts", "tests/load.test.ts"]
    fake, _log = _fake_bun(tmp_path / "fake", _bun_xml(*both), _bun_xml("tests/a.test.ts", failing="tests/a.test.ts"))
    results = foreman_land.mutants(worktree=worktree, tests=both, mutants=[("mod.ts", "1", "2")], runner="bun", bun=fake)
    assert results == [("mod.ts", False, "test-error")]


@pytest.mark.skipif(_BUN is None, reason="bun not installed")
@pytest.mark.allow_real_subprocess
def test_mutants_bun_real_caught_survives_and_node_modules(tmp_path: Path) -> None:
    worktree = _bun_repo(tmp_path, {
        ".gitignore": "node_modules/\n",
        "bun.lock": "",
        "mod.ts": 'export const VERSION = "1.0";\nexport function value(): number { return 1; }\n',
        "tests/value.test.ts": (
            'import { expect, test } from "bun:test"; import { dep } from "fakepkg"; '
            'import { value } from "../mod"; test("value", () => { expect(value()).toBe(1); '
            "expect(dep).toBe(42); });\n"
        ),
    })
    package = worktree / "node_modules" / "fakepkg"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{"name":"fakepkg","main":"index.js"}')
    (package / "index.js").write_text("export const dep = 42;\n")
    before = (worktree / "mod.ts").read_text()
    kwargs = {"worktree": worktree, "tests": ["tests/value.test.ts"], "runner": "bun", "bun": Path(_BUN)}
    caught = foreman_land.mutants(**kwargs, mutants=[("mod.ts", "return 1", "return 2")])
    survived = foreman_land.mutants(**kwargs, mutants=[("mod.ts", 'VERSION = "1.0"', 'VERSION = "2.0"')])
    assert caught == [("mod.ts", True, "caught")]
    assert survived == [("mod.ts", False, "all-passed")]
    assert (worktree / "mod.ts").read_text() == before
    assert (package / "index.js").read_text() == "export const dep = 42;\n"


@pytest.mark.skipif(_BUN is None, reason="bun not installed")
@pytest.mark.allow_real_subprocess
def test_mutants_bun_real_partial_load_error_not_caught(tmp_path: Path) -> None:
    worktree = _bun_repo(tmp_path, {
        "bun.lock": "",
        "mod.ts": "export const foo = 1;\nexport function value(): number { return foo; }\n",
        "tests/load.test.ts": (
            'import { expect, test } from "bun:test"; import { foo } from "../mod"; '
            'test("foo", () => { expect(foo).toBe(1); });\n'
        ),
        "tests/value.test.ts": (
            'import { expect, test } from "bun:test"; import { value } from "../mod"; '
            'test("value", () => { expect(value()).toBe(1); });\n'
        ),
    })
    results = foreman_land.mutants(
        worktree=worktree,
        tests=["tests/load.test.ts", "tests/value.test.ts"],
        mutants=[(
            "mod.ts",
            "export const foo = 1;\nexport function value(): number { return foo; }",
            "export function value(): number { return 2; }",
        )],
        runner="bun", bun=Path(_BUN),
    )
    assert results == [("mod.ts", False, "test-error")]


@pytest.mark.allow_real_subprocess
def test_mutants_pytest_links_nested_node_modules(tmp_path: Path) -> None:
    """Guard: nested node_modules for pi and opencode are linked into the copy
    for the pytest runner so the test reaches its assertions, and teardown
    leaves the worktree's node_modules intact."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, _sha = _add_worktree(repo, "atk-x")
    _commit_files(worktree, {
        ".gitignore": "node_modules/\n",
        "mod.py": "def value():\n    return 1\n",
        "opencode/keep.txt": "x\n",
        "pi/keep.txt": "x\n",
        "pi/test_dep.py": (
            "from pathlib import Path\nfrom mod import value\n"
            "DATA = [Path(p + '/node_modules/dep/marker.txt').read_text()"
            " for p in ('pi', 'opencode')]\n"
            "def test_dep_value():\n    assert DATA == ['ok', 'ok']\n"
            "    assert value() == 1\n"
        ),
    })
    markers = []
    for package in ("pi", "opencode"):
        marker = worktree / package / "node_modules" / "dep" / "marker.txt"
        marker.parent.mkdir(parents=True)
        marker.write_text("ok", encoding="utf-8")
        markers.append(marker)
    results = foreman_land.mutants(
        worktree=worktree,
        tests=["pi/test_dep.py"],
        mutants=[("mod.py", "return 1", "return 2")],
        python=Path(sys.executable),
    )
    assert results == [("mod.py", True, "caught")]
    assert all(m.read_text(encoding="utf-8") == "ok" for m in markers)


@pytest.mark.allow_real_subprocess
def test_mutants_bun_links_nested_node_modules_every_trial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: the bun runner also gets the nested link, on the baseline and
    on the mutant trial."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, _sha = _add_worktree(repo, "atk-x")
    _commit_files(worktree, {
        ".gitignore": "node_modules/\n",
        "mod.py": "def value():\n    return 1\n",
        "pi/test_dep.py": "//\n",
    })
    marker = worktree / "pi" / "node_modules" / "dep" / "marker.txt"
    marker.parent.mkdir(parents=True)
    marker.write_text("ok", encoding="utf-8")
    seen: list[bool] = []

    def fake_run(
        executable: Path, copy: Path, tests: list[str], junit: Path, timeout: float
    ) -> tuple[int, ET.Element | None]:
        seen.append((copy / "pi" / "node_modules" / "dep" / "marker.txt").is_file())
        mutated = "return 2" in (copy / "mod.py").read_text(encoding="utf-8")
        xml = _bun_xml(
            "pi/test_dep.py", failing="pi/test_dep.py" if mutated else None
        )
        return (1 if mutated else 0), ET.fromstring(xml)

    bun = tmp_path / "fake-bun"
    bun.write_text("#!/bin/sh\n", encoding="utf-8")
    bun.chmod(0o755)
    monkeypatch.setattr(foreman_land, "_run_bun", fake_run)
    results = foreman_land.mutants(
        worktree=worktree,
        tests=["pi/test_dep.py"],
        mutants=[("mod.py", "return 1", "return 2")],
        runner="bun",
        bun=bun,
    )
    assert results == [("mod.py", True, "caught")]
    assert seen == [True, True]
    assert marker.read_text(encoding="utf-8") == "ok"


@pytest.mark.allow_real_subprocess
def test_mutants_nested_link_failure_snapshot_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: a nested link that cannot be made fails SNAPSHOT_FAILED, even
    after a successful baseline."""
    _repo, worktree, _sha = _mutants_repo(tmp_path)
    _commit_files(worktree, {".gitignore": "node_modules/\n", "pi/keep.txt": "x\n"})
    (worktree / "pi" / "node_modules").mkdir(parents=True)
    calls = {"n": 0}
    real_symlink_to = Path.symlink_to

    def failing_symlink_to(
        self: Path, target: Path, target_is_directory: bool = False
    ) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("link refused")
        real_symlink_to(self, target, target_is_directory=target_is_directory)

    monkeypatch.setattr(Path, "symlink_to", failing_symlink_to)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(
            worktree=worktree,
            tests=["test_sample.py"],
            mutants=[("mod.py", "return 1", "return 2")],
            python=Path(sys.executable),
        )
    assert ctx.value.state == foreman_land.MutantState.SNAPSHOT_FAILED
    assert calls["n"] == 2


# ── staged-index mutants (worker pre-commit) ────────────────────────────────
def _staged_only_repo(tmp_path: Path) -> tuple[Path, Path]:
    """HEAD says 1, the index says 2, and the working file says 3."""
    _repo, wt, _ = _mutants_repo(tmp_path)
    (wt / "mod.py").write_text('VERSION = "1.0"\n\ndef value():\n    return 2\n', encoding="utf-8")
    (wt / "test_sample.py").write_text("from mod import value\ndef test_value(): assert value() == 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt), "add", "mod.py", "test_sample.py"], check=True)
    (wt / "mod.py").write_text('VERSION = "1.0"\n\ndef value():\n    return 3\n', encoding="utf-8")
    return _repo, wt


def _mutants_kwargs(wt: Path) -> dict:
    return dict(worktree=wt, tests=["test_sample.py"],
                mutants=[("mod.py", "return 2", "return 9")],
                python=Path(sys.executable), staged=True)


@pytest.mark.allow_real_subprocess
def test_mutants_staged_sees_index_not_head(tmp_path: Path) -> None:
    _repo, wt = _staged_only_repo(tmp_path)
    gitdir = subprocess.run(["git", "-C", str(wt), "rev-parse", "--absolute-git-dir"], check=True, capture_output=True, text=True).stdout.strip()
    state = lambda: (Path(gitdir, "index").read_bytes(), subprocess.run(["git", "-C", str(wt), "for-each-ref"], check=True, capture_output=True, text=True).stdout, (wt / "mod.py").read_text())
    before = state()
    assert foreman_land.mutants(**_mutants_kwargs(wt)) == [("mod.py", True, "caught")]
    assert state() == before


@pytest.mark.allow_real_subprocess
def test_mutants_staged_head_snapshot_misses_staged_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, wt = _staged_only_repo(tmp_path)
    head = _rev(wt, "HEAD")
    monkeypatch.setattr(foreman_land, "_staged_snapshot", lambda wt: head)
    assert foreman_land.mutants(**_mutants_kwargs(wt)) == [("mod.py", False, "missing-target")]


@pytest.mark.parametrize("fail", ["rev-parse", "write-tree", "commit-tree", "copy"])
@pytest.mark.allow_real_subprocess
def test_mutants_staged_snapshot_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail: str
) -> None:
    _repo, wt = _staged_only_repo(tmp_path)
    real_git = foreman_land._git
    def fake_git(argv, cwd, *, env=None):
        if fail in ("rev-parse", "write-tree", "commit-tree") and argv[:1] == [fail]:
            return subprocess.CompletedProcess(argv, 1, "", "bad")
        return real_git(argv, cwd, env=env)
    monkeypatch.setattr(foreman_land, "_git", fake_git)
    if fail == "copy":
        monkeypatch.setattr(foreman_land.shutil, "copyfile", lambda *a, **k: (_ for _ in ()).throw(OSError("no index")))
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.mutants(**_mutants_kwargs(wt))
    assert ctx.value.state == foreman_land.MutantState.SNAPSHOT_FAILED


@pytest.mark.allow_real_subprocess
def test_mutants_staged_survivor_exits_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo, wt = _staged_only_repo(tmp_path)
    py = wt / ".venv/bin/python"
    py.parent.mkdir(parents=True)
    py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    py.chmod(0o755)
    monkeypatch.setattr(sys, "argv", ["foreman_land.py", "mutants", "--worktree", str(wt), "--tests", "test_sample.py", "--mutant", "mod.py", 'VERSION = "1.0"', 'VERSION = "2.0"', "--staged"])
    with pytest.raises(SystemExit) as exc:
        foreman_land.main()
    assert exc.value.code == 1


@pytest.mark.allow_real_subprocess
def test_mutants_staged_includes_new_index_file(tmp_path: Path) -> None:
    _repo, wt = _staged_only_repo(tmp_path)
    (wt / "added.py").write_text("ANSWER = 9\n")
    (wt / "test_added.py").write_text("from added import ANSWER\ndef test_a(): assert ANSWER == 9\n")
    subprocess.run(["git", "-C", str(wt), "add", "added.py", "test_added.py"], check=True)
    kw = _mutants_kwargs(wt)
    kw["tests"] = ["test_added.py"]
    kw["mutants"] = [("added.py", "ANSWER = 9", "ANSWER = 8")]
    assert foreman_land.mutants(**kw) == [("added.py", True, "caught")]


def _checks_worktree(tmp_path: Path, marker: object) -> tuple[Path, Path]:
    """A repo whose ``atk-x`` worktree commits ``marker`` as .guard-rails.json."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, _sha = _add_worktree(repo, "atk-x")
    _commit_files(worktree, {".guard-rails.json": json.dumps(marker)})
    return repo, worktree


def _check(name: str, command: str) -> dict[str, str]:
    return {"name": name, "command": command}


@pytest.mark.allow_real_subprocess  # git and bash in a temp repo only
def test_checks_command_runs_every_check_at_once(tmp_path: Path) -> None:
    # Each end of the fifo blocks until the other opens it, so running the
    # checks one after the other could not pass. The reader records the line
    # it got, so a runner that skips the commands fails too.
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    got = tmp_path / "got"
    _repo, worktree = _checks_worktree(
        tmp_path,
        {
            "landing_checks": [
                _check(
                    "read",
                    f"test -f work.py && read -r line < {fifo} && "
                    f"printf %s \"$line\" > {got}",
                ),
                _check("write", f"echo go > {fifo}"),
            ]
        },
    )
    foreman_land.cmd_checks(argparse.Namespace(worktree=str(worktree)))
    assert got.read_text() == "go"


@pytest.mark.allow_real_subprocess  # git and bash in a temp repo only
@pytest.mark.parametrize("marker", [{"frozen_files": ["docs/*"]}, {"landing_checks": []}])
def test_checks_command_passes_when_none_are_declared(
    tmp_path: Path, marker: object
) -> None:
    _repo, worktree = _checks_worktree(tmp_path, marker)
    (worktree / "work.py").write_text("unstaged = 1\n", encoding="utf-8")
    foreman_land.cmd_checks(argparse.Namespace(worktree=str(worktree)))


@pytest.mark.allow_real_subprocess  # git in a temp folder only
def test_checks_command_refuses_a_path_that_is_not_a_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)  # never fall back to this repo's own checks
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.cmd_checks(argparse.Namespace(worktree=str(tmp_path / "missing")))
    assert ctx.value.state == failure_contract.SharedState.USAGE


@pytest.mark.allow_real_subprocess  # git and bash in a temp repo only
def test_checks_command_refuses_an_empty_worktree_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = tmp_path / "ran"
    _repo, worktree = _checks_worktree(
        tmp_path, {"landing_checks": [_check("x", f"touch {ran}")]}
    )
    monkeypatch.chdir(worktree)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.cmd_checks(argparse.Namespace(worktree=""))
    assert ctx.value.state == failure_contract.SharedState.USAGE
    assert not ran.exists()


def test_load_landing_checks_refuses_an_unknown_marker_key(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / ".guard-rails.json").write_text('{"landing_checks": [], "typo": 1}')
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land._load_landing_checks(tmp_path)
    assert ctx.value.state == foreman_land.ChecksState.MALFORMED_DECLARATION
    assert "typo" in capsys.readouterr().err


@pytest.mark.allow_real_subprocess  # git and bash in a temp repo only
def test_land_refuses_a_malformed_guard_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, _sha = _add_worktree(repo, "atk-x")
    _commit_files(worktree, {".guard-rails.json": "{not json"})
    sha = _rev(worktree, "HEAD")
    monkeypatch.setenv("FAKE_WT_LOG", str(tmp_path / "wt.log"))
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == foreman_land.ChecksState.MALFORMED_DECLARATION
    assert _rev(repo, "main") != sha


@pytest.mark.allow_real_subprocess  # git and bash in a temp repo only
def test_land_with_passing_check_merges_and_keeps_worktree_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = tmp_path / "ran"
    repo, worktree = _checks_worktree(
        tmp_path, {"landing_checks": [_check("ok", f"touch {ran}")]}
    )
    sha = _rev(worktree, "HEAD")
    log = tmp_path / "wt.log"
    monkeypatch.setenv("FAKE_WT_LOG", str(log))
    foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ran.exists()
    assert _rev(repo, "main") == sha
    assert log.read_text().splitlines() == [
        "show",
        "run",
        "gate-pass",
        "review",
        "approve",
    ]


@pytest.mark.allow_real_subprocess  # git and bash in a temp repo only
@pytest.mark.parametrize(
    "declared",
    [
        "nope",
        [{"name": "a"}],
        [{"name": "a", "command": "true", "extra": "x"}],
        [{"name": "a", "command": " "}],
        [{"name": "a", "command": 3}],
    ],
)
def test_land_refuses_a_malformed_check_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, declared: object
) -> None:
    repo, worktree = _checks_worktree(tmp_path, {"landing_checks": declared})
    sha = _rev(worktree, "HEAD")
    monkeypatch.setenv("FAKE_WT_LOG", str(tmp_path / "wt.log"))
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == foreman_land.ChecksState.MALFORMED_DECLARATION
    assert _rev(repo, "main") != sha


@pytest.mark.allow_real_subprocess  # git and bash in a temp repo only
@pytest.mark.parametrize(
    ("command", "state"),
    [
        ("seq 1 60; exit 3", foreman_land.ChecksState.CHECK_FAILED),
        ("touch made.txt", foreman_land.LandState.WORKTREE_DIRTY),
    ],
)
def test_land_refuses_a_bad_check_before_recording_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    state: object,
) -> None:
    repo, worktree = _checks_worktree(
        tmp_path,
        {"landing_checks": [_check("boom", command)]},
    )
    sha = _rev(worktree, "HEAD")
    log = tmp_path / "wt.log"
    monkeypatch.setenv("FAKE_WT_LOG", str(log))
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == state
    assert log.read_text().splitlines() == ["show"]
    assert _rev(repo, "main") != sha
    if state == foreman_land.ChecksState.CHECK_FAILED:
        err = capsys.readouterr().err
        assert "boom" in err
        assert err.splitlines().count("21") == 1
        assert err.splitlines().count("20") == 0


@pytest.mark.allow_real_subprocess  # git and bash in a temp repo only
def test_land_resolves_a_worktree_subdirectory_for_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, worktree = _checks_worktree(
        tmp_path, {"landing_checks": [_check("boom", "exit 3")]}
    )
    subdir = worktree / "sub"
    subdir.mkdir()
    git_dir = subprocess.run(
        ["git", "-C", str(worktree), "rev-parse", "--absolute-git-dir"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (Path(git_dir) / "devstatus_item").write_text("atk-x")
    sha = _rev(worktree, "HEAD")
    monkeypatch.setenv("FAKE_WT_LOG", str(tmp_path / "wt.log"))
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(
            **_land_kwargs(repo, worktree, sha, tmp_path, worktree=subdir)
        )
    assert ctx.value.state == foreman_land.ChecksState.CHECK_FAILED
    assert _rev(repo, "main") != sha


@pytest.mark.allow_real_subprocess  # git and bash in a temp repo only
def test_a_check_that_outlasts_the_limit_is_stopped_and_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    _repo, worktree = _checks_worktree(
        tmp_path, {"landing_checks": [_check("stuck", f"read -r line < {fifo}")]}
    )
    killed: list[int] = []
    real_killpg = os.killpg

    def record_killpg(pid: int, sig: int) -> None:
        killed.append(pid)
        real_killpg(pid, sig)

    monkeypatch.setattr(foreman_land.os, "killpg", record_killpg)
    monkeypatch.setattr(foreman_land, "_CHECK_TIMEOUT", 0.0)
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.cmd_checks(argparse.Namespace(worktree=str(worktree)))
    assert ctx.value.state == foreman_land.ChecksState.CHECK_FAILED
    assert "timed out" in capsys.readouterr().err
    assert len(killed) == 1


@pytest.mark.allow_real_subprocess  # git and the CLI in a temp repo only
def test_a_check_cannot_start_the_checks_it_is_part_of(tmp_path: Path) -> None:
    script = REPO_ROOT / "agent-scripts" / "foreman_land.py"
    rounds = tmp_path / "rounds"
    nested_log = tmp_path / "nested.err"
    # The count stops the loop by itself on code without the refusal.
    nested = (
        f"echo x >> {rounds}; test $(wc -l < {rounds}) -lt 4 && "
        f"{sys.executable} {script} checks --worktree . > {nested_log} 2>&1"
    )
    _repo, worktree = _checks_worktree(
        tmp_path, {"landing_checks": [_check("nested", nested)]}
    )
    with pytest.raises(failure_contract.FailureExit):
        foreman_land.cmd_checks(argparse.Namespace(worktree=str(worktree)))
    assert rounds.read_text().split() == ["x"]
    assert "reason=check-failed" in nested_log.read_text()


def test_this_repo_declares_its_landing_checks_and_route() -> None:
    commands = dict(foreman_land._load_landing_checks(REPO_ROOT))
    assert set(commands) == {"pytest-3.12", "pytest-3.14"}
    for version in ("3.12", "3.14"):
        assert f"--python {version} " in commands[f"pytest-{version}"]
    assert foreman_land._landing_route(REPO_ROOT) == "bundle"


def _route_worktree(tmp_path: Path, marker_text: str | None) -> Path:
    """A worktree whose committed .guard-rails.json holds ``marker_text``."""
    repo, _bare = _init_repo(tmp_path / "repo")
    worktree, _sha = _add_worktree(repo, "atk-x")
    if marker_text is not None:
        _commit_files(worktree, {".guard-rails.json": marker_text})
    return worktree


def _run_foreman_land(monkeypatch: pytest.MonkeyPatch, *argv: str) -> None:
    monkeypatch.setattr(sys, "argv", ["foreman_land.py", *argv])
    foreman_land._run_main()


@pytest.mark.allow_real_subprocess  # git in a temp repo only
@pytest.mark.parametrize(
    ("marker_text", "expected", "warns"),
    [
        (json.dumps({"landing_route": "bundle"}), "bundle", False),
        (json.dumps({"landing_route": "separate"}), "separate", False),
        (json.dumps({"landing_route": "pull-request"}), "pull-request", False),
        (json.dumps({"landing_route": "pull-request", "typo\n[foreman_land] reason=usage": 1}), "pull-request", True),
        (None, "separate", False),
        (json.dumps({"frozen_files": ["docs/*"]}), "separate", False),
        ("{not json", "separate", True),
        (json.dumps({"landing_route": "squash"}), "separate", True),
        (json.dumps({"landing_route": None}), "separate", True),
        (json.dumps({"landing_route": 3}), "separate", True),
    ],
)
def test_landing_route_command_reads_the_declared_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    marker_text: str | None,
    expected: str,
    warns: bool,
) -> None:
    worktree = _route_worktree(tmp_path, marker_text)
    _run_foreman_land(monkeypatch, "landing-route", "--worktree", str(worktree))
    captured = capsys.readouterr()
    assert captured.out.strip() == expected
    assert ("landing_route" in captured.err) == warns
    assert ("typo" in captured.err) == ("typo" in (marker_text or "")) and "[foreman_land] reason=usage" not in captured.err


@pytest.mark.allow_real_subprocess  # git in a temp repo only
@pytest.mark.parametrize(
    ("worktree_marker", "main_marker", "expected", "warns"),
    [
        (None, '{"landing_route": "bundle"}', "bundle", False),
        ('{"frozen_files": []}', '{"landing_route": "bundle"}', "bundle", False),
        (
            '{"landing_route": "separate"}',
            '{"landing_route": "bundle"}',
            "separate",
            False,
        ),
        ("{not json", '{"landing_route": "bundle"}', "separate", True),
        (
            '{"landing_route": "squash"}',
            '{"landing_route": "bundle"}',
            "separate",
            True,
        ),
        (None, "{not json", "separate", True),
        (None, '{"landing_route": "squash"}', "separate", True),
        ('{"typo": 1}', '{"landing_route": "pull-request"}', "pull-request", True),
    ],
)
def test_landing_route_falls_back_to_an_ignored_main_checkout_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    worktree_marker: str | None,
    main_marker: str,
    expected: str,
    warns: bool,
) -> None:
    worktree = _route_worktree(tmp_path, worktree_marker)
    repo = tmp_path / "repo"
    (repo / ".git" / "info" / "exclude").write_text(".guard-rails.json\n")
    (repo / ".guard-rails.json").write_text(main_marker, encoding="utf-8")
    _run_foreman_land(monkeypatch, "landing-route", "--worktree", str(worktree))
    captured = capsys.readouterr()
    assert captured.out.strip() == expected
    assert ("landing_route" in captured.err) == warns
    assert ("typo" in captured.err) == ("typo" in ((worktree_marker or "") + main_marker))


@pytest.mark.allow_real_subprocess  # git in a temp repo only
def test_landing_route_is_the_same_from_the_main_checkout_and_its_worktree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worktree = _route_worktree(tmp_path, None)
    repo = tmp_path / "repo"
    (repo / ".guard-rails.json").write_text('{"landing_route": "bundle"}')
    for checkout in (repo, worktree):
        _run_foreman_land(monkeypatch, "landing-route", "--worktree", str(checkout))
    assert capsys.readouterr().out.splitlines() == ["bundle", "bundle"]
    (repo / ".guard-rails.json").write_text('{"typo": 1}')
    _run_foreman_land(monkeypatch, "landing-route", "--worktree", str(repo))
    captured = capsys.readouterr()
    assert captured.out.strip() == "separate" and captured.err.count("typo") == 1


@pytest.mark.allow_real_subprocess  # git in a temp repo only
def test_landing_route_refuses_when_the_main_checkout_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _route_worktree(tmp_path, None)
    monkeypatch.setattr(
        foreman_land.worktree_provenance,
        "_worktree_records",
        lambda _anchor: ([], "malformed git worktree list output"),
    )
    with pytest.raises(failure_contract.FailureExit) as ctx:
        _run_foreman_land(monkeypatch, "landing-route", "--worktree", str(worktree))
    assert ctx.value.state == foreman_land.LandState.WRONG_CHECKOUT


@pytest.mark.allow_real_subprocess  # git and fake tools in temp repos only
@pytest.mark.parametrize(
    ("worktree_marker", "main_marker"),
    [
        (None, '{"landing_route": "pull-request"}'),
        (None, '{"landing_route": "pull-request", "typo": 1}'),
        ('{"landing_route": "pull-request", "typo": 1}', None),
    ],
)
def test_land_refuses_a_pull_request_route_beside_an_unknown_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    worktree_marker: str | None,
    main_marker: str | None,
) -> None:
    worktree = _route_worktree(tmp_path, worktree_marker)
    repo = tmp_path / "repo"
    if main_marker is not None:
        (repo / ".git" / "info" / "exclude").write_text(".guard-rails.json\n")
        (repo / ".guard-rails.json").write_text(main_marker)
    sha = _rev(worktree, "HEAD")
    main_before = _rev(repo, "main")
    monkeypatch.setenv("FAKE_WT_LOG", str(tmp_path / "wt.log"))
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    assert ctx.value.state == foreman_land.LandState.PULL_REQUEST_ROUTE
    assert _rev(repo, "main") == main_before != sha
    assert ("typo" in capsys.readouterr().err) == ("typo" in ((worktree_marker or "") + (main_marker or "")))


@pytest.mark.allow_real_subprocess  # git in a temp folder only
def test_landing_route_command_resolves_subdir_and_refuses_bad_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worktree = _route_worktree(tmp_path, json.dumps({"landing_route": "bundle"}))
    subdir = worktree / "sub"
    subdir.mkdir()
    _run_foreman_land(monkeypatch, "landing-route", "--worktree", str(subdir))
    assert capsys.readouterr().out.strip() == "bundle"
    monkeypatch.chdir(tmp_path)  # never fall back to this repo's own marker
    for path in ("", str(tmp_path / "missing")):
        with pytest.raises(failure_contract.FailureExit) as ctx:
            _run_foreman_land(monkeypatch, "landing-route", "--worktree", path)
        assert ctx.value.state == failure_contract.SharedState.USAGE


@pytest.mark.allow_real_subprocess  # git and fake tools in temp repos only
@pytest.mark.parametrize("path_mode", ["root", "subdir", "omitted"])
def test_land_refuses_pull_request_route_after_bundle_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path_mode: str
) -> None:
    (tmp_path / "bundle").mkdir()
    b_repo, b_wt = _checks_worktree(tmp_path / "bundle", {"landing_route": "bundle"})
    b_sha = _rev(b_wt, "HEAD")
    monkeypatch.setenv("FAKE_WT_LOG", str(tmp_path / "bundle.log"))
    foreman_land.land(**_land_kwargs(b_repo, b_wt, b_sha, tmp_path))
    assert _rev(b_repo, "main") == b_sha

    (tmp_path / "pr").mkdir()
    pr_repo, pr_wt = _checks_worktree(
        tmp_path / "pr",
        {
            "landing_route": "pull-request",
            "landing_checks": [_check("boom", "exit 3")],
        },
    )
    pr_sha = _rev(pr_wt, "HEAD")
    target = pr_wt
    if path_mode == "subdir":
        target = pr_wt / "sub"
        target.mkdir()
        gitdir = subprocess.check_output(
            ["git", "-C", str(pr_wt), "rev-parse", "--absolute-git-dir"],
            text=True,
        ).strip()
        (Path(gitdir) / "devstatus_item").write_text("atk-x", encoding="utf-8")
    kwargs = _land_kwargs(pr_repo, target, pr_sha, tmp_path)
    if path_mode == "omitted":
        kwargs["worktree"] = None
    log = tmp_path / "pr.log"
    monkeypatch.setenv("FAKE_WT_LOG", str(log))
    with pytest.raises(failure_contract.FailureExit) as ctx:
        foreman_land.land(**kwargs)
    assert ctx.value.state == foreman_land.LandState.PULL_REQUEST_ROUTE
    assert _rev(pr_repo, "main") != pr_sha
    assert set(log.read_text().splitlines()) <= {"show"}
    monkeypatch.setattr(foreman_land, "_worktree_root", lambda _path: None)
    with pytest.raises(failure_contract.FailureExit) as missing:
        foreman_land.land(**kwargs)
    assert missing.value.state == foreman_land.LandState.WRONG_CHECKOUT
