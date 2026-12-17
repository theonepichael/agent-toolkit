#!/usr/bin/env python3
"""Tests for agent-scripts/foreman_land.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "agent-scripts"))  # noqa: E402 — must follow insert

import failure_contract  # noqa: E402
import foreman_land  # noqa: E402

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
if cmd == "show":
    slug = sys.argv[2]
    item = control().get("item") or {
        "id": slug, "status": "in-progress", "integration_branch": None,
        "gate": {"required": True, "criteria": ["criterion one", "criterion two"]},
    }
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
    proc = subprocess.run(rest, cwd=cwd)
    if not c.get("no_result_file"):
        result = {
            "run_id": c.get("run_id", "run-1234"),
            "item": slug,
            "command": " ".join(rest),
            "exit_code": proc.returncode,
            "timed_out": False,
            "started_at": "2026-01-01T00:00:00+00:00",
            "duration_s": 0.1,
            "cwd": cwd,
            "appended": c.get("appended", True),
            "head": c.get("head"),
        }
        if result_file:
            with open(result_file, "w") as fh:
                fh.write(json.dumps(result))
    sys.exit(0)
elif cmd in ("gate-pass", "review", "approve"):
    sys.exit(control().get(cmd.replace("-", "_") + "_exit", 0))
elif cmd == "cited-by":
    sys.exit(control().get("cited_by_exit", 0))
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


def _land_kwargs(repo: Path, worktree: Path, sha: str, tmp_path: Path, **overrides):
    kwargs = dict(
        slug="atk-x",
        sha=sha,
        agent="atk-x",
        pane="pane-1",
        coverage_path=_coverage(tmp_path),
        verifier_token_file=str(tmp_path / "token"),
        evidence=["true"],
        worktree=worktree,
        tool_paths=_tool_paths(tmp_path),
        cwd=repo,
    )
    kwargs.update(overrides)
    return kwargs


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
    foreman_land.land(**_land_kwargs(repo, worktree, sha, tmp_path))
    out = capsys.readouterr().out
    assert "backlog" in out
    assert not digest.exists()  # deleted at cleanup, but only after being printed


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
