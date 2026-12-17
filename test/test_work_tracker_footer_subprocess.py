"""Subprocess-level tests for the damaged-store and run-append failure paths.

These drive the real scripts against a sandboxed ``AGENT_TOOLKIT_HOME`` so a
damaged store reaches the exact ``main`` entrypoint a user hits, and pin that
the store-reading CLIs fail with one clear line (no traceback) and leave the
store untouched.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "agent-scripts"
sys.path.insert(0, str(SCRIPTS))

import agent_toolkit_paths  # noqa: E402
import failure_contract  # noqa: E402
import migration_lock  # noqa: E402
import work_tracker_storage  # noqa: E402
import worktree_provenance  # noqa: E402


def _env(home: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["AGENT_TOOLKIT_HOME"] = str(home)
    env["AGENT_TOOLKIT_TIMING"] = "0"
    return env


def _damage_store(home: Path) -> Path:
    items = home / "data" / "backlog" / "items.json"
    items.parent.mkdir(parents=True)
    items.write_text("{bad")
    return items


@pytest.mark.allow_real_subprocess
def test_damaged_store_exits_cleanly_without_traceback(tmp_path):
    home = tmp_path / "atk"
    items = _damage_store(home)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    batch = tmp_path / "batch.json"
    batch.write_text(json.dumps([{"id": "x-one", "summary": "do x"}]))
    cases = [
        ("worktree", [sys.executable, str(SCRIPTS / "worktree.py"), "some-slug"]),
        (
            "herdr",
            [
                sys.executable,
                str(SCRIPTS / "herdr_queue_runner.py"),
                "next",
                "--run",
                "r",
                "--repo",
                str(repo),
            ],
        ),
        (
            "to-tickets",
            [sys.executable, str(SCRIPTS / "to_tickets_runner.py"), "run", str(batch)],
        ),
    ]
    for label, argv in cases:
        r = subprocess.run(
            argv, capture_output=True, text=True, env=_env(home), cwd=str(tmp_path)
        )
        assert r.returncode == 1, (label, r.returncode, r.stderr)
        assert "Traceback" not in r.stderr, (label, r.stderr)
        assert "items.json" in r.stderr, (label, r.stderr)
        assert items.read_text() == "{bad"


@pytest.mark.allow_real_subprocess
def test_run_append_refused_after_command_ran(tmp_path, monkeypatch, capsys):
    data_dir = agent_toolkit_paths.path_for("work-items")
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "items.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "items": [
                    {
                        "id": "a",
                        "created": "2026-01-01",
                        "updated": "2026-01-01",
                        "status": "open",
                        "summary": "s",
                        "category": "feature",
                        "blocked_by": [],
                        "context": "",
                        "next_steps": "",
                        "related_files": [],
                    }
                ],
            }
        )
    )
    (data_dir / "pending_items.json").write_text(
        json.dumps({"schema_version": 1, "items": []})
    )
    (data_dir / "_machine_id").write_text("0ee2ec8d")
    marker = tmp_path / "ran.txt"
    state = "run-append-refused"

    calls = [0]

    @contextmanager
    def fake_lock(*args, **kwargs):
        calls[0] += 1
        if calls[0] == 2:
            raise migration_lock.MigrationLockBusy(
                "run: the migration lock /lock is held exclusively "
                "(a migration is running); rerun once the migration ends",
                state=failure_contract.SharedState.MIGRATION_LOCK,
            )
        yield

    class _Checkout:
        problem = None
        path = Path.cwd()

    monkeypatch.setattr(work_tracker_storage, "backlog_lock", fake_lock)
    monkeypatch.setattr(worktree_provenance, "resolve_run_checkout", lambda **k: _Checkout())
    monkeypatch.setattr(worktree_provenance, "read_head", lambda cwd: ("deadbeef", None))

    import work_tracker_impl

    monkeypatch.setattr(
        sys,
        "argv",
        ["work_tracker.py", "run", "a", "--", "sh", "-c", f"echo ran >> {marker}"],
    )
    with pytest.raises(SystemExit) as exc:
        work_tracker_impl.main()

    assert exc.value.code == 75
    assert exc.value.state == state
    err = capsys.readouterr().err
    assert err.rstrip("\n").endswith(f"[work_tracker] reason={state}")
    assert err.count("reason=") == 1
    # The command ran exactly once.
    assert marker.read_text().strip().splitlines() == ["ran"]
