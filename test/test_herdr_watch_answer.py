#!/usr/bin/env python3
"""Tests for herdr_queue_runner.py's foreman `watch` and `answer` subcommands and
the `launch --handoff` flag.

Everything runs in process: herdr is faked at the module's herdr() boundary and
`time.sleep` is patched out, so nothing reaches a real herdr socket or mutates
a real worktree. The watch/answer paths exercise scripted herdr replies and
session logs, never a live worker.
"""

import errno
import inspect
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import tempfile
import unittest
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
from uuid import UUID, uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402
import herdr_queue_runner  # noqa: E402
import worker_policy  # noqa: E402
from pytest_shim import pytest  # noqa: E402


COPILOT_EVENTS_DIR = Path(__file__).resolve().parent / "fixtures" / "copilot-events"


class WatchFakeHerdr:
    """Fake herdr for `watch`: scripted `agent list` responses, last one repeats.

    ``on_poll`` runs before each ``agent list`` is answered, so a test can
    change the state a poll observes (a database settling, say) and read
    :attr:`polls` to prove the watcher kept polling.
    """

    def __init__(
        self,
        list_script: list[list[dict[str, object]]],
        *,
        on_poll: Callable[[int], None] | None = None,
    ) -> None:
        self.list_script = list(list_script)
        self.on_poll = on_poll
        self.last: list[dict[str, object]] = []
        self.calls: list[list[str]] = []

    @property
    def polls(self) -> int:
        return len([c for c in self.calls if c[:2] == ["agent", "list"]])

    def __call__(self, argv: list[str]) -> dict[str, object]:
        self.calls.append(list(argv))
        if argv[0] == "agent" and argv[1] == "list":
            if self.on_poll is not None:
                self.on_poll(self.polls)
            if self.list_script:
                self.last = self.list_script.pop(0)
            return {"result": {"agents": list(self.last)}}
        return {"result": {}}


def _agent(name: str, status: str, seq: int) -> dict[str, object]:
    return {"name": name, "agent_status": status, "state_change_seq": seq}


class WatchTests(unittest.TestCase):
    def run_watch(self, argv: list[str], fake: Callable) -> tuple[int, str, str]:
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            sys.argv = ["herdr_queue_runner.py", *argv]
            out, err = io.StringIO(), io.StringIO()
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    herdr_queue_runner.main()
            except SystemExit as e:
                return int(e.code or 0), out.getvalue(), err.getvalue()
            return 0, out.getvalue(), err.getvalue()

    def test_reports_an_already_blocked_worker_and_reruns_until_acked(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"
        blocked = [_agent("atk-w1", "blocked", 5)]
        code, out, _ = self.run_watch(
            ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1"], WatchFakeHerdr([blocked])
        )
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["attention"]["atk-w1"], {"status": "blocked", "seq": 5})

        # Rerun without acking: reports again.
        code, out, _ = self.run_watch(
            ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1"], WatchFakeHerdr([blocked])
        )
        self.assertEqual(code, 0)
        self.assertIn("atk-w1", json.loads(out)["attention"])

    def test_watch_run_uses_fixed_state_file_and_rejects_state(self) -> None:
        foreman = Path(tempfile.mkdtemp()) / "foreman"
        with mock.patch.object(
            herdr_queue_runner.foreman_authority, "foreman_dir", lambda: foreman
        ):
            state = herdr_queue_runner.run_watch_state_path("atk-run")
            self.assertEqual(state, foreman / "atk-run-watch-state.json")
            code, out, _ = self.run_watch(
                ["watch", "atk-w1", "--run", "atk-run", "--timeout-s", "1"],
                WatchFakeHerdr([[_agent("atk-w1", "blocked", 5)]]),
            )
            self.assertEqual(code, 0)
            self.assertIn("atk-w1", json.loads(out)["attention"])
            self.assertTrue(state.exists())
            code, _, _ = self.run_watch(
                [
                    "watch", "atk-w1", "--run", "atk-run", "--state", str(state),
                    "--timeout-s", "1",
                ],
                WatchFakeHerdr([[_agent("atk-w1", "blocked", 5)]]),
            )
            self.assertEqual(code, 2)

    def test_watch_run_corrupt_stored_cap_is_a_refusal(self) -> None:
        foreman = Path(tempfile.mkdtemp()) / "foreman"
        with mock.patch.object(
            herdr_queue_runner.foreman_authority, "foreman_dir", lambda: foreman
        ):
            state = herdr_queue_runner.run_watch_state_path("atk-run")
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text(
                json.dumps(
                    {
                        "agents": {},
                        "membership": [],
                        "pending_gone": [],
                        "caps": {"cost_cap_agent": -1.0},
                    }
                )
            )
            code, _out, _err = self.run_watch(
                ["watch", "atk-w1", "--run", "atk-run", "--timeout-s", "0"],
                WatchFakeHerdr([[_agent("atk-w1", "working", 1)]]),
            )
            self.assertEqual(code, 2)

    def test_watch_run_refuses_a_wrong_typed_stored_cap(self) -> None:
        foreman = Path(tempfile.mkdtemp()) / "foreman"
        with mock.patch.object(
            herdr_queue_runner.foreman_authority, "foreman_dir", lambda: foreman
        ):
            state = herdr_queue_runner.run_watch_state_path("atk-run")
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text(
                json.dumps(
                    {
                        "agents": {},
                        "membership": [],
                        "pending_gone": [],
                        "caps": {"cost_cap_agent": 4},
                    }
                )
            )
            code, _out, _err = self.run_watch(
                ["watch", "atk-w1", "--run", "atk-run", "--timeout-s", "0"],
                WatchFakeHerdr([[_agent("atk-w1", "working", 1)]]),
            )
            self.assertEqual(code, 2)

    def test_watch_run_stores_caps_before_the_first_poll(self) -> None:
        foreman = Path(tempfile.mkdtemp()) / "foreman"

        def dying(_argv: list[str]) -> dict[str, object]:
            raise herdr_queue_runner.RefusedError("watcher killed at first poll")

        with mock.patch.object(
            herdr_queue_runner.foreman_authority, "foreman_dir", lambda: foreman
        ):
            state = herdr_queue_runner.run_watch_state_path("atk-run")
            code, _out, _err = self.run_watch(
                [
                    "watch", "atk-w1", "--run", "atk-run",
                    "--call-cap-agent", "4", "--timeout-s", "0",
                ],
                dying,
            )
            self.assertEqual(code, 2)
            self.assertEqual(
                json.loads(state.read_text())["caps"], {"call_cap_agent": 4}
            )

    def test_acked_agent_is_not_rereported(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"
        code, out, _ = self.run_watch(
            ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1",
             "--ack", "atk-w1=5"],
            WatchFakeHerdr([[_agent("atk-w1", "blocked", 5)]]),
        )
        self.assertEqual(code, 124)  # acked, nothing to report -> timeout
        self.assertEqual(json.loads(out)["attention"], {})

    def test_left_out_worker_report_and_ack_survive_narrow_watch_run(self) -> None:
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        state = Path(tmp) / "watch.json"
        agents = [
            _agent("atk-a", "blocked", 5),
            _agent("atk-b", "working", 3),
            _agent("atk-c", "blocked", 6),
        ]
        all_agents = {
            "atk-a": {"status": "blocked", "seq": 5},
            "atk-b": {"status": "working", "seq": 3},
            "atk-c": {"status": "blocked", "seq": 6},
        }

        code, out, _ = self.run_watch(
            ["watch", "atk-a", "atk-b", "atk-c",
             "--state", str(state), "--timeout-s", "0"],
            WatchFakeHerdr([agents]),
        )
        payload = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(
            payload["attention"],
            {
                "atk-a": {"status": "blocked", "seq": 5},
                "atk-c": {"status": "blocked", "seq": 6},
            },
        )
        self.assertEqual(payload["gone"], [])
        self.assertEqual(payload["all"], all_agents)

        code, out, _ = self.run_watch(
            ["watch", "atk-a", "atk-b", "atk-c",
             "--state", str(state), "--timeout-s", "0",
             "--ack", "atk-c=6"],
            WatchFakeHerdr([agents]),
        )
        payload = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(
            payload["attention"],
            {"atk-a": {"status": "blocked", "seq": 5}},
        )
        self.assertEqual(payload["gone"], [])
        self.assertEqual(payload["all"], all_agents)

        narrow = WatchFakeHerdr([agents])
        code, out, _ = self.run_watch(
            ["watch", "atk-b",
             "--state", str(state), "--timeout-s", "0"],
            narrow,
        )
        payload = json.loads(out)
        self.assertEqual(code, 124)
        self.assertEqual(payload["attention"], {})
        self.assertEqual(payload["gone"], [])
        self.assertEqual(
            payload["all"],
            {"atk-b": {"status": "working", "seq": 3}},
        )
        self.assertEqual(
            {agent["name"] for agent in narrow.last},
            {"atk-a", "atk-b", "atk-c"},
        )

        code, out, _ = self.run_watch(
            ["watch", "atk-a", "atk-b", "atk-c",
             "--state", str(state), "--timeout-s", "0"],
            WatchFakeHerdr([agents]),
        )
        payload = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(
            payload["attention"],
            {"atk-a": {"status": "blocked", "seq": 5}},
        )
        self.assertEqual(payload["gone"], [])
        self.assertEqual(payload["all"], all_agents)

    def test_gone_is_reported_until_ack_gone(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"
        # First run: the agent is present.
        self.run_watch(
            ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1"],
            WatchFakeHerdr([[_agent("atk-w1", "working", 3)]]),
        )
        # Second run: gone.
        code, out, _ = self.run_watch(
            ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1"],
            WatchFakeHerdr([[]]),
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["gone"], ["atk-w1"])

        # Ack-gone stops the report.
        code, out, _ = self.run_watch(
            ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1",
             "--ack-gone", "atk-w1"],
            WatchFakeHerdr([[]]),
        )
        self.assertEqual(code, 124)
        self.assertEqual(json.loads(out)["gone"], [])

    def test_second_concurrent_watcher_exits_2(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"
        with herdr_queue_runner._watch_lock(state):
            code, _, err = self.run_watch(
                ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1"],
                WatchFakeHerdr([[]]),
            )
        self.assertEqual(code, 2)
        self.assertIn("locked", err)

    @pytest.mark.regression(
        "watch-lock-error-misreported-as-contention",
        "AssertionError: 'cannot lock' not found in '[herdr_queue_runner] watch state",
    )
    def test_flock_failure_exits_2_as_a_lock_error_not_contention(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"

        def hard_error(_fd: int, _operation: int) -> None:
            raise OSError(errno.ENOLCK, "No locks available")

        with mock.patch.object(herdr_queue_runner.fcntl, "flock", hard_error):
            code, _, err = self.run_watch(
                ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1"],
                WatchFakeHerdr([[]]),
            )
        self.assertEqual(code, 2)
        # The diagnostic names the real failure, not contention.
        self.assertIn("cannot lock", err)
        self.assertIn("No locks available", err)
        self.assertNotIn("another watcher", err)

    def test_malformed_agent_record_exits_2_without_mutating_state(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"
        state.write_text('{"agents": {}, "membership": [], "pending_gone": []}')
        code, _, err = self.run_watch(
            ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1"],
            WatchFakeHerdr([[{"name": "atk-w1", "agent_status": "blocked"}]]),
        )
        self.assertEqual(code, 2)
        self.assertIn("state_change_seq", err)
        # State untouched.
        self.assertEqual(
            state.read_text(), '{"agents": {}, "membership": [], "pending_gone": []}'
        )

    def test_corrupt_state_exits_2(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"
        state.write_text("{not json")
        code, _, err = self.run_watch(
            ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1"],
            WatchFakeHerdr([[]]),
        )
        self.assertEqual(code, 2)
        self.assertIn("corrupt", err)

    def test_malformed_envelope_exits_2(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"

        def fake(argv: list[str]) -> dict[str, object]:
            return {"result": {"no_agents_here": []}}

        code, _, err = self.run_watch(
            ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1"], fake
        )
        self.assertEqual(code, 2)
        self.assertIn("malformed", err)

    def test_strict_rejects_unknown_names(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"
        code, _, err = self.run_watch(
            ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1", "--strict"],
            WatchFakeHerdr([[]]),
        )
        self.assertEqual(code, 2)
        self.assertIn("atk-w1", err)

    def test_grace_window_is_not_reset_by_reruns(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"
        # First run: an idle agent within grace -> suppressed, but first_seen_at persisted.
        code, _, _ = self.run_watch(
            ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1", "--grace-s", "60"],
            WatchFakeHerdr([[_agent("atk-w1", "idle", 3)]]),
        )
        self.assertEqual(code, 124)
        persisted = json.loads(state.read_text())
        first_seen = persisted["agents"]["atk-w1"]["first_seen_at"]
        self.assertGreater(first_seen, 0)

    def test_relaunch_under_same_name_resets_grace_and_ever_working(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"
        # Old session: working, seq=5, pane="w1:p1", first_seen_at=1000.0 (past grace window).
        old_time = 1000.0
        state.write_text(
            json.dumps({
                "agents": {
                    "atk-w1": {
                        "acked_seq": 5,
                        "first_seen_at": old_time,
                        "ever_working": True,
                        "last_seq": 5,
                        "pane_id": "w1:p1",
                        "agent_session": {"agent": "pi", "kind": "path", "value": "/path/s1.jsonl"},
                    }
                },
                "membership": ["atk-w1"],
                "pending_gone": [],
            })
        )
        # Relaunch under same name: new pane, new session, seq=1, status="idle" (startup flicker).
        new_agent = {
            "name": "atk-w1",
            "agent_status": "idle",
            "state_change_seq": 1,
            "pane_id": "w1:p2",
            "agent_session": {"agent": "pi", "kind": "path", "value": "/path/s2.jsonl"},
        }
        with mock.patch("time.time", return_value=1200.0):
            code, out, _ = self.run_watch(
                ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1", "--grace-s", "60"],
                WatchFakeHerdr([[new_agent]]),
            )
        # Startup idle must be suppressed by grace (timeout 124, attention empty)
        self.assertEqual(code, 124)
        payload = json.loads(out)
        self.assertEqual(payload["attention"], {})
        # State must be reset: first_seen_at updated to now (1200.0), ever_working False, acked_seq 0
        persisted = json.loads(state.read_text())
        agent_state = persisted["agents"]["atk-w1"]
        self.assertEqual(agent_state["first_seen_at"], 1200.0)
        self.assertFalse(agent_state["ever_working"])
        self.assertEqual(agent_state["acked_seq"], 0)
        self.assertEqual(agent_state["pane_id"], "w1:p2")
        self.assertEqual(agent_state["agent_session"]["value"], "/path/s2.jsonl")
        self.assertEqual(agent_state["last_seq"], 1)

    def test_relaunch_detected_by_seq_lower_than_persisted(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"
        state.write_text(
            json.dumps({
                "agents": {
                    "atk-w1": {
                        "acked_seq": 5,
                        "first_seen_at": 1000.0,
                        "ever_working": True,
                        "last_seq": 5,
                    }
                },
                "membership": ["atk-w1"],
                "pending_gone": [],
            })
        )
        # Only seq is lower (1 < 5); pane_id and agent_session absent
        new_agent = _agent("atk-w1", "idle", 1)
        with mock.patch("time.time", return_value=1200.0):
            code, out, _ = self.run_watch(
                ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1", "--grace-s", "60"],
                WatchFakeHerdr([[new_agent]]),
            )
        self.assertEqual(code, 124)
        persisted = json.loads(state.read_text())
        agent_state = persisted["agents"]["atk-w1"]
        self.assertEqual(agent_state["first_seen_at"], 1200.0)
        self.assertFalse(agent_state["ever_working"])
        self.assertEqual(agent_state["acked_seq"], 0)

    def test_relaunch_detected_by_terminal_id_change(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"
        state.write_text(
            json.dumps({
                "agents": {
                    "atk-w1": {
                        "acked_seq": 0,
                        "first_seen_at": 1000.0,
                        "ever_working": True,
                        "last_seq": 5,
                        "terminal_id": "term-1",
                    }
                },
                "membership": ["atk-w1"],
                "pending_gone": [],
            })
        )
        new_agent = {
            "name": "atk-w1",
            "agent_status": "idle",
            "state_change_seq": 5,
            "terminal_id": "term-2",
        }
        with mock.patch("time.time", return_value=1200.0):
            code, out, _ = self.run_watch(
                ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1", "--grace-s", "60"],
                WatchFakeHerdr([[new_agent]]),
            )
        self.assertEqual(code, 124)
        persisted = json.loads(state.read_text())
        agent_state = persisted["agents"]["atk-w1"]
        self.assertEqual(agent_state["first_seen_at"], 1200.0)
        self.assertFalse(agent_state["ever_working"])
        self.assertEqual(agent_state["terminal_id"], "term-2")

    def test_relaunch_detected_by_pane_id_change(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"
        state.write_text(
            json.dumps({
                "agents": {
                    "atk-w1": {
                        "acked_seq": 0,
                        "first_seen_at": 1000.0,
                        "ever_working": True,
                        "last_seq": 5,
                        "pane_id": "w1:p1",
                    }
                },
                "membership": ["atk-w1"],
                "pending_gone": [],
            })
        )
        new_agent = {
            "name": "atk-w1",
            "agent_status": "idle",
            "state_change_seq": 5,
            "pane_id": "w1:p2",
        }
        with mock.patch("time.time", return_value=1200.0):
            code, out, _ = self.run_watch(
                ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1", "--grace-s", "60"],
                WatchFakeHerdr([[new_agent]]),
            )
        self.assertEqual(code, 124)
        persisted = json.loads(state.read_text())
        agent_state = persisted["agents"]["atk-w1"]
        self.assertEqual(agent_state["first_seen_at"], 1200.0)
        self.assertFalse(agent_state["ever_working"])
        self.assertEqual(agent_state["pane_id"], "w1:p2")

    def test_unchanged_session_never_resets_state(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"
        original_time = 1000.0
        state.write_text(
            json.dumps({
                "agents": {
                    "atk-w1": {
                        "acked_seq": 3,
                        "first_seen_at": original_time,
                        "ever_working": True,
                        "last_seq": 4,
                        "pane_id": "w1:p1",
                        "terminal_id": "term-1",
                        "agent_session": {"agent": "pi", "kind": "path", "value": "/path/s1.jsonl"},
                    }
                },
                "membership": ["atk-w1"],
                "pending_gone": [],
            })
        )
        same_agent = {
            "name": "atk-w1",
            "agent_status": "working",
            "state_change_seq": 4,
            "pane_id": "w1:p1",
            "terminal_id": "term-1",
            "agent_session": {"agent": "pi", "kind": "path", "value": "/path/s1.jsonl"},
        }
        with mock.patch("time.time", return_value=1200.0):
            code, out, _ = self.run_watch(
                ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1", "--grace-s", "60"],
                WatchFakeHerdr([[same_agent]]),
            )
        self.assertEqual(code, 124)
        persisted = json.loads(state.read_text())
        agent_state = persisted["agents"]["atk-w1"]
        self.assertEqual(agent_state["first_seen_at"], original_time)
        self.assertTrue(agent_state["ever_working"])
        self.assertEqual(agent_state["acked_seq"], 3)

    def test_work_then_block_between_polls_is_surfaced(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"
        code, out, _ = self.run_watch(
            ["watch", "atk-w1", "--state", str(state), "--timeout-s", "1"],
            WatchFakeHerdr([
                [_agent("atk-w1", "working", 3)],
                [_agent("atk-w1", "blocked", 4)],
            ]),
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["attention"]["atk-w1"], {"status": "blocked", "seq": 4})

    def test_atomic_write_leaves_previous_state_on_interrupted_write(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"
        good = {"agents": {}, "membership": [], "pending_gone": []}
        state.write_text(json.dumps(good))
        # A stray temp file (as an interrupted write would leave) must not be read.
        state.with_name("watch.json.tmp").write_text("{corrupt")
        herdr_queue_runner._load_watch_state(state)  # reads the real file, not the tmp
        self.assertEqual(json.loads(state.read_text()), good)

    def test_prefix_matched_late_arrival_is_surfaced(self) -> None:
        state = Path(tempfile.mkdtemp()) / "watch.json"
        code, out, _ = self.run_watch(
            ["watch", "atk-w1", "--prefix", "atk", "--state", str(state), "--timeout-s", "1"],
            WatchFakeHerdr([
                [_agent("atk-w1", "working", 1)],
                [_agent("atk-w1", "working", 1), _agent("atk-late", "blocked", 2)],
            ]),
        )
        self.assertEqual(code, 0)
        self.assertIn("atk-late", json.loads(out)["attention"])


class _CallRecorder:
    """Records herdr argv; answers every call with an empty result."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> dict[str, object]:
        self.calls.append(list(argv))
        return {"result": {}}


# The same literal is pinned in pi/test/question-tool.test.ts: the hash is the
# one contract the Python and TypeScript sides share.
PINNED_SESSION = "/home/u/.pi/agent/sessions/--home-u-repo--/2026-12-17T00-00-00-000Z_s.jsonl"
PINNED_DIGEST = "792b4ded1127585c"


def _pi_question(
    call_id: str = "question_7_abc",
    *questions: tuple[str, list[str]],
) -> dict[str, object]:
    """A pi `question` tool call with the given (question, labels) pairs."""
    specs = questions or (("Commit the staged work?", ["Yes, commit", "Stop here"]),)
    return {
        "type": "toolCall",
        "id": call_id,
        "name": "question",
        "arguments": {
            "questions": [
                {
                    "header": f"Q{i}",
                    "question": text,
                    "options": [{"label": label, "description": "d"} for label in labels],
                }
                for i, (text, labels) in enumerate(specs)
            ]
        },
    }


class PiQuestionTool:
    """Fake pi worker: its question tool and herdr status, on a fake clock.

    ``mode`` is what the tool does with an answer file: ``take`` (rename to
    .taken and log a foreman result), ``reject``, ``ignore`` (an older
    extension), ``user`` (a person answers first), or ``take-silent`` (takes
    the file but never logs). Esc cancels the call and unblocks the worker.
    """

    def __init__(
        self,
        session: Path,
        call_id: str,
        mode: str = "take",
        *,
        live_session: bool = True,
        records_prompt: bool = True,
    ) -> None:
        self.session = session
        self.call_id = call_id
        self.mode = mode
        self.live_session = live_session
        self.records_prompt = records_prompt
        self.status = "blocked"
        self.calls: list[list[str]] = []
        self.answer_seen: dict[str, object] | None = None
        self.now = 0.0
        # What the worker does with esc and the prompt; tests flip these.
        self.harness = "pi"
        self.esc_cancels = True
        self.status_after_esc = "idle"
        self.harness_after_esc = "pi"
        self.prompt_refused = False
        self.refuse_live_check = False
        self._get_calls = 0

    @property
    def directory(self) -> Path:
        return herdr_queue_runner.answer_channel_dir(self.session)

    def _log_result(self, details: dict[str, object]) -> None:
        record = _message(
            "toolResult",
            _text_block("result"),
            toolCallId=self.call_id,
            toolName="question",
            details=details,
        )
        with self.session.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        file = self.directory / f"{self.call_id}.json"
        if not file.exists() or self.mode == "ignore":
            return
        if self.mode == "vanish":  # removed by someone else, never taken
            file.unlink()
            return
        self.answer_seen = json.loads(file.read_text(encoding="utf-8"))
        if self.mode == "reject":
            (self.directory / f"{self.call_id}.rejected").write_text("unlisted option\n")
            file.unlink()
        elif self.mode == "user":
            self._log_result({"cancelled": False, "answers": []})
            self.status = "working"
        else:
            file.rename(self.directory / f"{self.call_id}.taken")
            if self.mode == "take":
                self._log_result({"cancelled": False, "answers": [], "answeredBy": "foreman"})
                self.status = "working"

    def __call__(self, argv: list[str]) -> dict[str, object]:
        self.calls.append(list(argv))
        if argv[:2] == ["agent", "get"]:
            self._get_calls += 1
            if self.refuse_live_check and self._get_calls == 2:
                raise herdr_queue_runner.RefusedError("herdr agent get refused")
            return {
                "result": {
                    "agent": {
                        "agent_status": self.status,
                        "pane_id": "w:p1",
                        "agent": self.harness,
                        "agent_session": (
                            _pi_session(self.session)
                            if self.live_session and self.harness == "pi"
                            else None
                        ),
                    }
                }
            }
        if argv[:3] == ["pane", "send-keys", "w:p1"] and argv[3:] == ["esc"]:
            self._log_result({"cancelled": self.esc_cancels, "answers": []})
            self.status = self.status_after_esc
            self.harness = self.harness_after_esc
        if argv[:2] == ["agent", "prompt"] and self.prompt_refused:
            raise herdr_queue_runner.RefusedError("herdr refused the prompt")
        if argv[:2] == ["agent", "prompt"] and self.records_prompt:
            with self.session.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(_message("user", _text_block(argv[3]))) + "\n")
        return {"result": {}}

    def inputs(self) -> list[list[str]]:
        return [c for c in self.calls if c[:2] in (["pane", "send-keys"], ["agent", "prompt"])]


class PiAnswerChannelTests(unittest.TestCase):
    """`answer` hands a pi worker's decision to its question tool as data."""

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        path = herdr_queue_runner.launch_log_file()
        if path.exists():
            path.unlink()
        self.addCleanup(lambda: path.unlink(missing_ok=True))

    def session(self, *records: dict[str, object]) -> Path:
        path = self.dir / "session.jsonl"
        _write_session(path, *(records or (_message("assistant", _pi_question()),)))
        return path

    def damaged_session(self) -> Path:
        """A question call, a terminated bad line, then that call's result."""
        call_id = "question_7_abc"
        path = self.session(_message("assistant", _pi_question(call_id)))
        with path.open("a", encoding="utf-8") as handle:
            handle.write("{not json\n")
            handle.write(
                json.dumps(
                    _message(
                        "toolResult",
                        _text_block("answered"),
                        toolCallId=call_id,
                        toolName="question",
                        details={"cancelled": False},
                    )
                )
                + "\n"
            )
        return path

    def run_cli(
        self, tool: PiQuestionTool, argv: list[str]
    ) -> tuple[int, dict[str, object]]:
        with (
            mock.patch.object(herdr_queue_runner, "herdr", tool),
            mock.patch.object(herdr_queue_runner.time, "sleep", tool.sleep),
            mock.patch.object(herdr_queue_runner.time, "monotonic", lambda: tool.now),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            sys.argv = ["herdr_queue_runner.py", *argv]
            out = io.StringIO()
            try:
                with redirect_stdout(out), redirect_stderr(io.StringIO()):
                    herdr_queue_runner.main()
                code = 0
            except SystemExit as exc:
                code = int(exc.code or 0)
            return code, json.loads(out.getvalue())

    def run_answer(
        self, tool: PiQuestionTool, *selection: str
    ) -> tuple[int, dict[str, object]]:
        return self.run_cli(
            tool,
            [
                "answer", "atk-w1", "--expect-pane", "w:p1",
                *selection, "--settle-s", "1", "--channel-timeout-s", "2",
            ],
        )

    def dependency_grant(self) -> Path:
        worker_policy.write_launch_record(
            agent="atk-w1", pane="w:p1", slug="atk-w1", cwd=str(self.dir)
        )
        approval = worker_policy.approvals_dir("atk-w1") / "dependency.json"
        self.addCleanup(lambda: approval.unlink(missing_ok=True))
        self.addCleanup(
            lambda: worker_policy.launch_record_path("atk-w1").unlink(missing_ok=True)
        )
        return approval

    def assert_channel_clean(self, tool: PiQuestionTool) -> None:
        self.assertFalse(tool.directory.exists() and any(tool.directory.iterdir()))

    def test_channel_dir_hash_is_pinned(self) -> None:
        self.assertEqual(
            herdr_queue_runner.answer_channel_dir(PINNED_SESSION),
            herdr_queue_runner.agent_toolkit_paths.path_for("question-answers")
            / PINNED_DIGEST,
        )

    def test_index_is_answered_through_the_channel(self) -> None:
        tool = PiQuestionTool(self.session(), "question_7_abc")
        code, out = self.run_answer(tool, "--index", "2")
        self.assertEqual(
            (code, out["state"], out["result"], out["input_sent"]),
            (0, "answered", "ok", "channel"),
        )
        self.assertEqual(
            tool.answer_seen,
            {
                "version": 1,
                "toolCallId": "question_7_abc",
                "answeredBy": "foreman",
                "answers": [{"selected": ["Stop here"], "custom": None}],
            },
        )
        self.assertEqual(tool.inputs(), [])
        self.assert_channel_clean(tool)

    def test_option_fragment_and_other_text_reach_the_file(self) -> None:
        cases = {
            ("--option", "stop"): {"selected": ["Stop here"], "custom": None},
            ("--other", "--text", "read the notes"): {"selected": [], "custom": "read the notes"},
        }
        for selection, entry in cases.items():
            with self.subTest(selection=selection):
                tool = PiQuestionTool(self.session(), "question_7_abc")
                code, _ = self.run_answer(tool, *selection)
                self.assertEqual(code, 0)
                assert tool.answer_seen is not None
                self.assertEqual(tool.answer_seen["answers"], [entry])

    def test_rejected_answer_exits_3_with_the_reason(self) -> None:
        tool = PiQuestionTool(self.session(), "question_7_abc", mode="reject")
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["input_sent"]), (3, "answer-rejected", "none")
        )
        self.assertIn("unlisted option", out["reason"])
        self.assertEqual(tool.inputs(), [])
        self.assert_channel_clean(tool)

    def test_untaken_answer_falls_back_to_esc_then_prompt(self) -> None:
        tool = PiQuestionTool(self.session(), "question_7_abc", mode="ignore")
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["result"], out["input_sent"]),
            (0, "answered", "ok", "submitted"),
        )
        self.assertEqual(
            tool.inputs(),
            [
                ["pane", "send-keys", "w:p1", "esc"],
                ["agent", "prompt", "atk-w1", "Commit the staged work?\nAnswer: Yes, commit"],
            ],
        )
        self.assert_channel_clean(tool)

    def test_an_answer_from_someone_else_wins(self) -> None:
        tool = PiQuestionTool(self.session(), "question_7_abc", mode="user")
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["result"]),
            (5, "answered-elsewhere", "answered_elsewhere"),
        )
        self.assertEqual(tool.inputs(), [])

    def test_taken_but_unlogged_is_unconfirmed(self) -> None:
        tool = PiQuestionTool(self.session(), "question_7_abc", mode="take-silent")
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["result"], out["input_sent"]),
            (5, "unconfirmed", "submitted_unconfirmed", "channel"),
        )
        self.assertEqual(tool.inputs(), [])
        self.assert_channel_clean(tool)

    def test_multi_question_call_takes_only_a_whole_decision(self) -> None:
        call = _pi_question(
            "question_7_two",
            ("Commit?", ["Yes", "No"]),
            ("Push?", ["Push", "Hold"]),
        )
        tool = PiQuestionTool(self.session(_message("assistant", call)), "question_7_two")
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["input_sent"]),
            (3, "whole-decision-needed", "none"),
        )
        self.assertIn("--other --text", out["reason"])
        self.assertEqual(tool.inputs(), [])

        tool = PiQuestionTool(self.session(_message("assistant", call)), "question_7_two")
        code, out = self.run_answer(tool, "--other", "--text", "commit yes push no")
        self.assertEqual(
            (code, out["state"], out["input_sent"]), (0, "answered", "submitted")
        )
        self.assertIsNone(tool.answer_seen)
        self.assertEqual(tool.inputs()[-1], ["agent", "prompt", "atk-w1", "commit yes push no"])

    def test_refusals_write_and_send_nothing(self) -> None:
        call_id = "question_7_abc"
        closed = {
            "answered": [
                _message("assistant", _pi_question(call_id)),
                _message("toolResult", _text_block("x"), toolCallId=call_id,
                         toolName="question", details={"cancelled": False}),
            ],
            "later turn": [
                _message("assistant", _pi_question(call_id)),
                _message("assistant", _text_block("re-reading the diff")),
            ],
            "no question": [_message("assistant", _text_block("all done"))],
        }
        for name, records in closed.items():
            with self.subTest(case=name):
                tool = PiQuestionTool(self.session(*records), call_id)
                code, out = self.run_answer(tool, "--index", "1")
                self.assertEqual(
                    (code, out["state"], out["input_sent"]),
                    (3, "worker-not-asking", "none"),
                )
                self.assertIsNone(tool.answer_seen)
                self.assertEqual(tool.inputs(), [])
        selections = {
            "too short": (("--option", "st"), ["Yes, commit", "Stop here"]),
            "unlisted": (("--option", "merge"), ["Yes, commit", "Stop here"]),
            "free-text label": (("--option", "Something else (type it)"), None),
            "free-text index": (("--index", "3"), None),
            "out of range": (("--index", "9"), ["Yes, commit", "Stop here"]),
        }
        for name, (selection, listed) in selections.items():
            with self.subTest(case=name):
                tool = PiQuestionTool(self.session(), call_id)
                code, out = self.run_answer(tool, *selection)
                self.assertEqual(
                    (code, out["state"], out["input_sent"]),
                    (3, "answer-rejected", "none"),
                )
                if listed is None:
                    self.assertNotIn("options", out)
                else:
                    self.assertEqual(out["options"], listed)
                self.assertIsNone(tool.answer_seen)
                self.assertEqual(tool.inputs(), [])
                self.assertFalse(tool.directory.exists())
        for name, status in (("not blocked", "working"),):
            with self.subTest(case=name):
                tool = PiQuestionTool(self.session(), call_id)
                tool.status = status
                code, out = self.run_answer(tool, "--index", "1")
                self.assertEqual(
                    (code, out["state"], out["input_sent"]),
                    (3, "worker-not-asking", "none"),
                )
                self.assertFalse(tool.directory.exists())

    @pytest.mark.regression("answer-escapes-a-call-queued-behind-another", "AssertionError: Tuples differ: (0, 'submitted') != (3, 'none')")
    def test_a_question_behind_an_unanswered_call_is_left_alone(self) -> None:
        # pi runs one message's calls in order: while the bash call waits (for a
        # permission prompt, say), its question is not on screen yet.
        bash = {"type": "toolCall", "id": "bash_1", "name": "bash", "arguments": {}}
        message = _message("assistant", bash, _pi_question())
        tool = PiQuestionTool(self.session(message), "question_7_abc", mode="ignore")
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["input_sent"]), (3, "worker-not-asking", "none")
        )
        self.assertEqual(tool.inputs(), [])
        self.assertFalse(tool.directory.exists())

    @pytest.mark.regression("answer-reads-an-earlier-launch-on-a-reused-pane", "AssertionError: Tuples differ: (0, 'submitted') != (3, 'none')")
    def test_an_earlier_launch_on_the_pane_is_never_answered(self) -> None:
        stale = self.session()
        for session in (str(stale), None):  # the newest row has no session yet
            row = {"kind": "worker", "agent": "atk-w1", "pane": "w:p1", "tab": "w:t1"}
            row["worker_session"] = session
            path = herdr_queue_runner.launch_log_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row) + "\n")
        tool = PiQuestionTool(stale, "question_7_abc", mode="ignore", live_session=False)
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["input_sent"]), (3, "record-unreadable", "none")
        )
        self.assertEqual(tool.inputs(), [])

    @pytest.mark.regression("answer-traceback-on-unwritable-channel", "NotADirectoryError: [Errno 20] Not a directory")
    def test_an_unwritable_channel_exits_3_with_nothing_sent(self) -> None:
        tool = PiQuestionTool(self.session(), "question_7_abc")
        blocker = tool.directory.parent
        shutil.rmtree(blocker, ignore_errors=True)  # left by earlier tests
        blocker.parent.mkdir(parents=True, exist_ok=True)
        blocker.write_text("not a directory\n", encoding="utf-8")
        self.addCleanup(blocker.unlink)
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["result"], out["input_sent"]),
            (3, "channel-unwritable", "needs_manual", "none"),
        )
        self.assertEqual(tool.inputs(), [])

    @pytest.mark.regression("answer-fallback-reports-an-unrecorded-prompt-as-ok", "AssertionError: Tuples differ: (0, 'ok', 'submitted') != (5, 'submitted_unconfirmed', 'submitted')")
    def test_an_unrecorded_fallback_prompt_is_unconfirmed(self) -> None:
        tool = PiQuestionTool(
            self.session(), "question_7_abc", mode="ignore", records_prompt=False
        )
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["result"], out["input_sent"]),
            (5, "unconfirmed", "submitted_unconfirmed", "submitted"),
        )

    @pytest.mark.regression("answer-channel-timeout-accepts-infinity", "AssertionError: 0 != 2")
    def test_the_channel_timeout_must_be_finite(self) -> None:
        tool = PiQuestionTool(self.session(), "question_7_abc")
        sys.argv = [
            "herdr_queue_runner.py", "answer", "atk-w1", "--expect-pane", "w:p1",
            "--index", "1", "--channel-timeout-s", "inf",
        ]
        err = io.StringIO()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", tool),
            mock.patch.object(herdr_queue_runner.time, "sleep", tool.sleep),
            mock.patch.object(herdr_queue_runner.time, "monotonic", lambda: tool.now),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
            self.assertRaises(SystemExit) as caught,
        ):
            herdr_queue_runner.main()
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("--channel-timeout-s", err.getvalue())  # argparse refused it
        self.assertEqual(tool.calls, [])

    @pytest.mark.regression("answer-escapes-a-non-pi-worker-on-a-reused-pane", "AssertionError: Tuples differ: (0, 'submitted') != (3, 'none')")
    def test_a_worker_of_another_harness_is_refused(self) -> None:
        stale = self.session()
        row = {"kind": "worker", "agent": "atk-w1", "pane": "w:p1", "tab": "w:t1"}
        row.update(worker_harness="pi", worker_session=str(stale))
        path = herdr_queue_runner.launch_log_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(row) + "\n", encoding="utf-8")
        for harness in ("agy", "codex"):
            with self.subTest(harness=harness):
                tool = PiQuestionTool(
                    stale, "question_7_abc", mode="ignore", live_session=False
                )
                tool.harness = harness
                code, out = self.run_answer(tool, "--index", "1")
                self.assertEqual(
                    (code, out["state"], out["input_sent"]),
                    (3, "wrong-worker", "none"),
                )
                self.assertEqual(tool.inputs(), [])
                self.assertFalse(tool.directory.exists())

    def test_a_pi_worker_with_an_old_copilot_row_is_answered(self) -> None:
        row = {"kind": "worker", "agent": "atk-w1", "pane": "w:p1", "tab": "w:t1"}
        row.update(worker_harness="copilot", worker_session="11111111-2222-4333-8444-555555555555")
        path = herdr_queue_runner.launch_log_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(row) + "\n", encoding="utf-8")
        tool = PiQuestionTool(self.session(), "question_7_abc")
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["input_sent"]), (0, "answered", "channel")
        )

    @pytest.mark.regression("answer-prompts-a-worker-that-exited-after-esc", "AssertionError: Tuples differ: (0, 'submitted') != (4, 'navigation')")
    def test_a_worker_that_exits_after_esc_gets_no_prompt(self) -> None:
        tool = PiQuestionTool(self.session(), "question_7_abc", mode="ignore")
        tool.status_after_esc = "exited"
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["input_sent"]), (4, "after-input", "navigation")
        )
        self.assertEqual(tool.inputs(), [["pane", "send-keys", "w:p1", "esc"]])

    def test_a_different_worker_after_esc_gets_no_prompt(self) -> None:
        # The pane's launch row still names this pi session, so only the live
        # harness label shows the worker changed.
        session = self.session()
        row = {"kind": "worker", "agent": "atk-w1", "pane": "w:p1", "tab": "w:t1"}
        row.update(worker_harness="pi", worker_session=str(session))
        path = herdr_queue_runner.launch_log_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(row) + "\n", encoding="utf-8")
        tool = PiQuestionTool(session, "question_7_abc", mode="ignore")
        tool.harness_after_esc = "agy"
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["input_sent"]), (4, "after-input", "navigation")
        )
        self.assertEqual(tool.inputs(), [["pane", "send-keys", "w:p1", "esc"]])

    def test_a_person_answering_during_esc_gets_no_prompt(self) -> None:
        tool = PiQuestionTool(self.session(), "question_7_abc", mode="ignore")
        tool.esc_cancels = False
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["result"]),
            (5, "answered-elsewhere", "answered_elsewhere"),
        )
        self.assertEqual(tool.inputs(), [["pane", "send-keys", "w:p1", "esc"]])

    def test_a_herdr_refusal_after_esc_is_exit_4(self) -> None:
        tool = PiQuestionTool(self.session(), "question_7_abc", mode="ignore")
        tool.prompt_refused = True
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["result"], out["input_sent"]),
            (4, "after-input", "needs_manual", "navigation"),
        )

    @pytest.mark.regression("answer-writes-outside-the-channel-for-an-unsafe-call-id", "AssertionError: Tuples differ: (0, 'channel') != (3, 'none')")
    def test_an_unsafe_call_id_is_refused_before_any_write(self) -> None:
        for call_id in ("../escape", "a/b", ".."):
            with self.subTest(call_id=call_id):
                parent = herdr_queue_runner.agent_toolkit_paths.path_for(
                    "question-answers"
                )
                before = set(parent.rglob("*.json")) if parent.exists() else set()
                session = self.session(_message("assistant", _pi_question(call_id)))
                tool = PiQuestionTool(session, call_id)
                code, out = self.run_answer(tool, "--index", "1")
                self.assertEqual(
                    (code, out["state"], out["input_sent"]),
                    (3, "record-unreadable", "none"),
                )
                after = set(parent.rglob("*.json")) if parent.exists() else set()
                self.assertEqual(after, before)
                self.assertEqual(tool.inputs(), [])

    @pytest.mark.regression("answer-reports-a-vanished-file-as-taken", "AssertionError: Tuples differ: (5, 'channel') != (0, 'submitted')")
    def test_a_file_gone_without_a_receipt_falls_back(self) -> None:
        tool = PiQuestionTool(self.session(), "question_7_abc", mode="vanish")
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["input_sent"]), (0, "answered", "submitted")
        )

    @pytest.mark.regression("answer-trusts-a-receipt-left-by-a-killed-run", "AssertionError: Tuples differ: (3, 'none') != (0, 'channel')")
    def test_a_receipt_left_by_an_earlier_run_is_ignored(self) -> None:
        tool = PiQuestionTool(self.session(), "question_7_abc")
        tool.directory.mkdir(parents=True, exist_ok=True)
        (tool.directory / "question_7_abc.rejected").write_text("old reason\n")
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["input_sent"]), (0, "answered", "channel")
        )

    def test_refused_before_anything_is_read(self) -> None:
        tool = PiQuestionTool(self.session(), "question_7_abc")
        tool.calls.clear()
        cases = {
            "wrong pane": (
                ["--expect-pane", "w:p9", "--index", "1"],
                (3, {"state": "wrong-worker", "result": "needs_manual", "input_sent": "none"}),
            ),
            "text with a leading space": (
                ["--other", "--text", " hi"],
                (2, None),
            ),
        }
        for name, (extra, (expected_code, expected_fields)) in cases.items():
            with self.subTest(case=name):
                argv = ["herdr_queue_runner.py", "answer", "atk-w1"]
                if "--expect-pane" not in extra:
                    argv += ["--expect-pane", "w:p1"]
                sys.argv = argv + extra
                out, err = io.StringIO(), io.StringIO()
                with (
                    mock.patch.object(herdr_queue_runner, "herdr", tool),
                    mock.patch.object(herdr_queue_runner.time, "sleep", tool.sleep),
                    mock.patch.object(herdr_queue_runner.time, "monotonic", lambda: tool.now),
                    mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
                    redirect_stdout(out),
                    redirect_stderr(err),
                    self.assertRaises(SystemExit) as caught,
                ):
                    herdr_queue_runner.main()
                self.assertEqual(caught.exception.code, expected_code)
                if expected_fields is None:
                    self.assertEqual(out.getvalue(), "")
                    self.assertIn("[herdr_queue_runner]", err.getvalue())
                else:
                    payload = json.loads(out.getvalue())
                    self.assertEqual(
                        {key: payload[key] for key in expected_fields},
                        expected_fields,
                    )
                self.assertEqual(tool.inputs(), [])
                self.assertFalse(tool.directory.exists())
        # Positive control: the same fake answers a valid call.
        control = PiQuestionTool(self.session(), "question_7_abc", mode="take")
        code, out = self.run_answer(control, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["input_sent"]), (0, "answered", "channel")
        )

    def test_pre_input_herdr_refusal_is_herdr_refused(self) -> None:
        tool = PiQuestionTool(self.session(), "question_7_abc", mode="ignore")
        tool.refuse_live_check = True
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["result"], out["input_sent"]),
            (3, "herdr-refused", "needs_manual", "none"),
        )
        self.assertEqual(tool.inputs(), [])
        # Positive control: the same fake sends through esc-then-prompt once
        # the live-worker check answers.
        control = PiQuestionTool(self.session(), "question_7_abc", mode="ignore")
        code, out = self.run_answer(control, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["result"], out["input_sent"]),
            (0, "answered", "ok", "submitted"),
        )
        self.assertEqual(
            control.inputs()[:1], [["pane", "send-keys", "w:p1", "esc"]]
        )
        self.assertEqual(control.inputs()[1][:3], ["agent", "prompt", "atk-w1"])

    def test_an_unreadable_question_call_is_record_unreadable(self) -> None:
        call = _pi_question("question_7_bad")
        call["arguments"]["questions"][0]["options"] = []
        tool = PiQuestionTool(
            self.session(_message("assistant", call)), "question_7_bad"
        )
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["input_sent"]), (3, "record-unreadable", "none")
        )
        self.assertEqual(tool.inputs(), [])
        # Positive control: a readable call on the same fake answers.
        control = PiQuestionTool(self.session(), "question_7_abc")
        code, out = self.run_answer(control, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["result"], out["input_sent"]),
            (0, "answered", "ok", "channel"),
        )

    @pytest.mark.regression(
        "answer-refuses-a-damaged-session-log-line",
        "AssertionError: Tuples differ: (3, 'worker-not-asking', 'needs_manual', 'none') != (3, 'record-unreadable', 'needs_manual', 'none')",
    )
    def test_a_damaged_log_line_is_record_unreadable(self) -> None:
        tool = PiQuestionTool(self.damaged_session(), "question_7_abc")
        code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["result"], out["input_sent"]),
            (3, "record-unreadable", "needs_manual", "none"),
        )
        self.assertIn("pi session", out["reason"])
        self.assertEqual(tool.inputs(), [])
        self.assert_channel_clean(tool)
        # An unterminated final fragment is a write in progress, still ignored.
        torn = self.session(_message("assistant", _pi_question()))
        with torn.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_message("assistant", _text_block("later"))))
        open_call = herdr_queue_runner._open_pi_question(torn)
        assert open_call is not None
        self.assertEqual(open_call.call_id, "question_7_abc")

    @pytest.mark.regression(
        "approve-refuses-a-damaged-session-log-line",
        "AssertionError: Tuples differ: (3, 'worker-not-asking', 'none', 'removed') != (3, 'record-unreadable', 'none', 'removed')",
    )
    def test_approve_refuses_a_damaged_log_and_removes_the_grant(self) -> None:
        tool = PiQuestionTool(self.damaged_session(), "question_7_abc")
        approval = self.dependency_grant()
        code, out = self.run_cli(
            tool,
            [
                "approve", "atk-w1", "--expect-pane", "w:p1",
                "--class", "dependency", "--index", "1",
                "--settle-s", "1", "--channel-timeout-s", "2",
            ],
        )
        self.assertEqual(
            (code, out["state"], out["input_sent"], out["approval"]),
            (3, "record-unreadable", "none", "removed"),
        )
        self.assertFalse(approval.exists())
        self.assertEqual(tool.inputs(), [])
        self.assert_channel_clean(tool)

    def test_an_unwithdrawable_answer_file_is_unconfirmed(self) -> None:
        tool = PiQuestionTool(self.session(), "question_7_abc", mode="ignore")
        answer_file = tool.directory / "question_7_abc.json"
        original_unlink = Path.unlink

        def refuse_answer_file(path: Path, *args: object, **kwargs: object) -> None:
            if path == answer_file:
                raise PermissionError("cannot withdraw the answer file")
            original_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", refuse_answer_file):
            code, out = self.run_answer(tool, "--index", "1")
        self.assertEqual(
            (code, out["state"], out["result"], out["input_sent"]),
            (5, "unconfirmed", "submitted_unconfirmed", "channel"),
        )
        self.assertEqual(tool.inputs(), [])
        # Positive control: normally the untaken file is withdrawn and the
        # decision falls back to esc-then-prompt.
        control = PiQuestionTool(self.session(), "question_7_abc", mode="ignore")
        code, out = self.run_answer(control, "--index", "2")
        self.assertEqual(
            (code, out["state"], out["input_sent"]), (0, "answered", "submitted")
        )
        answer_file.unlink(missing_ok=True)

    def test_match_label_never_guesses(self) -> None:
        # The matching cases the screen-parser fixtures carried, now against the
        # call's own labels (which never include the free-text escape).
        menus = {
            "commit": ["Yes, commit (Recommended)"],
            "narrow": ["Commit (Recommended)", "Don't commit yet"],
            "plan": ["Commit now (Recommended)", "Stop here"],
            "ok": ["OK", "Cancel"],
            "merge": ["Merge + push + cleanup (Recommended)", "Merge and push only"],
            "padded": [" Hold ", "Hold and push"],  # pi trims labels it shows
        }
        cases = [
            ("commit", "yes, commit", 0),
            ("commit", "commit", 0),
            ("commit", "something else", None),
            ("commit", "type it", None),
            ("narrow", "commit", None),  # both labels contain it
            ("narrow", "commit (recommended)", 0),
            ("narrow", "don't commit yet", 1),
            ("plan", "no", None),
            ("plan", "Stop here", 1),
            ("plan", "stop", 1),
            ("plan", "commit now", 0),
            ("plan", "stophere", 1),
            ("plan", "st", None),  # too short for a fragment
            ("ok", "ok", 0),
            ("ok", "Cancel", 1),
            ("ok", "nothing like these", None),
            ("ok", "   ", None),
            ("merge", "merge + push + cleanup (recommended)", 0),
            ("merge", "Merge and push only", 1),
            ("merge", "Merge", None),
            ("merge", "in", None),
            ("padded", "Hold", 0),
        ]
        for menu, answer, expected in cases:
            with self.subTest(menu=menu, answer=answer):
                self.assertEqual(
                    herdr_queue_runner.match_label(answer, menus[menu]), expected
                )


class CopilotAnswerFakeHerdr:
    def __init__(
        self,
        events_path: Path,
        *,
        harness: str = "copilot",
        session_id: str = "11111111-2222-4333-8444-555555555555",
        record_cancel_completion: bool = True,
        ready_after_cancel: bool = True,
        status_after_cancel: str = "idle",
        pane_text: str | None = None,
        completion: str = "ask-user-cancelled",
        records_prompt: bool = True,
    ) -> None:
        self.completion = completion
        self.records_prompt = records_prompt
        self.events_path = events_path
        self.harness = harness
        self.session_id = session_id
        self.record_cancel_completion = record_cancel_completion
        self.ready_after_cancel = ready_after_cancel
        self.status_after_cancel = status_after_cancel
        self.pane_text = pane_text or "Stable worker output"
        self.escaped = False
        self.submitted = False
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> dict[str, object]:
        self.calls.append(list(argv))
        if argv[:2] == ["agent", "get"]:
            status = (
                self.status_after_cancel
                if self.escaped and self.ready_after_cancel
                else "blocked"
            )
            return {
                "result": {
                    "agent": {
                        "agent_status": status,
                        "pane_id": "w:p1",
                        "agent": self.harness,
                        "agent_session": {
                            "kind": "id",
                            "value": self.session_id,
                            "agent": self.harness,
                        },
                    }
                }
            }
        if argv[:3] == ["pane", "send-keys", "w:p1"]:
            if argv[3:] == ["esc"]:
                self.escaped = True
                if self.record_cancel_completion:
                    completion = (
                        self.completion  # a raw completion event line
                        if self.completion.startswith("{")
                        else (COPILOT_EVENTS_DIR / f"{self.completion}.jsonl")
                        .read_text(encoding="utf-8")
                        .splitlines()[-1]
                    )
                    with self.events_path.open("a", encoding="utf-8") as handle:
                        handle.write(completion + "\n")
            elif argv[3:] == ["enter"]:
                self.submitted = True
            return {"result": {}}
        if argv[:2] == ["pane", "read"]:
            text = "Stable worker output" if self.submitted else self.pane_text
            return {"result": {"text": text}}
        if argv[:2] == ["agent", "prompt"] and self.records_prompt:
            event = {"type": "user.message", "data": {"content": argv[3]}}
            with self.events_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event) + "\n")
        return {"result": {}}

    def sent_keys(self) -> list[list[str]]:
        return [call for call in self.calls if call[:2] == ["pane", "send-keys"]]

    def prompts(self) -> list[list[str]]:
        return [call for call in self.calls if call[:2] == ["agent", "prompt"]]


class CopilotAnswerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.session_id = "11111111-2222-4333-8444-555555555555"
        self.events_path = (
            Path.home()
            / ".copilot"
            / "session-state"
            / self.session_id
            / "events.jsonl"
        )
        self.events_path.parent.mkdir(parents=True, exist_ok=True)
        launch_log = herdr_queue_runner.launch_log_file()
        launch_log.parent.mkdir(parents=True, exist_ok=True)
        launch_log.write_text(
            json.dumps(
                {
                    "pane": "w:p1",
                    "worker_harness": "copilot",
                    "worker_session": self.session_id,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        self.addCleanup(lambda: self.events_path.unlink(missing_ok=True))
        self.addCleanup(lambda: launch_log.unlink(missing_ok=True))

    def _load_events(self, fixture: str) -> None:
        content = (COPILOT_EVENTS_DIR / fixture).read_text(encoding="utf-8")
        self.events_path.write_text(content, encoding="utf-8")

    def _run_answer(
        self,
        argv: list[str],
        fake: Callable,
        *,
        sleep: Callable[[float], None] | None = None,
    ) -> tuple[int, str]:
        ticks = iter(range(1_000))
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(
                herdr_queue_runner.time, "sleep", sleep or (lambda _s: None)
            ),
            mock.patch.object(
                herdr_queue_runner.time, "monotonic", lambda: float(next(ticks))
            ),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            sys.argv = ["herdr_queue_runner.py", *argv]
            out = io.StringIO()
            try:
                with redirect_stdout(out):
                    herdr_queue_runner.main()
            except SystemExit as exc:
                return int(exc.code or 0), out.getvalue()
            return 0, out.getvalue()

    def _answer(self, fake: CopilotAnswerFakeHerdr, *selection: str) -> tuple[int, str]:
        return self._run_answer(
            [
                "answer", "atk-w1", "--expect-pane", "w:p1", *selection,
                "--settle-s", "0",
            ],
            fake,
        )

    @pytest.mark.regression(
        "copilot-newest-open-question-wins", "AssertionError: 3 != 0"
    )
    def test_newest_open_question_wins(self) -> None:
        older = {
            "type": "tool.execution_start",
            "toolCallId": "ask_old",
            "toolName": "ask_user",
            "arguments": {
                "message": "Older question?",
                "requestedSchema": {
                    "type": "object",
                    "properties": {"answer": {"type": "string", "enum": ["Old"]}},
                },
            },
        }
        newest = json.loads(
            (COPILOT_EVENTS_DIR / "ask-user-open-choice.jsonl").read_text(
                encoding="utf-8"
            )
        )
        self.events_path.write_text(
            "\n".join(json.dumps(record) for record in (older, newest)) + "\n",
            encoding="utf-8",
        )
        fake = CopilotAnswerFakeHerdr(self.events_path)
        code, out = self._answer(fake, "--index", "1")
        self.assertEqual((code, json.loads(out)["state"]), (0, "answered"))
        self.assertEqual(fake.prompts()[0][-1], "Approve commit?\nAnswer: Yes, commit")

    def test_enum_choice_is_sent_after_completion(self) -> None:
        self._load_events("ask-user-open-choice.jsonl")
        fake = CopilotAnswerFakeHerdr(self.events_path)
        code, out = self._answer(fake, "--index", "1")
        self.assertEqual(code, 0)
        self.assertEqual(
            (json.loads(out)["state"], json.loads(out)["result"]), ("answered", "ok")
        )
        self.assertEqual(fake.sent_keys(), [["pane", "send-keys", "w:p1", "esc"]])
        self.assertEqual(fake.prompts()[0][-1], "Approve commit?\nAnswer: Yes, commit")

    @pytest.mark.regression("copilot-answer-overrides-a-person-who-answered", "AssertionError: Tuples differ: (0, 'ok') != (5, 'answered_elsewhere')")
    def test_a_question_answered_by_a_person_gets_no_prompt(self) -> None:
        self._load_events("ask-user-open-choice.jsonl")
        fake = CopilotAnswerFakeHerdr(self.events_path, completion="ask-user-completed")
        code, out = self._answer(fake, "--index", "1")
        self.assertEqual(
            (code, json.loads(out)["state"], json.loads(out)["result"]),
            (5, "answered-elsewhere", "answered_elsewhere"),
        )
        self.assertEqual(fake.prompts(), [])

    def test_an_older_dismissed_question_counts_as_cancelled(self) -> None:
        self._load_events("ask-user-open-choice.jsonl")
        dismissed = {
            "type": "tool.execution_complete",
            "data": {
                "toolCallId": "ask_4cc9",
                "success": True,
                "toolTelemetry": {"properties": {"outcome": "dismissed"}},
            },
        }
        fake = CopilotAnswerFakeHerdr(self.events_path, completion=json.dumps(dismissed))
        code, _ = self._answer(fake, "--index", "1")
        self.assertEqual(code, 0)
        self.assertEqual(len(fake.prompts()), 1)

    @pytest.mark.regression("copilot-answer-reports-an-unrecorded-prompt-as-ok", "AssertionError: Tuples differ: (0, 'ok') != (5, 'submitted_unconfirmed')")
    def test_an_unrecorded_prompt_is_unconfirmed(self) -> None:
        self._load_events("ask-user-open-choice.jsonl")
        fake = CopilotAnswerFakeHerdr(self.events_path, records_prompt=False)
        code, out = self._answer(fake, "--index", "1")
        self.assertEqual(
            (code, json.loads(out)["state"], json.loads(out)["result"]),
            (5, "unconfirmed", "submitted_unconfirmed"),
        )

    @pytest.mark.regression(
        "copilot-answer-confirms-a-late-prompt-receipt",
        "AssertionError: Tuples differ: (5, 'unconfirmed', 'submitted_unconfirmed') != (0, 'answered', 'ok')",
    )
    def test_a_late_prompt_receipt_is_confirmed(self) -> None:
        self._load_events("ask-user-open-choice.jsonl")
        fake = CopilotAnswerFakeHerdr(self.events_path, records_prompt=False)
        polls: list[int] = []

        def late(_s: float) -> None:
            # Only receipt polls follow the prompt; settle polls predate it.
            if not fake.prompts():
                return
            polls.append(1)
            if len(polls) == 9:  # past 8 s: the shared budget misses it
                with self.events_path.open("a", encoding="utf-8") as handle:
                    handle.write(_copilot_user(fake.prompts()[0][-1]) + "\n")

        # No --settle-s: the real 5 s default is what the drill used.
        code, out = self._run_answer(
            ["answer", "atk-w1", "--expect-pane", "w:p1", "--index", "1"],
            fake,
            sleep=late,
        )
        payload = json.loads(out)
        self.assertEqual(
            (code, payload["state"], payload["result"]), (0, "answered", "ok")
        )
        self.assertEqual(payload["input_sent"], "submitted")
        self.assertFalse(any(call[:2] == ["pane", "read"] for call in fake.calls))
        self.assertEqual(len(fake.prompts()), 1)
        self.assertEqual(len(polls), 9)

    @pytest.mark.regression(
        "copilot-answer-tolerates-a-system-message-receipt",
        "AssertionError: Tuples differ: (5, 'unconfirmed', 'submitted_unconfirmed', 'submitted') != (0, 'answered', 'ok', 'submitted')",
    )
    def test_a_system_message_does_not_stop_a_late_receipt(self) -> None:
        self._load_events("ask-user-open-choice.jsonl")
        notice = json.dumps(
            {
                "type": "system.message",
                "data": {
                    "role": "system",
                    "content": "You are the GitHub Copilot CLI, a helpful assistant.",
                    "metadata": {},
                    "interactionId": "5cbdf7ca-412d-44b5-b1ab-7b87674dee3b",
                },
                "id": "ac5cf763-78bd-4bbc-994e-220a3c83a9f0",
                "timestamp": "2026-12-18T20:24:55.571Z",
                "parentId": "cf7a6062-4e75-4835-9c5b-70fe4bdea81d",
            }
        )
        argv = ["answer", "atk-w1", "--expect-pane", "w:p1", "--index", "1"]

        def region_writer(
            fake: CopilotAnswerFakeHerdr, *, system: bool
        ) -> Callable[[float], None]:
            polls: list[int] = []

            def write(_s: float) -> None:
                if not fake.prompts():  # settle polls predate the prompt
                    return
                polls.append(1)
                if len(polls) != 1:
                    return
                prompt = _copilot_user(fake.prompts()[0][-1])
                records = (
                    [_copilot_user("ok", kind="assistant.message"), notice, prompt]
                    if system
                    else [prompt, _copilot_user("unknown", kind="other.message")]
                )
                with self.events_path.open("a", encoding="utf-8") as handle:
                    handle.write(_copilot_event_log(*records))

            return write

        fake = CopilotAnswerFakeHerdr(self.events_path, records_prompt=False)
        code, out = self._run_answer(argv, fake, sleep=region_writer(fake, system=True))
        payload = json.loads(out)
        self.assertEqual(
            (code, payload["state"], payload["result"], payload["input_sent"]),
            (0, "answered", "ok", "submitted"),
        )
        self.assertIsInstance(payload["reason"], str)

        # Same region with an unknown content-bearing type after the user
        # message: the fail-closed refusal still wins. Fresh fake and fixture.
        self._load_events("ask-user-open-choice.jsonl")
        other = CopilotAnswerFakeHerdr(self.events_path, records_prompt=False)
        code, out = self._run_answer(
            argv, other, sleep=region_writer(other, system=False)
        )
        payload = json.loads(out)
        self.assertEqual(
            (code, payload["state"], payload["result"], payload["input_sent"]),
            (5, "unconfirmed", "submitted_unconfirmed", "submitted"),
        )
        self.assertIn("other.message", payload["reason"])

    def test_oneof_choice_is_sent_by_schema_value(self) -> None:
        self._load_events("ask-user-open-oneof.jsonl")
        fake = CopilotAnswerFakeHerdr(self.events_path)
        code, _ = self._answer(fake, "--option", "commit_yes")
        self.assertEqual(code, 0)
        self.assertTrue(fake.prompts()[0][-1].endswith("commit_yes)"))

    def test_open_text_question_uses_supplied_text(self) -> None:
        self._load_events("ask-user-open-text.jsonl")
        fake = CopilotAnswerFakeHerdr(self.events_path)
        code, _ = self._answer(fake, "--other", "--text", "Foreman review")
        self.assertEqual(code, 0)
        self.assertEqual(fake.prompts()[0][-1], "Foreman review")

    def test_completed_question_has_no_open_call(self) -> None:
        self._load_events("ask-user-completed.jsonl")
        fake = CopilotAnswerFakeHerdr(self.events_path)
        code, out = self._answer(fake, "--index", "1")
        self.assertEqual(code, 3)
        self.assertEqual(
            (json.loads(out)["state"], json.loads(out)["input_sent"]),
            ("worker-not-asking", "none"),
        )
        self.assertEqual(fake.sent_keys(), [])

    def test_untyped_oneof_schema_is_answered_by_schema_value(self) -> None:
        # Copilot models (mai-code-2-flash) omit the schema's top-level "type".
        self._load_events("ask-user-open-oneof-untyped.jsonl")
        fake = CopilotAnswerFakeHerdr(self.events_path)
        code, _ = self._answer(fake, "--option", "keep")
        self.assertEqual(code, 0)
        self.assertEqual(
            fake.prompts()[0][-1],
            "Spec disposition?\nAnswer: Keep the spec (schema value: keep)",
        )

    def test_untyped_boolean_schema_is_answered_yes(self) -> None:
        self._load_events("ask-user-open-boolean-untyped.jsonl")
        fake = CopilotAnswerFakeHerdr(self.events_path)
        code, _ = self._answer(fake, "--option", "Yes")
        self.assertEqual(code, 0)
        self.assertEqual(
            fake.prompts()[0][-1], "Approve commit?\nAnswer: Yes (schema value: true)"
        )

    def test_boolean_schema_index_two_is_no(self) -> None:
        self._load_events("ask-user-open-boolean-untyped.jsonl")
        fake = CopilotAnswerFakeHerdr(self.events_path)
        code, _ = self._answer(fake, "--index", "2")
        self.assertEqual(code, 0)
        self.assertEqual(
            fake.prompts()[0][-1], "Approve commit?\nAnswer: No (schema value: false)"
        )

    @pytest.mark.regression(
        "copilot-multi-field-schema-recovery",
        """AssertionError: '--other --text "<decision>"' not found in 'Copilot ask_user schema has no supported choice list'""",
    )
    def test_multi_field_schema_refuses_choice_with_recovery(self) -> None:
        self._load_events("ask-user-open-choice.jsonl")
        record = json.loads(self.events_path.read_text(encoding="utf-8"))
        record["data"]["arguments"]["requestedSchema"] = {
            "type": "object",
            "properties": {
                "commit": {"type": "boolean"},
                "recommended": {"type": "boolean", "default": True},
            },
        }
        self.events_path.write_text(json.dumps(record) + "\n", encoding="utf-8")
        fake = CopilotAnswerFakeHerdr(self.events_path)
        code, out = self._answer(fake, "--option", "Yes")
        self.assertEqual(code, 3)
        outcome = json.loads(out)
        self.assertEqual(
            (outcome["state"], outcome["input_sent"]),
            ("whole-decision-needed", "none"),
        )
        self.assertIn("--other --text", outcome["reason"])
        self.assertEqual(fake.sent_keys(), [])
        self.assertEqual(fake.prompts(), [])

        recovery_fake = CopilotAnswerFakeHerdr(self.events_path)
        decision = "Approve: commit=true; recommended=true"
        code, out = self._answer(recovery_fake, "--other", "--text", decision)
        self.assertEqual((code, json.loads(out)["state"]), (0, "answered"))
        self.assertEqual(
            recovery_fake.prompts(), [["agent", "prompt", "atk-w1", decision]]
        )

    def test_non_object_schema_type_is_refused_before_cancellation(self) -> None:
        self._load_events("ask-user-open-array-schema.jsonl")
        fake = CopilotAnswerFakeHerdr(self.events_path)
        code, out = self._answer(fake, "--index", "1")
        self.assertEqual(code, 3)
        self.assertEqual(
            (json.loads(out)["state"], json.loads(out)["input_sent"]),
            ("whole-decision-needed", "none"),
        )
        self.assertEqual(fake.sent_keys(), [])

    def test_unsupported_schema_is_refused_before_cancellation(self) -> None:
        self._load_events("ask-user-open-malformed-schema.jsonl")
        fake = CopilotAnswerFakeHerdr(self.events_path)
        code, out = self._answer(fake, "--index", "1")
        self.assertEqual(code, 3)
        self.assertEqual(
            (json.loads(out)["state"], json.loads(out)["input_sent"]),
            ("whole-decision-needed", "none"),
        )
        self.assertEqual(fake.sent_keys(), [])

    def test_completion_wait_timeout_does_not_prompt(self) -> None:
        self._load_events("ask-user-open-choice.jsonl")
        fake = CopilotAnswerFakeHerdr(self.events_path, record_cancel_completion=False)
        code, out = self._answer(fake, "--index", "1")
        self.assertEqual(code, 4)
        self.assertEqual(
            (json.loads(out)["state"], json.loads(out)["input_sent"]),
            ("after-input", "navigation"),
        )
        self.assertEqual(fake.prompts(), [])

    def test_status_wait_timeout_does_not_prompt(self) -> None:
        self._load_events("ask-user-open-choice.jsonl")
        fake = CopilotAnswerFakeHerdr(self.events_path, ready_after_cancel=False)
        code, out = self._answer(fake, "--index", "1")
        self.assertEqual(code, 4)
        self.assertEqual(
            (json.loads(out)["state"], json.loads(out)["input_sent"]),
            ("after-input", "navigation"),
        )
        self.assertEqual(fake.prompts(), [])

    @pytest.mark.regression(
        "copilot-working-status-allows-prompt", "AssertionError: 4 != 0"
    )
    def test_working_status_after_completion_allows_prompt(self) -> None:
        self._load_events("ask-user-open-choice.jsonl")
        fake = CopilotAnswerFakeHerdr(self.events_path, status_after_cancel="working")
        code, out = self._answer(fake, "--index", "1")
        self.assertEqual(code, 0)
        self.assertEqual(
            (json.loads(out)["state"], json.loads(out)["result"]), ("answered", "ok")
        )
        self.assertEqual(len(fake.prompts()), 1)

    def test_live_session_must_match_launch_record(self) -> None:
        self._load_events("ask-user-open-choice.jsonl")
        fake = CopilotAnswerFakeHerdr(
            self.events_path,
            session_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        )
        code, out = self._answer(fake, "--index", "1")
        self.assertEqual(code, 3)
        self.assertEqual(
            (json.loads(out)["state"], json.loads(out)["input_sent"]),
            ("record-unreadable", "none"),
        )
        self.assertEqual(fake.sent_keys(), [])

    def test_ledger_copilot_without_live_harness_is_record_unreadable(self) -> None:
        self._load_events("ask-user-open-choice.jsonl")
        fake = CopilotAnswerFakeHerdr(self.events_path, harness="")
        code, out = self._answer(fake, "--index", "1")
        outcome = json.loads(out)
        self.assertEqual(
            (code, outcome["state"], outcome["input_sent"]),
            (3, "record-unreadable", "none"),
        )
        self.assertEqual(fake.sent_keys(), [])
        self.assertEqual(fake.prompts(), [])
        # Positive control: the same worker with live Copilot metadata answers.
        control = CopilotAnswerFakeHerdr(self.events_path)
        code, out = self._answer(control, "--index", "1")
        self.assertEqual((code, json.loads(out)["state"]), (0, "answered"))
        self.assertEqual(len(control.prompts()), 1)

    def test_unmatched_option_and_out_of_range_index_are_answer_rejected(self) -> None:
        cases = (
            ("ask-user-open-choice.jsonl", ["Yes, commit", "No"]),
            ("ask-user-open-oneof.jsonl", ["Yes, commit", "No"]),
        )
        for fixture, labels in cases:
            self._load_events(fixture)
            for selection in (("--option", "no-such-choice"), ("--index", "9")):
                with self.subTest(fixture=fixture, selection=selection):
                    fake = CopilotAnswerFakeHerdr(self.events_path)
                    code, out = self._answer(fake, *selection)
                    outcome = json.loads(out)
                    self.assertEqual(
                        (code, outcome["state"], outcome["input_sent"]),
                        (3, "answer-rejected", "none"),
                    )
                    self.assertEqual(outcome["options"], labels)
                    self.assertEqual(fake.sent_keys(), [])
                    self.assertEqual(fake.prompts(), [])
        # Positive control: a valid option answers through the same path.
        self._load_events("ask-user-open-choice.jsonl")
        control = CopilotAnswerFakeHerdr(self.events_path)
        code, out = self._answer(control, "--option", "Yes, commit")
        self.assertEqual((code, json.loads(out)["state"]), (0, "answered"))
        self.assertEqual(len(control.prompts()), 1)

    def test_an_ambiguous_option_is_answer_rejected_with_the_labels(self) -> None:
        self._load_events("ask-user-ambiguous-oneof.jsonl")
        fake = CopilotAnswerFakeHerdr(self.events_path)
        code, out = self._answer(fake, "--option", "Proceed")
        outcome = json.loads(out)
        self.assertEqual(
            (code, outcome["state"], outcome["input_sent"]),
            (3, "answer-rejected", "none"),
        )
        self.assertEqual(outcome["options"], ["Go", "Proceed"])
        self.assertEqual(fake.sent_keys(), [])
        self.assertEqual(fake.prompts(), [])

    def test_corrupt_copilot_events_log_is_record_unreadable(self) -> None:
        self._load_events("ask-user-open-choice.jsonl")
        good = self.events_path.read_text(encoding="utf-8")
        self.events_path.write_bytes(b"\x0b" + good.encode("utf-8"))
        fake = CopilotAnswerFakeHerdr(self.events_path)
        code, out = self._answer(fake, "--index", "1")
        outcome = json.loads(out)
        self.assertEqual(
            (code, outcome["state"], outcome["input_sent"]),
            (3, "record-unreadable", "none"),
        )
        self.assertEqual(fake.sent_keys(), [])
        # Positive control: the same log answers once the padding is fixed.
        self.events_path.write_text(good, encoding="utf-8")
        control = CopilotAnswerFakeHerdr(self.events_path)
        code, out = self._answer(control, "--index", "1")
        self.assertEqual((code, json.loads(out)["state"]), (0, "answered"))

    @staticmethod
    def _ask_user_start(call_id: str, message: str) -> str:
        return json.dumps(
            {
                "type": "tool.execution_start",
                "toolCallId": call_id,
                "toolName": "ask_user",
                "arguments": {
                    "message": message,
                    "requestedSchema": {
                        "type": "object",
                        "properties": {"answer": {"type": "string"}},
                    },
                },
            }
        )

    @pytest.mark.regression(
        "copilot-ask-user-unterminated-tail",
        "AssertionError: 'ask_new' != 'ask_old'",
    )
    def test_ask_user_ignores_an_unterminated_tail_record(self) -> None:
        older = self._ask_user_start("ask_old", "Older question?")
        newer = self._ask_user_start("ask_new", "Newer question?")
        # A live appender's unterminated tail is not a record yet.
        self.events_path.write_text(older + "\n" + newer, encoding="utf-8")
        question = herdr_queue_runner._open_copilot_ask_user(self.events_path)
        self.assertIsNotNone(question)
        assert question is not None
        self.assertEqual(question.call_id, "ask_old")

    @pytest.mark.regression(
        "copilot-ask-user-unterminated-completion",
        "AssertionError: True is not false",
    )
    def test_ask_user_ignores_an_unterminated_tail_completion(self) -> None:
        start = self._ask_user_start("ask_old", "Older question?")
        completion = json.dumps(
            {"type": "tool.execution_complete", "toolCallId": "ask_old"}
        )
        self.events_path.write_text(start + "\n" + completion, encoding="utf-8")
        self.assertFalse(
            herdr_queue_runner._copilot_completion(self.events_path, "ask_old")
        )

    @pytest.mark.regression(
        "copilot-ask-user-non-json-padding",
        "AssertionError: _CopilotEventError not raised",
    )
    def test_ask_user_rejects_a_line_padded_with_non_json_whitespace(self) -> None:
        body = self._ask_user_start("ask_old", "Older question?").encode()
        self.events_path.write_bytes(b"\x0b" + body + b"\n")
        with self.assertRaises(herdr_queue_runner._CopilotEventError):
            herdr_queue_runner._open_copilot_ask_user(self.events_path)

    @pytest.mark.regression(
        "copilot-ask-user-deeply-nested-record",
        "RecursionError: Stack overflow (used 8152 kB) while decoding a JSON array from a unicode string",
    )
    @test_bootstrap.json_nesting_overflow()
    def test_ask_user_reports_a_deeply_nested_record_as_malformed(self) -> None:
        self.events_path.write_text(
            "[[]]\n", encoding="utf-8"
        )
        with self.assertRaises(herdr_queue_runner._CopilotEventError) as caught:
            herdr_queue_runner._open_copilot_ask_user(self.events_path)
        self.assertIn("malformed JSON", str(caught.exception))
        self.assertIsInstance(caught.exception.__cause__, RecursionError)


class HerdrEmptyStdoutTests(unittest.TestCase):
    """The real herdr() treats empty stdout + exit 0 on pane send-* as success."""

    def test_pane_send_keys_empty_stdout_is_success(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["herdr", "pane", "send-keys", "w:p1", "down"],
            returncode=0,
            stdout="",
            stderr="",
        )
        with mock.patch.object(herdr_queue_runner.subprocess, "run", return_value=completed):
            result = herdr_queue_runner.herdr(["pane", "send-keys", "w:p1", "down"])
        self.assertEqual(result, {"result": {}})

    def test_pane_send_text_empty_stdout_is_success(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["herdr", "pane", "send-text", "w:p1", "x"],
            returncode=0,
            stdout="",
            stderr="",
        )
        with mock.patch.object(herdr_queue_runner.subprocess, "run", return_value=completed):
            result = herdr_queue_runner.herdr(["pane", "send-text", "w:p1", "x"])
        self.assertEqual(result, {"result": {}})


class HandoffTests(unittest.TestCase):
    def setUp(self) -> None:
        # These launches are about the handoff record, not the worker gate:
        # stand in for the item lookup (the sandboxed store is empty) and
        # the gate itself.
        for target, kwargs in (
            ("resolve_backlog_item", {"side_effect": lambda slug, *_a, **_k: {"id": slug}}),
            ("worker_safety", {"return_value": (True, None)}),
        ):
            patcher = mock.patch.object(herdr_queue_runner, target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        path = herdr_queue_runner.launch_log_file()
        if path.exists():
            path.unlink()
        self.addCleanup(lambda: path.unlink(missing_ok=True))

    def run_main(self, argv: list[str]) -> tuple[int, str, str]:
        sys.argv = ["herdr_queue_runner.py", *argv]
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                herdr_queue_runner.main()
        except SystemExit as e:
            return int(e.code or 0), out.getvalue(), err.getvalue()
        return 0, out.getvalue(), err.getvalue()

    def test_handoff_rejects_codex_kind(self) -> None:
        code, _, err = self.run_main(
            ["launch", "--slug", "atk-example", "--kind", "codex", "--handoff"]
        )
        self.assertEqual(code, 2)
        self.assertIn("pi, agy or copilot only", err)
        self.assertIn("codex", err)

    def test_handoff_accepts_copilot_kind(self) -> None:
        """The ledger record this launch writes is what `handoff` reads back.

        The writer→reader link is asserted against the real writer, so a
        fixture cannot invent a record shape production never produces.
        """
        fake = _CallRecorder()

        def fake_launch(argv: list[str]) -> dict[str, object]:
            if argv[0] == "tab" and argv[1] == "create":
                fake.calls.append(list(argv))
                return {
                    "result": {
                        "root_pane": {"pane_id": "w:pN"},
                        "tab": {"tab_id": "w:tN"},
                    }
                }
            if argv[0] == "agent" and argv[1] == "start":
                fake.calls.append(list(argv))
                return {"result": {}}
            if argv[0] == "agent" and argv[1] == "prompt":
                fake.calls.append(list(argv))
                return {"result": {}}
            if argv[0] == "pane" and argv[1] == "read":
                prompts = [
                    c[3] for c in fake.calls if c[0] == "agent" and c[1] == "prompt"
                ]
                return {"result": {"text": "\n".join(prompts)}}
            return {"result": {}}

        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake_launch),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            # The launch prepares the item's worktree before starting copilot;
            # this sandbox has no backlog item to prepare.
            mock.patch.object(
                herdr_queue_runner,
                "prepare_worker_worktree",
                return_value="/tmp/copilot-item-worktree",
            ),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, err = self.run_main(
                [
                    "launch",
                    "--slug",
                    "atk-ex",
                    "--handoff",
                    "--kind",
                    "copilot",
                ]
            )
        self.assertEqual(code, 0, err)
        create = next(c for c in fake.calls if c[0] == "tab" and c[1] == "create")
        self.assertTrue(
            any(arg.startswith("PI_WORKER_CAPTURE_FILE=") for arg in create)
        )
        start = next(c for c in fake.calls if c[0] == "agent" and c[1] == "start")
        self.assertIn("--session-id", start)
        session_id = start[start.index("--session-id") + 1]
        # A real generated id, not merely the same wrong value in both places.
        parsed = UUID(session_id)
        self.assertEqual(parsed.version, 4, session_id)
        self.assertEqual(str(parsed), session_id, session_id)
        prompt = next(c for c in fake.calls if c[0] == "agent" and c[1] == "prompt")
        # The invariant: unchanged invocation first, prepared worktree path
        # last. The exact wording is pinned in
        # test_herdr_queue_runner.CopilotKindTests.
        self.assertTrue(prompt[3].startswith("/backlog-item --auto atk-ex --handoff"))
        self.assertTrue(
            prompt[3].endswith("Worktree: /tmp/copilot-item-worktree")
        )
        records = [
            json.loads(line)
            for line in herdr_queue_runner.launch_log_file().read_text().splitlines()
            if line.strip()
        ]
        self.assertEqual(records[-1]["kind"], "worker")
        self.assertEqual(records[-1]["worker_harness"], "copilot")
        self.assertEqual(records[-1]["worker_session"], session_id)

    def test_handoff_prompt_and_env(self) -> None:
        fake = _CallRecorder()

        def fake_launch(argv: list[str]) -> dict[str, object]:
            if argv[0] == "tab" and argv[1] == "create":
                fake.calls.append(list(argv))
                return {"result": {"root_pane": {"pane_id": "w:pN"}, "tab": {"tab_id": "w:tN"}}}
            if argv[0] == "agent" and argv[1] == "start":
                return {"result": {}}
            if argv[0] == "agent" and argv[1] == "prompt":
                fake.calls.append(list(argv))
                return {"result": {}}
            if argv[0] == "pane" and argv[1] == "read":
                prompts = [
                    c[3] for c in fake.calls if c[0] == "agent" and c[1] == "prompt"
                ]
                return {"result": {"text": "\n".join(prompts)}}
            return {"result": {}}

        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake_launch),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, _ = self.run_main(
                ["launch", "--slug", "atk-example", "--cwd", "/tmp", "--handoff"]
            )
        self.assertEqual(code, 0)
        create = next(c for c in fake.calls if c[0] == "tab" and c[1] == "create")
        self.assertIn("PI_AGENT_UNATTENDED=1", create)
        self.assertTrue(any(arg.startswith("PI_WORKER_CAPTURE_FILE=") for arg in create))
        prompt = next(c for c in fake.calls if c[0] == "agent" and c[1] == "prompt")
        self.assertEqual(prompt[3], "/backlog-item --auto atk-example --handoff")
        # A pi worker keeps its main-checkout launch: no worktree in the prompt.
        self.assertNotIn("Worktree:", prompt[3])

    def test_handoff_accepts_agy_kind(self) -> None:
        fake = _CallRecorder()
        agy_dir = Path.home() / ".gemini" / "antigravity-cli"
        agy_dir.mkdir(parents=True, exist_ok=True)
        history = agy_dir / "history.jsonl"
        history.write_bytes(b"")
        self.addCleanup(history.unlink, True)

        def fake_launch(argv: list[str]) -> dict[str, object]:
            if argv[0] == "tab" and argv[1] == "create":
                fake.calls.append(list(argv))
                return {
                    "result": {
                        "root_pane": {"pane_id": "w:pN"},
                        "tab": {"tab_id": "w:tN"},
                    }
                }
            if argv[0] == "agent" and argv[1] == "start":
                return {"result": {}}
            if argv[0] == "agent" and argv[1] == "prompt":
                fake.calls.append(list(argv))
                # agy records the submission itself; that record is what the
                # launch path confirms delivery from (never the pane echo).
                create = next(
                    c for c in fake.calls if c[0] == "tab" and c[1] == "create"
                )
                record = {
                    "display": argv[3],
                    "timestamp": 0,
                    "workspace": create[create.index("--cwd") + 1],
                }
                with history.open("ab") as handle:
                    handle.write(json.dumps(record).encode("utf-8") + b"\n")
                return {"result": {}}
            if argv[0] == "pane" and argv[1] == "read":
                prompts = [
                    c[3] for c in fake.calls if c[0] == "agent" and c[1] == "prompt"
                ]
                return {"result": {"text": "\n".join(prompts)}}
            return {"result": {}}

        # Every test shares one sandbox HOME, and other suites read this file.
        self.addCleanup((agy_dir / "antigravity-oauth-token").unlink, True)
        (agy_dir / "antigravity-oauth-token").write_text(
            json.dumps(
                {
                    "token": {
                        "access_token": "fake-access",
                        "refresh_token": "fake-refresh",
                    }
                }
            ),
            encoding="utf-8",
        )

        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake_launch),
            mock.patch.object(
                herdr_queue_runner.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["agy", "usage"], 0, "", ""),
            ),
            mock.patch.object(
                herdr_queue_runner, "prepare_worker_worktree", return_value="/tmp/item"
            ),
            mock.patch.object(herdr_queue_runner.agy_workspace_trust, "prune_trusted"),
            mock.patch.object(herdr_queue_runner.agy_workspace_trust, "ensure_trusted"),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, _ = self.run_main(
                ["launch", "--slug", "atk-example", "--kind", "agy", "--handoff"]
            )
        self.assertEqual(code, 0)
        create = next(c for c in fake.calls if c[0] == "tab" and c[1] == "create")
        self.assertTrue(
            any(arg.startswith("PI_WORKER_CAPTURE_FILE=") for arg in create)
        )
        prompt = next(c for c in fake.calls if c[0] == "agent" and c[1] == "prompt")
        self.assertEqual(prompt[3], "/backlog-item --auto atk-example --handoff")
        # An agy worker resolves the worktree for its tab, not its prompt.
        self.assertNotIn("Worktree:", prompt[3])

    def test_handoff_without_flag_omits_capture_env(self) -> None:
        argv = herdr_queue_runner.build_tab_argv(cwd="/tmp", label="x", kind="pi")
        self.assertNotIn("PI_WORKER_CAPTURE_FILE", " ".join(argv))

    def test_worker_prompt_handoff(self) -> None:
        self.assertEqual(
            herdr_queue_runner.worker_prompt("atk-example", handoff=True),
            "/backlog-item --auto atk-example --handoff",
        )
        self.assertEqual(
            herdr_queue_runner.worker_prompt("atk-example"),
            "/backlog-item --auto atk-example",
        )


HANDOFF_LINE = (
    "FOREMAN-HANDOFF slug=atk-example branch=atk-example commit=abc123 "
    "worktree=/tmp/wt untracked=0"
)
# What the worker's own prompt contains verbatim, so a prompt echoed into any
# record is a decoy a naive reader would match.
HANDOFF_TEMPLATE_LINE = (
    "FOREMAN-HANDOFF slug=<slug> branch=<branch> commit=<sha> "
    "worktree=<path> untracked=<n>"
)


def _message(
    role: str, *blocks: dict[str, object], **extra: object
) -> dict[str, object]:
    body: dict[str, object] = {"role": role, "content": list(blocks)}
    body.update(extra)
    return {"type": "message", "id": "msg-1", "message": body}


def _text_block(text: str) -> dict[str, object]:
    return {"type": "text", "text": text}


def _pi_session(value: Path) -> dict[str, object]:
    return {"agent": "pi", "kind": "path", "value": str(value)}


def _write_session(path: Path, *records: dict[str, object]) -> None:
    path.write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
    )


class HandoffSubcommandFakeHerdr:
    """Fake herdr for `handoff`: one scripted `agent get` and a pane read."""

    def __init__(
        self,
        *,
        pane: str = "w:p1",
        session: object | None = None,
        status: str = "idle",
        pane_text: str = "",
        agent: str | None = None,
    ) -> None:
        self.pane = pane
        self.session = session
        self.status = status
        self.pane_text = pane_text
        self.agent = agent
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> dict[str, object]:
        self.calls.append(list(argv))
        if argv[0] == "agent" and argv[1] == "get":
            agent: dict[str, object] = {
                "agent_status": self.status,
                "pane_id": self.pane,
            }
            if self.agent is not None:
                agent["agent"] = self.agent
            if self.session is not None:
                agent["agent_session"] = self.session
            return {"result": {"agent": agent}}
        if argv[0] == "pane" and argv[1] == "read":
            return {"result": {"text": self.pane_text}}
        raise AssertionError(f"unexpected herdr call: {argv!r}")


class HandoffGitStub:
    """Stand-in for cli_common.run_git: commit resolve then HEAD probes."""

    def __init__(
        self,
        head: str | None = None,
        *,
        commits: dict[str, str | list[str]] | None = None,
        fail_head: bool = False,
        fail_commit: bool = False,
    ) -> None:
        self.head = head if head is not None else _head_sha("abc123")
        self.commits = {k.lower(): v for k, v in (commits or {}).items()}
        self.fail_head = fail_head
        self.fail_commit = fail_commit
        self.calls: list[tuple[list[str], str | None]] = []

    @staticmethod
    def _ok(args: list[str], stdout: str) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(["git", *args], 0, stdout + "\n", "")

    @staticmethod
    def _fail(args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: bad revision")

    def __call__(
        self, args: list[str], *, cwd: object = None, timeout: object = None, **_: object
    ) -> subprocess.CompletedProcess[str]:
        args = list(args)
        self.calls.append((args, str(cwd) if cwd is not None else None))
        if len(args) != 3 or args[:2] != ["rev-parse", "--verify"]:
            raise AssertionError(f"unexpected git call: {args!r}")
        target = args[2]
        if target == "HEAD":
            if self.fail_head or not self.head:
                return self._fail(args)
            return self._ok(args, self.head)
        if not target.endswith("^{commit}"):
            raise AssertionError(f"unexpected rev-parse target: {target!r}")
        token = target[: -len("^{commit}")].lower()
        if self.fail_commit:
            return self._fail(args)
        resolved = self.commits.get(token)
        if resolved is None and self.head.lower().startswith(token):
            resolved = self.head
        if resolved is None or isinstance(resolved, list):
            return self._fail(args)
        return self._ok(args, resolved)


def _head_sha(token: str) -> str:
    return token.lower().ljust(40, "0")


class HandoffSubcommandTests(unittest.TestCase):
    """`handoff` reads a worker's FOREMAN-HANDOFF line from its pi session log.

    The pane's visible snapshot can sit above the line (the 2026-11-20
    incident), so the session log is the primary source and the pane read is
    the fallback.
    """

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self._drop_launch_log()
        self.git = HandoffGitStub()

    def _drop_launch_log(self) -> None:
        path = herdr_queue_runner.launch_log_file()
        if path.exists():
            path.unlink()
        self.addCleanup(lambda: path.unlink(missing_ok=True))

    def session_file(
        self, *records: dict[str, object], name: str = "session.jsonl"
    ) -> Path:
        path = self.dir / name
        _write_session(path, *records)
        return path

    def run_handoff(
        self, argv: list[str], fake: Callable
    ) -> tuple[int, str, str]:
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.cli_common, "run_git", self.git),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            sys.argv = ["herdr_queue_runner.py", *argv]
            out, err = io.StringIO(), io.StringIO()
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    herdr_queue_runner.main()
            except SystemExit as e:
                return int(e.code or 0), out.getvalue(), err.getvalue()
            return 0, out.getvalue(), err.getvalue()

    def _argv(self, *extra: str) -> list[str]:
        return ["handoff", "atk-w1", "--expect-pane", "w:p1", *extra]
    @pytest.mark.regression(
        "handoff-reads-session-when-pane-is-blind",
        "AssertionError: 2 != 0",
    )
    def test_reads_the_line_from_the_session_when_the_pane_is_blind(self) -> None:
        session = self.session_file(
            _message("user", _text_block("go")),
            _message("assistant", _text_block(HANDOFF_LINE)),
        )
        fake = HandoffSubcommandFakeHerdr(
            session=_pi_session(session), pane_text="Jump to latest message"
        )
        code, out, err = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 0, err)
        self.assertEqual(
            json.loads(out), {"state": "line-found", "line": HANDOFF_LINE, "source": "session"}
        )
    @pytest.mark.regression(
        "handoff-falls-back-to-the-pane",
        "AssertionError: 2 != 0",
    )
    def test_falls_back_to_the_pane_when_the_session_has_no_line(self) -> None:
        session = self.session_file(_message("assistant", _text_block("done")))
        fake = HandoffSubcommandFakeHerdr(
            session=_pi_session(session), pane_text=f"\n{HANDOFF_LINE}\n"
        )
        code, out, err = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": HANDOFF_LINE, "source": "pane"})
    @pytest.mark.regression(
        "handoff-exits-3-when-neither-source-has-it",
        "AssertionError: 2 != 3",
    )
    def test_exits_3_when_neither_source_has_the_line(self) -> None:
        session = self.session_file(_message("assistant", _text_block("done")))
        fake = HandoffSubcommandFakeHerdr(
            session=_pi_session(session), pane_text="all quiet"
        )
        code, out, err = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 3, err)
        payload = json.loads(out)
        self.assertEqual(payload["state"], "no-line")
        self.assertEqual(payload["result"], "needs_manual")
        self.assertEqual(payload["input_sent"], "none")
    @pytest.mark.regression(
        "handoff-ignores-prompt-echo-decoys",
        "AssertionError: 2 != 0",
    )
    def test_ignores_prompt_echoes_and_thinking_blocks(self) -> None:
        session = self.session_file(
            {
                "type": "session",
                "id": "s-1",
                "cwd": "/tmp",
            },
            _message("system", _text_block(HANDOFF_TEMPLATE_LINE)),
            _message("user", _text_block(HANDOFF_TEMPLATE_LINE)),
            _message("assistant", _text_block(f"done\n{HANDOFF_LINE}\n")),
            # Decoys AFTER the real line: a reader that simply took the last
            # line of the raw file would return one of these instead, so this
            # is what makes the role/record/block filters load-bearing.
            _message(
                "assistant",
                {"type": "thinking", "thinking": HANDOFF_TEMPLATE_LINE},
            ),
            {
                "type": "compaction",
                "id": "c-1",
                "summary": HANDOFF_TEMPLATE_LINE,
            },
            _message("user", _text_block(HANDOFF_TEMPLATE_LINE)),
        )
        fake = HandoffSubcommandFakeHerdr(session=_pi_session(session))
        code, out, err = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 0, err)
        self.assertEqual(
            json.loads(out), {"state": "line-found", "line": HANDOFF_LINE, "source": "session"}
        )

    @pytest.mark.regression(
        "handoff-refuses-a-damaged-session-log-line",
        "AssertionError: 0 != 2",
    )
    def test_a_damaged_log_line_refuses_but_an_unterminated_tail_is_left_out(self) -> None:
        damaged = self.session_file(
            _message("assistant", _text_block(HANDOFF_LINE)), name="damaged.jsonl"
        )
        with damaged.open("a", encoding="utf-8") as handle:
            handle.write("{not json\n")
            handle.write(json.dumps(_message("assistant", _text_block("later"))) + "\n")
        fake = HandoffSubcommandFakeHerdr(
            session=_pi_session(damaged), pane_text=HANDOFF_LINE
        )
        code, out, err = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("pi session", err)
        self.assertEqual([c for c in fake.calls if c[0] == "pane"], [])
        torn = self.session_file(
            _message("assistant", _text_block(HANDOFF_LINE)), name="torn.jsonl"
        )
        newer = _handoff_line(commit="def456")
        with torn.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_message("assistant", _text_block(newer))))
        code, out, err = self.run_handoff(
            self._argv(),
            HandoffSubcommandFakeHerdr(session=_pi_session(torn), pane_text=""),
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            json.loads(out),
            {"state": "line-found", "line": HANDOFF_LINE, "source": "session"},
        )

    @pytest.mark.regression(
        "handoff-uses-the-launch-ledger-fallback",
        "AssertionError: 2 != 0",
    )
    def test_uses_the_launch_ledger_when_agent_get_has_no_session(self) -> None:
        session = self.session_file(_message("assistant", _text_block(HANDOFF_LINE)))
        herdr_queue_runner._append_launch_record(
            kind="worker",
            slug="atk-example",
            model=None,
            agent="atk-w1",
            pane="w:p1",
            tab="w:t1",
            worker_session=str(session),
        )
        fake = HandoffSubcommandFakeHerdr(pane_text="")
        code, out, err = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 0, err)
        self.assertEqual(
            json.loads(out), {"state": "line-found", "line": HANDOFF_LINE, "source": "session"}
        )
    @pytest.mark.regression(
        "handoff-refuses-a-pane-mismatch",
        "AssertionError: 2 != 3",
    )
    def test_refuses_a_pane_mismatch(self) -> None:
        session = self.session_file(_message("assistant", _text_block(HANDOFF_LINE)))
        fake = HandoffSubcommandFakeHerdr(pane="w:p9", session=_pi_session(session))
        code, out, _ = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 3)
        payload = json.loads(out)
        self.assertEqual(payload["state"], "wrong-worker")
        self.assertIn("pane", payload["reason"])
        self.assertFalse([c for c in fake.calls if c[0] == "pane"])

    @pytest.mark.regression(
        "handoff-matching-line-checks-commit-then-head",
        "AssertionError: [] != [([...], '/tmp/wt'), ...]",
    )
    def test_matching_line_probes_commit_then_head(self) -> None:
        session = self.session_file(_message("assistant", _text_block(HANDOFF_LINE)))
        fake = HandoffSubcommandFakeHerdr(session=_pi_session(session))
        code, out, err = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 0, err)
        self.assertEqual(
            json.loads(out),
            {"state": "line-found", "line": HANDOFF_LINE, "source": "session"},
        )
        self.assertEqual(
            self.git.calls,
            [
                (["rev-parse", "--verify", "abc123^{commit}"], "/tmp/wt"),
                (["rev-parse", "--verify", "HEAD"], "/tmp/wt"),
            ],
        )

    @pytest.mark.regression(
        "handoff-stale-line-reports-both-commits",
        "AssertionError: 0 != 3",
    )
    def test_stale_line_reports_line_commit_and_worktree_head(self) -> None:
        session = self.session_file(_message("assistant", _text_block(HANDOFF_LINE)))
        self.git.head = _head_sha("def456")
        self.git.commits = {"abc123": _head_sha("abc123")}
        fake = HandoffSubcommandFakeHerdr(session=_pi_session(session))
        code, out, err = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 3, err)
        payload = json.loads(out)
        self.assertEqual(payload["state"], "stale-line")
        self.assertEqual(payload["line"], HANDOFF_LINE)
        self.assertEqual(payload["source"], "session")
        self.assertEqual(payload["commit"], "abc123")
        self.assertEqual(payload["head"], _head_sha("def456"))
        self.assertEqual(payload["result"], "needs_manual")
        self.assertEqual(payload["input_sent"], "none")
        self.assertIn("HEAD", payload["reason"])

    @pytest.mark.regression(
        "handoff-missing-worktree-fails-closed",
        "AssertionError: 0 != 3",
    )
    def test_missing_worktree_reports_stale_line_with_null_head(self) -> None:
        session = self.session_file(_message("assistant", _text_block(HANDOFF_LINE)))
        self.git.fail_commit = True
        self.git.fail_head = True
        fake = HandoffSubcommandFakeHerdr(session=_pi_session(session))
        code, out, err = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 3, err)
        payload = json.loads(out)
        self.assertEqual(payload["state"], "stale-line")
        self.assertIsNone(payload["head"])
        self.assertEqual(payload["commit"], "abc123")
        self.assertEqual(payload["result"], "needs_manual")

    def test_symbolic_and_placeholder_commits_fail_before_git(self) -> None:
        for token in ("HEAD", "main", "<sha>"):
            with self.subTest(token=token):
                self.git.calls.clear()
                line = HANDOFF_LINE.replace("commit=abc123", f"commit={token}")
                session = self.session_file(
                    _message("assistant", _text_block(line)),
                    name=f"{token}.jsonl",
                )
                fake = HandoffSubcommandFakeHerdr(session=_pi_session(session))
                code, out, _ = self.run_handoff(self._argv(), fake)
                self.assertEqual(code, 3)
                self.assertEqual(json.loads(out)["state"], "stale-line")
                self.assertEqual(self.git.calls, [])

    def test_relative_worktree_fails_before_git(self) -> None:
        line = HANDOFF_LINE.replace("worktree=/tmp/wt", "worktree=wt")
        session = self.session_file(_message("assistant", _text_block(line)))
        fake = HandoffSubcommandFakeHerdr(session=_pi_session(session))
        code, out, _ = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out)["state"], "stale-line")
        self.assertEqual(self.git.calls, [])

    def test_ref_shadow_abbreviation_not_matching_resolved_sha_is_stale(self) -> None:
        session = self.session_file(_message("assistant", _text_block(HANDOFF_LINE)))
        self.git.head = _head_sha("def456")
        self.git.commits = {"abc123": _head_sha("def456")}
        fake = HandoffSubcommandFakeHerdr(session=_pi_session(session))
        code, out, _ = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 3)
        payload = json.loads(out)
        self.assertEqual(payload["state"], "stale-line")
        self.assertEqual(payload["commit"], "abc123")
        self.assertEqual(payload["head"], _head_sha("def456"))

    def test_unknown_commit_still_reports_worktree_head(self) -> None:
        session = self.session_file(_message("assistant", _text_block(HANDOFF_LINE)))
        self.git.fail_commit = True
        self.git.head = _head_sha("def456")
        fake = HandoffSubcommandFakeHerdr(session=_pi_session(session))
        code, out, _ = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 3)
        payload = json.loads(out)
        self.assertEqual(payload["state"], "stale-line")
        self.assertEqual(payload["commit"], "abc123")
        self.assertEqual(payload["head"], _head_sha("def456"))

    def test_worktree_path_with_embedded_untracked_marker_uses_final_field(self) -> None:
        line = HANDOFF_LINE.replace(
            "worktree=/tmp/wt untracked=0",
            "worktree=/tmp/wt untracked=fake untracked=0",
        )
        session = self.session_file(_message("assistant", _text_block(line)))
        fake = HandoffSubcommandFakeHerdr(session=_pi_session(session))
        code, out, err = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["state"], "line-found")
        self.assertEqual(self.git.calls[0][1], "/tmp/wt untracked=fake")

    def test_wrapped_pane_line_without_trailing_untracked_still_checks(self) -> None:
        session = self.session_file(_message("assistant", _text_block("done")))
        wrapped = HANDOFF_LINE.replace(" untracked=0", "")
        fake = HandoffSubcommandFakeHerdr(
            session=_pi_session(session), pane_text=wrapped
        )
        code, out, err = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 0, err)
        self.assertEqual(
            json.loads(out),
            {"state": "line-found", "line": wrapped, "source": "pane"},
        )
        self.assertEqual(len(self.git.calls), 2)

    def test_pane_sourced_stale_line_is_refused(self) -> None:
        session = self.session_file(_message("assistant", _text_block("done")))
        self.git.head = _head_sha("def456")
        self.git.commits = {"abc123": _head_sha("abc123")}
        fake = HandoffSubcommandFakeHerdr(
            session=_pi_session(session), pane_text=HANDOFF_LINE
        )
        code, out, _ = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 3)
        payload = json.loads(out)
        self.assertEqual(payload["state"], "stale-line")
        self.assertEqual(payload["source"], "pane")

    def test_ambiguous_abbreviation_fails_closed(self) -> None:
        session = self.session_file(_message("assistant", _text_block(HANDOFF_LINE)))
        self.git.commits = {
            "abc123": [_head_sha("abc123"), _head_sha("def456")]
        }
        fake = HandoffSubcommandFakeHerdr(session=_pi_session(session))
        code, out, _ = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out)["state"], "stale-line")

    def test_commit_token_inside_worktree_path_is_not_parsed(self) -> None:
        line = (
            "FOREMAN-HANDOFF slug=atk-example branch=atk-example "
            "worktree=/tmp/wt commit=abc123 untracked=0"
        )
        session = self.session_file(_message("assistant", _text_block(line)))
        fake = HandoffSubcommandFakeHerdr(session=_pi_session(session))
        code, out, _ = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 3)
        self.assertIsNone(json.loads(out)["commit"])
        self.assertEqual(self.git.calls, [])

    def test_git_environment_override_fails_before_git(self) -> None:
        session = self.session_file(_message("assistant", _text_block(HANDOFF_LINE)))
        fake = HandoffSubcommandFakeHerdr(session=_pi_session(session))
        with mock.patch.dict(os.environ, {"GIT_DIR": "/elsewhere/.git"}):
            code, out, _ = self.run_handoff(self._argv(), fake)
        self.assertEqual(code, 3)
        payload = json.loads(out)
        self.assertEqual(payload["state"], "stale-line")
        self.assertIsNone(payload["head"])
        self.assertEqual(self.git.calls, [])


COPILOT_SESSION_ID = "11111111-2222-4333-8444-555555555555"


class CopilotLifecycleTests(unittest.TestCase):
    def test_replay_uses_the_current_launch_on_a_reused_pane(self) -> None:
        """Drive the same launch ledger through watch, answer and handoff."""
        tmp_path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            mock.patch.dict(
                os.environ,
                {
                    "HOME": str(tmp_path),
                    "AGENT_TOOLKIT_HOME": str(tmp_path / "toolkit"),
                    "HERDR_ENV": "1",
                },
            )
        )
        self.enterContext(
            mock.patch.object(
                herdr_queue_runner,
                "resolve_backlog_item",
                return_value={"id": "atk-example"},
            )
        )
        self.enterContext(
            mock.patch(
                "work_tracker_impl.item_target_repo", return_value=("example", None)
            )
        )
        self.enterContext(
            mock.patch.object(
                herdr_queue_runner, "prepare_worker_worktree", return_value="/tmp/wt"
            )
        )
        self.enterContext(
            mock.patch.object(
                herdr_queue_runner.cli_common, "run_git", HandoffGitStub()
            )
        )

        workers: list[CopilotAnswerFakeHerdr] = []

        def herdr(argv: list[str]) -> dict[str, object]:
            if argv[:2] == ["tab", "create"]:
                return {
                    "result": {
                        "root_pane": {"pane_id": "w:p1"},
                        "tab": {"tab_id": "w:t1"},
                    }
                }
            if argv[:2] == ["agent", "start"]:
                session = argv[argv.index("--session-id") + 1]
                events = (
                    tmp_path / ".copilot" / "session-state" / session / "events.jsonl"
                )
                events.parent.mkdir(parents=True)
                events.write_bytes(
                    (COPILOT_EVENTS_DIR / "ask-user-open-choice.jsonl").read_bytes()
                )
                workers.append(
                    CopilotAnswerFakeHerdr(
                        events, session_id=session, records_prompt=False
                    )
                )
                return {"result": {}}
            worker = workers[-1]
            if argv[:2] == ["agent", "list"]:
                agent = worker(["agent", "get"])["result"]["agent"]
                return {
                    "result": {
                        "agents": [
                            {
                                **agent,
                                "name": "atk-example",
                                "state_change_seq": len(workers),
                            }
                        ]
                    }
                }
            return worker(argv)

        def run(*argv: str) -> tuple[int, dict[str, object]]:
            output = io.StringIO()
            with (
                mock.patch.object(sys, "argv", ["herdr_queue_runner.py", *argv]),
                redirect_stdout(output),
            ):
                try:
                    herdr_queue_runner.main()
                except SystemExit as exc:
                    return int(exc.code or 0), json.loads(output.getvalue() or "{}")
            return 0, json.loads(output.getvalue())

        self.enterContext(mock.patch.object(herdr_queue_runner, "herdr", herdr))
        for _ in range(2):
            code, launch = run(
                "launch", "--slug", "atk-example", "--kind", "copilot", "--handoff"
            )
            assert code == 0
            assert launch["session_id"] == workers[-1].session_id
        previous, current = workers
        assert previous.session_id != current.session_id

        polls = 0
        elapsed = 0.0

        def advance_clock(seconds: float) -> None:
            nonlocal elapsed, polls
            elapsed += seconds
            prompts = current.prompts()
            if len(prompts) < 2:  # The only prompt so far launched the worker.
                return
            polls += 1
            # Give the old launch the same receipt before the live one writes it.
            if polls in (1, 3):
                recipient = previous if polls == 1 else current
                with recipient.events_path.open("a", encoding="utf-8") as handle:
                    handle.write(_copilot_event_log(_copilot_user(prompts[-1][3])))

        with (
            mock.patch.object(herdr_queue_runner.time, "sleep", advance_clock),
            mock.patch.object(herdr_queue_runner.time, "monotonic", lambda: elapsed),
            mock.patch.object(
                herdr_queue_runner.time, "time", lambda: 1_800_000_000 + elapsed
            ),
        ):
            code, watch = run(
                "watch",
                "atk-example",
                "--state",
                str(tmp_path / "watch.json"),
                "--timeout-s",
                "1",
            )
            assert code == 0
            assert watch["attention"] == {
                "atk-example": {"status": "blocked", "seq": 2}
            }
            code, answer = run(
                "answer", "atk-example", "--expect-pane", "w:p1", "--index", "1"
            )
        assert (code, answer["state"], answer["input_sent"]) == (
            0,
            "answered",
            "submitted",
        )
        assert (polls, len(current.prompts())) == (3, 2)

        ledger = herdr_queue_runner.launch_log_file().read_text(encoding="utf-8")
        records = [json.loads(line) for line in ledger.splitlines()]
        assert [
            (row["slug"], row["pane"], row["worker_session"]) for row in records
        ] == [
            ("atk-example", "w:p1", previous.session_id),
            ("atk-example", "w:p1", current.session_id),
        ]

        # The old handoff must be ignored even when its SHA still matches HEAD.
        handoff = _copilot_event_log(
            json.dumps(
                {
                    "type": "assistant.message",
                    "data": {"content": HANDOFF_LINE},
                }
            )
        )
        with previous.events_path.open("a", encoding="utf-8") as handle:
            handle.write(handoff)
        args = ("handoff", "atk-example", "--expect-pane", "w:p1")
        code, missing = run(*args)
        assert (code, missing["state"]) == (3, "no-line")

        with current.events_path.open("a", encoding="utf-8") as handle:
            handle.write(handoff)
        code, found = run(*args)
        assert code == 0
        assert found == {
            "state": "line-found",
            "line": HANDOFF_LINE,
            "source": "session",
        }


def _handoff_line(*, slug: str = "atk-example", commit: str = "abc123") -> str:
    return (
        f"FOREMAN-HANDOFF slug={slug} branch={slug} commit={commit} "
        "worktree=/tmp/wt untracked=0"
    )


class CopilotHandoffTests(unittest.TestCase):
    """`handoff` reads a Copilot worker's line from its per-session transcript.

    Copilot records `{"type": "assistant.message", "data": {"content": ...}}`
    into `~/.copilot/session-state/<session-id>/events.jsonl`, and the launch
    assigns that id; the pane stays the fallback. Tests run under the sandbox
    HOME, and the ledger is written as JSON lines directly here: this class
    covers the *reader*, while `HandoffTests` asserts the shape the real writer
    produces.
    """

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        path = herdr_queue_runner.launch_log_file()
        if path.exists():
            path.unlink()
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        self.git = HandoffGitStub()

    def events_file(self, *records: dict[str, object]) -> Path:
        return self.raw_events(
            ("\n".join(json.dumps(r) for r in records) + "\n").encode()
        )

    def append_ledger(
        self,
        *,
        slug: str | None = "atk-example",
        session: str | None = COPILOT_SESSION_ID,
        harness: str | None = "copilot",
        pane: str = "w:p1",
    ) -> None:
        record: dict[str, object] = {
            "ts": "2026-12-05T00:00:00+00:00",
            "kind": "worker",
            "slug": slug,
            "agent": "atk-w1",
            "pane": pane,
            "tab": "w:t1",
            "worker_session": session,
        }
        if harness is not None:
            record["worker_harness"] = harness
        path = herdr_queue_runner.launch_log_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

    def raw_events(self, body: bytes) -> Path:
        """Write an exact events.jsonl body (no framing added)."""
        path = (
            Path.home()
            / ".copilot"
            / "session-state"
            / COPILOT_SESSION_ID
            / "events.jsonl"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        return path

    def run_handoff(self, fake: Callable) -> tuple[int, str, str]:
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.cli_common, "run_git", self.git),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            sys.argv = [
                "herdr_queue_runner.py",
                "handoff",
                "atk-w1",
                "--expect-pane",
                "w:p1",
            ]
            out, err = io.StringIO(), io.StringIO()
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    herdr_queue_runner.main()
            except SystemExit as e:
                return int(e.code or 0), out.getvalue(), err.getvalue()
            return 0, out.getvalue(), err.getvalue()

    def test_reads_the_line_from_the_copilot_transcript(self) -> None:
        self.events_file(
            {"type": "session.start", "data": {"sessionId": COPILOT_SESSION_ID}},
            {"type": "assistant.message", "data": {"content": HANDOFF_LINE}},
        )
        self.append_ledger()
        code, out, err = self.run_handoff(
            HandoffSubcommandFakeHerdr(pane_text="Jump to latest message")
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": HANDOFF_LINE, "source": "session"})

    def test_ignores_a_user_message_echo_after_the_real_line(self) -> None:
        decoy = _handoff_line(commit="deadb")
        self.events_file(
            {"type": "user.message", "data": {"content": HANDOFF_TEMPLATE_LINE}},
            {"type": "assistant.message", "data": {"content": HANDOFF_LINE}},
            # Later, and shaped like the real thing: only the record-type
            # filter keeps this from winning.
            {"type": "user.message", "data": {"content": decoy}},
            {
                "type": "tool.execution_start",
                "data": {"arguments": {"command": decoy}},
            },
        )
        self.append_ledger()
        code, out, err = self.run_handoff(HandoffSubcommandFakeHerdr(pane_text=""))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": HANDOFF_LINE, "source": "session"})

    def test_last_assistant_marker_wins(self) -> None:
        later = _handoff_line(commit="def456")
        self.git.head = _head_sha("def456")
        self.events_file(
            {"type": "assistant.message", "data": {"content": HANDOFF_LINE}},
            {"type": "assistant.message", "data": {"content": f"done\n{later}"}},
        )
        self.append_ledger()
        code, out, err = self.run_handoff(HandoffSubcommandFakeHerdr(pane_text=""))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": later, "source": "session"})

    def test_malformed_trailing_records_do_not_hide_handoff_line(self) -> None:
        path = self.events_file(
            {"type": "assistant.message", "data": {"content": HANDOFF_LINE}}
        )
        with path.open("a", encoding="utf-8") as handle:
            handle.write('{"type":"assistant.message"\n[]\n')
        self.append_ledger()
        code, out, err = self.run_handoff(HandoffSubcommandFakeHerdr(pane_text=""))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": HANDOFF_LINE, "source": "session"})

    def test_falls_back_to_the_pane_then_to_needs_manual(self) -> None:
        """Each half is the other's positive control, so all three run here.

        This is not a regression test (the fallback halves cannot fail before
        the change): its first step proves the transcript path works, which is
        what makes the later steps mean "fell back" rather than "never read".
        """
        self.events_file(
            {"type": "assistant.message", "data": {"content": HANDOFF_LINE}}
        )
        self.append_ledger()
        code, out, err = self.run_handoff(HandoffSubcommandFakeHerdr(pane_text=""))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": HANDOFF_LINE, "source": "session"})

        self.events_file(
            {"type": "assistant.message", "data": {"content": "still working"}}
        )
        code, out, err = self.run_handoff(
            HandoffSubcommandFakeHerdr(pane_text=f"\n{HANDOFF_LINE}\n")
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": HANDOFF_LINE, "source": "pane"})

        code, out, err = self.run_handoff(HandoffSubcommandFakeHerdr(pane_text="quiet"))
        self.assertEqual(code, 3, err)
        payload = json.loads(out)
        self.assertEqual(
            (payload["state"], payload["result"]), ("no-line", "needs_manual")
        )
        self.assertIn("session record", payload["reason"])

    def test_ignores_a_previous_launch_on_a_reused_pane(self) -> None:
        """The Copilot branch reads only the pane's newest ledger row.

        Step 1 is the positive control (that row is the Copilot launch, so its
        transcript answers); step 2 makes a pi row the newest one, and the
        older Copilot transcript must not answer for it.
        """
        self.events_file(
            {"type": "assistant.message", "data": {"content": HANDOFF_LINE}}
        )
        self.append_ledger()
        code, out, err = self.run_handoff(HandoffSubcommandFakeHerdr(pane_text=""))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": HANDOFF_LINE, "source": "session"})

        self.append_ledger(session=None, harness="pi")
        code, out, err = self.run_handoff(HandoffSubcommandFakeHerdr(pane_text=""))
        self.assertEqual(code, 3, err)
        self.assertEqual(
            (json.loads(out)["state"], json.loads(out)["result"]),
            ("no-line", "needs_manual"),
        )

    def test_row_written_before_the_harness_field_still_resolves(self) -> None:
        self.events_file(
            {"type": "assistant.message", "data": {"content": HANDOFF_LINE}}
        )
        self.append_ledger(harness=None)
        code, out, err = self.run_handoff(HandoffSubcommandFakeHerdr(pane_text=""))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": HANDOFF_LINE, "source": "session"})

    @pytest.mark.regression(
        "copilot-handoff-unterminated-tail",
        "AssertionError: 'commit=bbb222' != 'commit=aaa111'",
    )
    def test_handoff_ignores_an_unterminated_tail_record(self) -> None:
        older = _handoff_line(commit="aaa111")
        newer = _handoff_line(commit="bbb222")
        self.git.head = _head_sha("aaa111")
        self.raw_events(
            (
                json.dumps({"type": "assistant.message", "data": {"content": older}})
                + "\n"
                # A live appender's unterminated tail is not a record yet.
                + json.dumps({"type": "assistant.message", "data": {"content": newer}})
            ).encode()
        )
        self.append_ledger()
        code, out, err = self.run_handoff(
            HandoffSubcommandFakeHerdr(pane_text=_handoff_line(commit="pane333"))
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["source"], "session")
        # The newer line is still being written, so the complete one answers.
        self.assertEqual(payload["line"].split()[3], "commit=aaa111")

    @pytest.mark.regression(
        "copilot-handoff-invalid-utf8-record",
        "AssertionError: 'session' != 'pane'",
    )
    def test_handoff_skips_a_record_with_invalid_utf8(self) -> None:
        self.raw_events(
            b'{"type":"assistant.message","data":{"content":"'
            + HANDOFF_LINE.encode()
            + b' \xff\xfe"}}\n'
        )
        pane_line = _handoff_line(commit="bad444")
        self.git.head = _head_sha("bad444")
        self.append_ledger()
        code, out, err = self.run_handoff(
            HandoffSubcommandFakeHerdr(pane_text=pane_line)
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["source"], "pane")
        self.assertEqual(payload["line"], pane_line)

    @pytest.mark.regression(
        "copilot-handoff-bare-cr-framing",
        "AssertionError: 'session' != 'pane'",
    )
    def test_handoff_does_not_split_records_on_a_bare_cr(self) -> None:
        self.raw_events(
            (
                json.dumps({"type": "assistant.message", "data": {"content": HANDOFF_LINE}})
                + "\r"
                + json.dumps({"type": "session.start", "data": {}})
                + "\n"
            ).encode()
        )
        self.append_ledger()
        code, out, err = self.run_handoff(
            HandoffSubcommandFakeHerdr(pane_text=HANDOFF_LINE)
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["source"], "pane")
        self.assertEqual(payload["line"], HANDOFF_LINE)

    @pytest.mark.regression(
        "copilot-handoff-non-json-padding",
        "AssertionError: 'session' != 'pane'",
    )
    def test_handoff_skips_a_line_padded_with_non_json_whitespace(self) -> None:
        record = json.dumps(
            {"type": "assistant.message", "data": {"content": HANDOFF_LINE}}
        )
        self.raw_events(("\x0b" + record + "\n").encode())
        self.append_ledger()
        code, out, err = self.run_handoff(
            HandoffSubcommandFakeHerdr(pane_text=HANDOFF_LINE)
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["source"], "pane")
        self.assertEqual(payload["line"], HANDOFF_LINE)

    @pytest.mark.regression(
        "copilot-handoff-deeply-nested-record",
        "RecursionError: Stack overflow (used 8152 kB) while decoding a JSON array from a unicode string",
    )
    @test_bootstrap.json_nesting_overflow()
    def test_handoff_falls_back_to_the_pane_on_a_deeply_nested_record(self) -> None:
        self.raw_events(("[[]]\n").encode())
        self.append_ledger()
        code, out, err = self.run_handoff(
            HandoffSubcommandFakeHerdr(pane_text=HANDOFF_LINE)
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["source"], "pane")
        self.assertEqual(payload["line"], HANDOFF_LINE)


class CopilotEventsFileTests(unittest.TestCase):
    """A ledger session value must stay inside the Copilot sessions root."""

    def test_rejects_a_value_that_is_not_a_bare_session_id(self) -> None:
        for value in (None, "", "  ", ".", "..", "../escape", "/etc/passwd", "a/b"):
            self.assertIsNone(
                herdr_queue_runner.copilot_events_file(value), repr(value)
            )

    def test_resolves_a_real_session_id(self) -> None:
        path = (
            Path.home()
            / ".copilot"
            / "session-state"
            / COPILOT_SESSION_ID
            / "events.jsonl"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        self.assertEqual(
            herdr_queue_runner.copilot_events_file(COPILOT_SESSION_ID), path
        )

class CloseFakeHerdr:
    """Fake herdr for `close`: scripted `agent get` / `tab get` reads (the last
    one repeats), and every `tab close` recorded instead of performed."""

    def __init__(
        self,
        agents: list[dict[str, object] | None],
        tabs: list[dict[str, object] | None],
    ) -> None:
        self.agents = list(agents)
        self.tabs = list(tabs)
        self.calls: list[list[str]] = []

    @staticmethod
    def _next(script: list[dict[str, object] | None]) -> dict[str, object] | None:
        return script.pop(0) if len(script) > 1 else script[0]

    def __call__(self, argv: list[str]) -> dict[str, object]:
        self.calls.append(list(argv))
        if argv[:2] == ["agent", "get"]:
            agent = self._next(self.agents)
            if agent is None:
                raise herdr_queue_runner.RefusedError(
                    "herdr agent get failed: agent_not_found", code="agent_not_found"
                )
            return {"result": {"agent": agent}}
        if argv[:2] == ["tab", "get"]:
            tab = self._next(self.tabs)
            if tab is None:
                raise herdr_queue_runner.RefusedError(
                    "herdr tab get failed: tab_not_found", code="tab_not_found"
                )
            return {"result": {"tab": tab}, "type": "tab_info"}
        return {"result": {}}

    def closes(self) -> list[list[str]]:
        return [c for c in self.calls if c[:2] == ["tab", "close"]]


def _close_agent(
    status: str = "done", pane: str = "w:p7", tab: str | None = "w:t7"
) -> dict[str, object]:
    agent: dict[str, object] = {"agent_status": status, "pane_id": pane}
    if tab is not None:
        agent["tab_id"] = tab
    return agent


def _close_tab(label: str, pane_count: int = 1, tab: str = "w:t7") -> dict[str, object]:
    return {"tab_id": tab, "label": label, "pane_count": pane_count}


class CloseTests(unittest.TestCase):
    SLUG = "mvc2-m3-runtime-structs"

    def run_close(
        self,
        argv: list[str],
        fake: Callable,
        items: list[dict[str, object]] | list[list[dict[str, object]]],
    ) -> tuple[int, str, str]:
        """``items`` is one store snapshot, or a list of snapshots read in turn
        (the last repeats) so a test can change the item between reads."""
        snapshots = items if items and isinstance(items[0], list) else [items]
        reads = list(snapshots)

        def load() -> list[dict[str, object]]:
            return reads.pop(0) if len(reads) > 1 else reads[0]  # type: ignore[return-value]

        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner, "load_backlog_items", load),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            sys.argv = ["herdr_queue_runner.py", *argv]
            out, err = io.StringIO(), io.StringIO()
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    herdr_queue_runner.main()
            except SystemExit as e:
                return int(e.code or 0), out.getvalue(), err.getvalue()
            return 0, out.getvalue(), err.getvalue()

    def done_items(self, slug: str | None = None) -> list[dict[str, object]]:
        return [{"id": slug or self.SLUG, "status": "done"}]

    def test_closes_a_done_workers_exclusive_tab(self) -> None:
        fake = CloseFakeHerdr([_close_agent()], [_close_tab(self.SLUG)])
        code, out, err = self.run_close(
            ["close", self.SLUG, "--expect-pane", "w:p7"], fake, self.done_items()
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(fake.closes(), [["tab", "close", "w:t7"]])
        payload = json.loads(out)
        self.assertEqual(payload["closed_tab"], "w:t7")
        self.assertEqual(payload["item"], self.SLUG)
        self.assertEqual(payload["item_status"], "done")
        self.assertFalse(payload["forced"])

    def test_closes_an_obe_workers_tab(self) -> None:
        fake = CloseFakeHerdr([_close_agent()], [_close_tab(self.SLUG)])
        code, out, err = self.run_close(
            ["close", self.SLUG, "--expect-pane", "w:p7"],
            fake,
            [{"id": self.SLUG, "status": "obe"}],
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(fake.closes(), [["tab", "close", "w:t7"]])
        self.assertEqual(json.loads(out)["item_status"], "obe")

    def test_idle_agent_is_closable(self) -> None:
        fake = CloseFakeHerdr([_close_agent("idle")], [_close_tab(self.SLUG)])
        code, _, err = self.run_close(
            ["close", self.SLUG, "--expect-pane", "w:p7"], fake, self.done_items()
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(len(fake.closes()), 1)

    def test_long_slug_matches_truncated_agent_name_and_full_label(self) -> None:
        slug = "atk-a-really-long-backlog-item-slug-past-32-chars"
        agent = herdr_queue_runner.agent_name_for(slug)
        self.assertNotEqual(agent, slug)
        fake = CloseFakeHerdr([_close_agent()], [_close_tab(slug)])
        code, out, err = self.run_close(
            ["close", agent, "--expect-pane", "w:p7"], fake, self.done_items(slug)
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["item"], slug)

    def assert_refused(
        self,
        fake: CloseFakeHerdr,
        items: list[dict[str, object]] | list[list[dict[str, object]]],
        argv: list[str] | None = None,
    ) -> str:
        code, _, err = self.run_close(
            argv or ["close", self.SLUG, "--expect-pane", "w:p7"], fake, items
        )
        self.assertEqual(code, 1)
        self.assertEqual(fake.closes(), [])
        return err

    def test_refuses_item_not_done(self) -> None:
        fake = CloseFakeHerdr([_close_agent()], [_close_tab(self.SLUG)])
        err = self.assert_refused(fake, [{"id": self.SLUG, "status": "in-review"}])
        self.assertIn("in-review", err)

    def test_refuses_working_blocked_and_unknown_status(self) -> None:
        for status in ("working", "blocked", "", "mystery"):
            with self.subTest(status=status):
                fake = CloseFakeHerdr([_close_agent(status)], [_close_tab(self.SLUG)])
                self.assert_refused(fake, self.done_items())

    def test_refuses_pane_mismatch_and_empty_expected_pane(self) -> None:
        fake = CloseFakeHerdr([_close_agent(pane="w:p9")], [_close_tab(self.SLUG)])
        self.assert_refused(fake, self.done_items())
        fake = CloseFakeHerdr([_close_agent(pane="")], [_close_tab(self.SLUG)])
        self.assert_refused(
            fake, self.done_items(), ["close", self.SLUG, "--expect-pane", ""]
        )

    def test_refuses_missing_agent_and_missing_tab_id(self) -> None:
        self.assert_refused(CloseFakeHerdr([None], [_close_tab(self.SLUG)]), self.done_items())
        self.assert_refused(
            CloseFakeHerdr([_close_agent(tab=None)], [_close_tab(self.SLUG)]),
            self.done_items(),
        )

    def test_refuses_no_match_and_truncation_collision(self) -> None:
        fake = CloseFakeHerdr([_close_agent()], [_close_tab(self.SLUG)])
        self.assert_refused(fake, [{"id": "mvc2-something-else", "status": "done"}])
        a = "atk-a-really-long-backlog-item-slug-AAA"
        b = "atk-a-really-long-backlog-item-slug-BBB"
        agent = herdr_queue_runner.agent_name_for(a)
        self.assertEqual(agent, herdr_queue_runner.agent_name_for(b))
        fake = CloseFakeHerdr([_close_agent()], [_close_tab(a)])
        self.assert_refused(
            fake,
            [{"id": a, "status": "done"}, {"id": b, "status": "done"}],
            ["close", agent, "--expect-pane", "w:p7"],
        )

    def test_refuses_shared_tab_or_foreign_label(self) -> None:
        self.assert_refused(
            CloseFakeHerdr([_close_agent()], [_close_tab(self.SLUG, pane_count=2)]),
            self.done_items(),
        )
        self.assert_refused(
            CloseFakeHerdr([_close_agent()], [_close_tab("swarm-mvc2")]),
            self.done_items(),
        )

    def test_revalidation_refuses_any_change_between_reads(self) -> None:
        cases = {
            "status": ([_close_agent(), _close_agent("working")], [_close_tab(self.SLUG)]),
            "tab id": ([_close_agent(), _close_agent(tab="w:t8")], [_close_tab(self.SLUG)]),
            "agent gone": ([_close_agent(), None], [_close_tab(self.SLUG)]),
            "pane count": ([_close_agent()], [_close_tab(self.SLUG), _close_tab(self.SLUG, 2)]),
            "label": ([_close_agent()], [_close_tab(self.SLUG), _close_tab("other")]),
            "tab gone": ([_close_agent()], [_close_tab(self.SLUG), None]),
        }
        for name, (agents, tabs) in cases.items():
            with self.subTest(change=name):
                self.assert_refused(CloseFakeHerdr(agents, tabs), self.done_items())
        with self.subTest(change="item reopened"):
            self.assert_refused(
                CloseFakeHerdr([_close_agent()], [_close_tab(self.SLUG)]),
                [self.done_items(), [{"id": self.SLUG, "status": "open"}]],
            )

    def test_force_bypasses_item_and_status_but_not_identity(self) -> None:
        fake = CloseFakeHerdr([_close_agent("working")], [_close_tab(self.SLUG)])
        code, out, err = self.run_close(
            ["close", self.SLUG, "--expect-pane", "w:p7", "--force"],
            fake,
            [{"id": self.SLUG, "status": "open"}],
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["forced"])
        self.assertEqual(json.loads(out)["item_status"], "open")
        # No resolvable item: item is null, label not checked, still closes.
        fake = CloseFakeHerdr([_close_agent()], [_close_tab("anything")])
        code, out, err = self.run_close(
            ["close", self.SLUG, "--expect-pane", "w:p7", "--force"], fake, []
        )
        self.assertEqual(code, 0, err)
        self.assertIsNone(json.loads(out)["item"])
        # A status change between reads is waived under --force; a tab change is not.
        fake = CloseFakeHerdr(
            [_close_agent("idle"), _close_agent("working")], [_close_tab(self.SLUG)]
        )
        code, _, err = self.run_close(
            ["close", self.SLUG, "--expect-pane", "w:p7", "--force"],
            fake,
            self.done_items(),
        )
        self.assertEqual(code, 0, err)
        self.assert_refused(
            CloseFakeHerdr(
                [_close_agent(), _close_agent(tab="w:t8")], [_close_tab(self.SLUG)]
            ),
            self.done_items(),
            ["close", self.SLUG, "--expect-pane", "w:p7", "--force"],
        )
        # Identity and exclusivity still hold under --force.
        self.assert_refused(
            CloseFakeHerdr([_close_agent(pane="w:p9")], [_close_tab(self.SLUG)]),
            self.done_items(),
            ["close", self.SLUG, "--expect-pane", "w:p7", "--force"],
        )
        self.assert_refused(
            CloseFakeHerdr([_close_agent()], [_close_tab(self.SLUG, pane_count=2)]),
            self.done_items(),
            ["close", self.SLUG, "--expect-pane", "w:p7", "--force"],
        )

    def test_parse_agent_get_without_tab_id_still_parses_for_answer(self) -> None:
        parsed = herdr_queue_runner.parse_agent_get(
            {"result": {"agent": {"agent_status": "blocked", "pane_id": "w:p1"}}}
        )
        self.assertEqual(
            parsed,
            {"status": "blocked", "pane": "w:p1", "tab": "", "session_path": ""},
        )

    def test_parse_agent_get_carries_the_pi_session_path(self) -> None:
        parsed = herdr_queue_runner.parse_agent_get(
            {
                "result": {
                    "agent": {
                        "agent_status": "idle",
                        "pane_id": "w:p1",
                        "agent_session": {
                            "agent": "pi",
                            "kind": "path",
                            "value": "/sessions/pi-1.jsonl",
                        },
                    }
                }
            }
        )
        self.assertEqual(
            parsed,
            {
                "status": "idle",
                "pane": "w:p1",
                "tab": "",
                "session_path": "/sessions/pi-1.jsonl",
            },
        )


# A fixed "now": 2026-10-15 15:00 local; UTC keeps the day boundary simple.
COST_NOW = datetime(2026, 10, 15, 15, 0, tzinfo=UTC)


def _pi_agent(
    name: str, status: str, seq: int, session: str | None
) -> dict[str, object]:
    rec = _agent(name, status, seq)
    rec["agent"] = "pi"
    if session is not None:
        rec["agent_session"] = {"agent": "pi", "kind": "path", "value": session}
    return rec


def _copilot_agent(
    name: str, status: str, seq: int, session: str | None
) -> dict[str, object]:
    rec = _agent(name, status, seq)
    rec["agent"] = "copilot"
    if session is not None:
        rec["agent_session"] = {
            "agent": "copilot",
            "kind": "session",
            "value": session,
        }
    return rec


def _usage_record(
    total_nano: object,
    status: str = "complete",
    kind: str = "session.usage_record",
) -> str:
    return json.dumps(
        {
            "type": kind,
            "data": {
                "usage": {
                    "aiCreditsStatus": status,
                    "copilotUsage": {"totalNanoAiu": total_nano},
                }
            },
        }
    )


def _renamed_usage_record(
    total_nano: object, kind: str = "session.usage_record_v2"
) -> str:
    return _usage_record(total_nano, kind=kind)


def _assistant(cost: object, ts: str = "2026-10-15T12:00:00Z") -> str:
    return json.dumps(
        {
            "type": "message",
            "timestamp": ts,
            "message": {"role": "assistant", "usage": {"cost": {"total": cost}}},
        }
    )


class WatchCostTests(unittest.TestCase):
    """`watch --cost-cap-*`: pi cost alerts with snapshot-bound acks."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "watch.json"
        self.sessions = Path.home() / ".pi" / "agent" / "sessions"
        self.now = COST_NOW
        env = mock.patch.dict(os.environ, {"TZ": "UTC"})
        env.start()
        time.tzset()
        self.addCleanup(env.stop)
        self.addCleanup(time.tzset)
        self.addCleanup(shutil.rmtree, self.sessions, True)

    def session(self, name: str, costs: list[float], *, tail: str = "\n") -> str:
        path = self.sessions / "--proj--" / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(_assistant(c) for c in costs) + tail)
        stamp = self.now.timestamp()
        os.utime(path, (stamp, stamp))
        return str(path)

    def copilot_session(self, session_id: str, events: bytes | str) -> str:
        """Write one Copilot session's events.jsonl; removed after the test."""
        directory = Path.home() / ".copilot" / "session-state" / session_id
        directory.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, directory, True)
        path = directory / "events.jsonl"
        if isinstance(events, bytes):
            path.write_bytes(events)
        else:
            path.write_text(events)
        return session_id

    def run_watch(
        self, argv: list[str], agents: list[dict[str, object]], run: str | None = None
    ) -> tuple[int, dict[str, object], str]:
        fake = WatchFakeHerdr([agents])
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.object(
                herdr_queue_runner.time, "time", lambda: self.now.timestamp()
            ),
            mock.patch.object(herdr_queue_runner, "_watch_now", lambda: self.now),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            sys.argv = [
                "herdr_queue_runner.py",
                "watch",
                *argv,
                *(["--run", run] if run else ["--state", str(self.state)]),
                "--timeout-s",
                "0",
            ]
            out, err = io.StringIO(), io.StringIO()
            code = 0
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    herdr_queue_runner.main()
            except SystemExit as e:
                code = int(e.code or 0)
        text = out.getvalue()
        self.last_stdout = text
        return code, (json.loads(text) if text.strip() else {}), err.getvalue()

    # ── per-agent caps ──────────────────────────────────────────────────────

    @pytest.mark.regression(
        "pi-cost-cap-excludes-copilot-alert",
        "AssertionError: Items in the first set but not the second:",
    )
    def test_mixed_watch_missing_pi_session_excludes_copilot(self) -> None:
        agents = [
            _pi_agent("atk-pi", "working", 3, None),
            _copilot_agent("atk-copilot", "working", 3, None),
            _agy_agent("atk-agy", "working", 3, None),
            _agent("atk-unknown", "working", 3),
        ]
        code, out, _ = self.run_watch(
            ["atk-pi", "atk-copilot", "atk-agy", "atk-unknown", "--cost-cap-agent", "4"],
            agents,
        )
        self.assertEqual(code, 0)
        self.assertEqual(out["cost"]["alerts"]["agent:atk-pi"]["reason"], "unmeasured")
        self.assertEqual(set(out["cost"]["alerts"]), {"agent:atk-pi"})
        self.assertEqual(set(out["cost"]["agents"]), {"atk-pi"})

    @pytest.mark.regression(
        "pi-cost-cap-excludes-copilot-measurement",
        "AssertionError: Items in the first set but not the second:",
    )
    def test_mixed_watch_healthy_pi_is_quiet(self) -> None:
        session = self.session("healthy", [1.0])
        agents = [
            _pi_agent("atk-pi", "working", 3, session),
            _copilot_agent("atk-copilot", "working", 3, None),
        ]
        code, out, _ = self.run_watch(
            ["atk-pi", "atk-copilot", "--cost-cap-agent", "4"], agents
        )
        self.assertEqual(out["cost"]["agents"]["atk-pi"]["usd"], 1.0)
        self.assertEqual(set(out["cost"]["agents"]), {"atk-pi"})
        self.assertEqual(out["cost"]["alerts"], {})
        self.assertEqual(code, 124)

    def test_compact_drops_session_paths_and_keeps_alerts(self) -> None:
        over = self.session("compact-over", [2.0, 2.5])
        healthy = self.session("compact-ok", [1.0])
        base = ["atk-w1", "--cost-cap-agent", "4"]

        def rest(payload: dict[str, object]) -> dict[str, object]:
            return {k: v for k, v in payload.items() if k != "cost"}

        agents = [_pi_agent("atk-w1", "working", 3, over)]
        code, default, _ = self.run_watch(base, agents)
        self.assertEqual(code, 0)
        self.assertGreater(self.last_stdout.count("\n"), 1)
        code, compact, _ = self.run_watch([*base, "--compact"], agents)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.last_stdout.splitlines()), 1)
        self.assertNotIn(over, self.last_stdout)
        expected = dict(default["cost"]["agents"]["atk-w1"])
        del expected["session"]
        self.assertEqual(compact["cost"]["agents"]["atk-w1"], expected)
        self.assertEqual(compact["cost"]["alerts"], default["cost"]["alerts"])
        self.assertEqual(rest(compact), rest(default))

        agents = [_pi_agent("atk-w1", "working", 3, healthy)]
        code, default, _ = self.run_watch(base, agents)
        self.assertEqual(code, 124)
        code, compact, _ = self.run_watch([*base, "--compact"], agents)
        self.assertEqual((code, compact["timeout"]), (124, True))
        self.assertEqual(len(self.last_stdout.splitlines()), 1)
        self.assertNotIn(healthy, self.last_stdout)
        expected = dict(default["cost"]["agents"]["atk-w1"])
        del expected["session"]
        self.assertEqual(compact["cost"]["agents"]["atk-w1"], expected)
        self.assertEqual(compact["cost"]["alerts"], default["cost"]["alerts"])
        self.assertEqual(rest(compact), rest(default))

        sections = ("cost", "aic", "planning", "calls", "elapsed")
        report = {s: {"agents": {"a": {"session": s, "keep": 1}}} for s in sections}
        out = json.loads(herdr_queue_runner._watch_json(report, True))
        self.assertEqual(out, {s: {"agents": {"a": {"keep": 1}}} for s in sections})
        self.assertEqual(report["cost"]["agents"]["a"]["session"], "cost")
        self.assertEqual(report["elapsed"]["agents"]["a"]["session"], "elapsed")

    def test_agent_over_cap_alerts_and_ack_snoozes_one_step(self) -> None:
        s = self.session("w1", [2.0, 2.5])
        agents = [_pi_agent("atk-w1", "working", 3, s)]
        code, out, _ = self.run_watch(["atk-w1", "--cost-cap-agent", "4"], agents)
        self.assertEqual(code, 0)
        self.assertEqual(out["attention"], {})
        alert = out["cost"]["alerts"]["agent:atk-w1"]
        self.assertEqual((alert["reason"], alert["usd"]), ("over_cap", 4.5))
        self.assertEqual(out["cost"]["agents"]["atk-w1"]["usd"], 4.5)
        self.assertIn("not provider billing", out["cost"]["estimate"])

        # Level-triggered: still reported until acked.
        code, out2, _ = self.run_watch(["atk-w1", "--cost-cap-agent", "4"], agents)
        self.assertEqual(out2["cost"]["alerts"]["agent:atk-w1"]["ack"], alert["ack"])

        # Acked: quiet while spend stays below 4.5 + step.
        code, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-agent", "4", "--ack-cost", alert["ack"]], agents
        )
        self.assertEqual(code, 124)
        self.assertEqual(out["cost"]["alerts"], {})

        self.session("w1", [2.0, 2.5, 0.9])
        code, out, _ = self.run_watch(["atk-w1", "--cost-cap-agent", "4"], agents)
        self.assertEqual(code, 124)

        self.session("w1", [2.0, 2.5, 1.0])
        code, out, _ = self.run_watch(["atk-w1", "--cost-cap-agent", "4"], agents)
        self.assertEqual(code, 0)
        self.assertEqual(out["cost"]["alerts"]["agent:atk-w1"]["usd"], 5.5)

    def test_run_rearm_enforces_and_replaces_the_remembered_cap(self) -> None:
        agents = [_pi_agent("atk-w1", "working", 3, self.session("w1", [4.5]))]
        state = self.state
        with mock.patch.object(
            herdr_queue_runner, "run_watch_state_path", lambda _run: state
        ):
            code, out, _ = self.run_watch(
                ["atk-w1", "--cost-cap-agent", "4"], agents, run="r"
            )
            token = out["cost"]["alerts"]["agent:atk-w1"]["ack"]
            code, out, _ = self.run_watch(["atk-w1"], agents, run="r")
            self.assertEqual(code, 0)
            self.assertEqual(out["cost"]["alerts"]["agent:atk-w1"]["ack"], token)
            self.assertEqual(out["caps"], {"cost_cap_agent": 4.0})
            code, out, _ = self.run_watch(
                ["atk-w1", "--ack-cost", token], agents, run="r"
            )
            self.assertEqual((code, out["cost"]["alerts"]), (124, {}))
            code, out, _ = self.run_watch(
                ["atk-w1", "--cost-cap-agent", "9"], agents, run="r"
            )
            self.assertEqual(out["caps"], {"cost_cap_agent": 9.0})

    def test_stale_ack_cannot_swallow_later_spend(self) -> None:
        s = self.session("w1", [4.0])
        agents = [_pi_agent("atk-w1", "working", 3, s)]
        _, out, _ = self.run_watch(["atk-w1", "--cost-cap-agent", "4"], agents)
        token = out["cost"]["alerts"]["agent:atk-w1"]["ack"]
        # Spend rose past token usd + step before the foreman acked.
        self.session("w1", [4.0, 1.5])
        code, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-agent", "4", "--ack-cost", token], agents
        )
        self.assertEqual(code, 0)
        self.assertEqual(out["cost"]["alerts"]["agent:atk-w1"]["usd"], 5.5)

    def test_new_session_under_same_name_re_alerts(self) -> None:
        s1 = self.session("w1", [5.0])
        _, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-agent", "4"], [_pi_agent("atk-w1", "working", 3, s1)]
        )
        token = out["cost"]["alerts"]["agent:atk-w1"]["ack"]
        s2 = self.session("w1-restart", [5.0])
        code, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-agent", "4", "--ack-cost", token],
            [_pi_agent("atk-w1", "working", 4, s2)],
        )
        self.assertEqual(code, 0)
        self.assertIn("agent:atk-w1", out["cost"]["alerts"])

    def test_cost_exactly_at_cap_counts(self) -> None:
        s = self.session("w1", [4.0])
        code, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-agent", "4"], [_pi_agent("atk-w1", "working", 3, s)]
        )
        self.assertEqual(out["cost"]["alerts"]["agent:atk-w1"]["reason"], "over_cap")

    def test_copilot_aic_reader_sums_fixture_events_and_tracks_status(self) -> None:
        session_id = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174002",
            _usage_record(250000000)
            + "\n"
            + _usage_record(150000000, "incomplete")
            + "\n",
        )

        measured = herdr_queue_runner.copilot_session_aic(session_id)

        self.assertAlmostEqual(measured.aic, 0.4)
        self.assertFalse(measured.complete)
        self.assertFalse(measured.unreadable)
        self.assertTrue(
            any(problem.startswith("invalid-status@line:") for problem in measured.problems)
        )

    def test_copilot_aic_agent_and_watched_caps_alert_and_ack_separately(self) -> None:
        session_id = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174003",
            _usage_record(4000000000) + "\n",
        )
        agents = [_copilot_agent("atk-w1", "working", 3, session_id)]

        code, out, _ = self.run_watch(
            ["atk-w1", "--aic-cap-agent", "4", "--aic-cap-watched", "4"],
            agents,
        )

        self.assertEqual(code, 0)
        self.assertEqual(out["aic"]["alerts"]["agent:atk-w1"]["reason"], "over_cap")
        self.assertEqual(out["aic"]["alerts"]["watched"]["reason"], "over_cap")
        alert = out["aic"]["alerts"]["agent:atk-w1"]["ack"]
        watched_alert = out["aic"]["alerts"]["watched"]["ack"]
        self.assertTrue(alert.startswith("aic:"))

        code, out, _ = self.run_watch(
            [
                "atk-w1",
                "--aic-cap-agent",
                "4",
                "--aic-cap-watched",
                "4",
                "--ack-cost",
                alert,
                "--ack-cost",
                watched_alert,
            ],
            agents,
        )
        self.assertEqual(code, 124)
        self.assertEqual(out["aic"]["alerts"], {})

    def test_aic_ack_does_not_overwrite_pi_watched_cost_ack(self) -> None:
        copilot_id = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174004",
            _usage_record(5000000000) + "\n",
        )
        pi_session = self.session("pi-watch", [5.0])
        agents = [
            _copilot_agent("atk-copilot", "working", 3, copilot_id),
            _pi_agent("atk-pi", "working", 3, pi_session),
        ]
        flags = [
            "--cost-cap-watched",
            "4",
            "--aic-cap-agent",
            "4",
            "--aic-cap-watched",
            "4",
        ]
        _, out, _ = self.run_watch(["atk-copilot", "atk-pi", *flags], agents)
        cost_ack = out["cost"]["alerts"]["watched"]["ack"]
        aic_agent_ack = out["aic"]["alerts"]["agent:atk-copilot"]["ack"]
        aic_watched_ack = out["aic"]["alerts"]["watched"]["ack"]

        code, out, _ = self.run_watch(
            [
                "atk-copilot",
                "atk-pi",
                *flags,
                "--ack-cost",
                cost_ack,
                "--ack-cost",
                aic_agent_ack,
                "--ack-cost",
                aic_watched_ack,
            ],
            agents,
        )

        self.assertEqual(code, 124)
        self.assertEqual(out["cost"]["alerts"], {})
        self.assertEqual(out["aic"]["alerts"], {})
        saved = json.loads(self.state.read_text())
        self.assertEqual(saved["cost_acks"]["watched"]["kind"], "cost")
        self.assertEqual(saved["cost_acks"]["aic:watched"]["kind"], "aic")

    def test_copilot_aic_reader_marks_bad_lines_incomplete_and_skips_torn_tail(
        self,
    ) -> None:
        session_id = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174005",
            (
                _usage_record(250000000)
                + "\n"
                + "{not json\n"
                + '{"type": "session.usage_record"}\xff\n'
            ).encode("latin-1")
            # A live appender's unterminated trailing bytes are not a record.
            + _usage_record(900000000).encode(),
        )

        measured = herdr_queue_runner.copilot_session_aic(session_id)

        self.assertAlmostEqual(measured.aic, 0.25)
        self.assertFalse(measured.complete)
        self.assertFalse(measured.unreadable)
        self.assertEqual(
            measured.problems,
            ("invalid-utf8@line:3", "malformed-json@line:2"),
        )

    @pytest.mark.regression(
        "copilot-aic-deeply-nested-record",
        "RecursionError: Stack overflow (used 8152 kB) while decoding a JSON array from a unicode string",
    )
    @test_bootstrap.json_nesting_overflow()
    def test_copilot_aic_reader_names_a_deeply_nested_record(self) -> None:
        # Line 1 is padded with a Unicode space JSON does not allow, so it stays
        # a malformed-json problem rather than becoming a blank line; line 2 is
        # blank and must still be counted, putting the nested record on line 3.
        session_id = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174009",
            "\u00a0\n" + "\n" + "[[]]\n",
        )

        measured = herdr_queue_runner.copilot_session_aic(session_id)

        self.assertEqual(
            measured.problems,
            ("malformed-json@line:1", "malformed-json@line:3"),
        )
        self.assertFalse(measured.complete)
        self.assertFalse(measured.unreadable)

    def test_copilot_aic_reader_reports_missing_and_usage_less_logs(self) -> None:
        missing = herdr_queue_runner.copilot_session_aic(
            "123e4567-e89b-12d3-a456-426614174006"
        )
        self.assertIsNone(missing.aic)
        self.assertTrue(missing.unreadable)
        self.assertEqual(missing.problems, ("missing",))

        empty = herdr_queue_runner.copilot_session_aic(
            self.copilot_session("123e4567-e89b-12d3-a456-426614174007", "")
        )
        self.assertEqual(
            (empty.aic, empty.complete, empty.unreadable), (0.0, True, False)
        )
        self.assertEqual(empty.problems, ())

        # No usage object is one ``missing-usage`` problem, not also a status
        # problem; a total that is not a non-negative integer is ``invalid-total``.
        partial = herdr_queue_runner.copilot_session_aic(
            self.copilot_session(
                "123e4567-e89b-12d3-a456-426614174008",
                json.dumps({"type": "session.usage_record", "data": {}})
                + "\n"
                + _usage_record(True)
                + "\n"
                + _usage_record(-1)
                + "\n"
                + _usage_record(123456.5)
                + "\n",
            )
        )
        self.assertEqual(partial.aic, 0.0)
        self.assertFalse(partial.complete)
        self.assertEqual(
            partial.problems,
            (
                "invalid-total@line:2",
                "invalid-total@line:3",
                "invalid-total@line:4",
                "missing-usage@line:1",
            ),
        )

    @pytest.mark.regression(
        "copilot-aic-renamed-usage-reads-as-zero", "AssertionError: 0.0 is not None"
    )
    def test_copilot_aic_renamed_usage_event_is_unmeasured(self) -> None:
        session_id = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174011",
            json.dumps({"type": "session.start", "data": {}})
            + "\n"
            + json.dumps(
                {"type": "assistant.message", "data": {"content": "working"}}
            )
            + "\n"
            + _renamed_usage_record(5_000_000_000)
            + "\n",
        )

        measured = herdr_queue_runner.copilot_session_aic(session_id)

        self.assertIsNone(measured.aic)
        self.assertFalse(measured.complete)
        self.assertFalse(measured.unreadable)
        self.assertEqual(measured.problems, ("unrecognised-usage@line:3",))

        # Positive controls: an empty log and a prompt-only log are real zeros.
        empty = self.copilot_session("123e4567-e89b-12d3-a456-426614174012", "")
        prompt = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174013",
            json.dumps({"type": "user.message", "data": {"content": "go"}}) + "\n",
        )
        for control in (empty, prompt):
            zero = herdr_queue_runner.copilot_session_aic(control)
            self.assertEqual(
                (zero.aic, zero.complete, zero.unreadable, zero.problems),
                (0.0, True, False, ()),
            )

    @pytest.mark.regression(
        "copilot-aic-later-rename-masked-by-floor",
        "AssertionError: True is not false",
    )
    def test_copilot_aic_later_renamed_usage_invalidates_recognised_floor(self) -> None:
        session_id = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174014",
            _usage_record(4_000_000_000)
            + "\n"
            + json.dumps(
                {"type": "assistant.message", "data": {"content": "working"}}
            )
            + "\n"
            + _renamed_usage_record(1_000_000_000)
            + "\n",
        )

        measured = herdr_queue_runner.copilot_session_aic(session_id)

        self.assertEqual(measured.aic, 4.0)
        self.assertFalse(measured.complete)
        self.assertFalse(measured.unreadable)
        self.assertEqual(measured.problems, ("unrecognised-usage@line:3",))

        # Control: recognised usage alone is still measured and complete.
        recognised = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174022",
            _usage_record(4_000_000_000) + "\n",
        )
        only = herdr_queue_runner.copilot_session_aic(recognised)
        self.assertEqual(
            (only.aic, only.complete, only.unreadable, only.problems),
            (4.0, True, False, ()),
        )

    @pytest.mark.regression(
        "copilot-aic-open-first-turn-misreported",
        "AssertionError: 0 != 124",
    )
    def test_copilot_aic_open_first_turn_is_complete_in_live_watch(self) -> None:
        open_turn = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174026",
            json.dumps(
                {"type": "assistant.turn_start", "data": {"turnId": "0"}}
            )
            + "\n"
            + json.dumps(
                {"type": "assistant.message", "data": {"content": "working"}}
            )
            + "\n",
        )
        code, out, _ = self.run_watch(
            ["atk-w1", "--aic-cap-agent", "1"],
            [_copilot_agent("atk-w1", "working", 3, open_turn)],
        )

        self.assertEqual(code, 124)
        self.assertEqual(out["aic"]["alerts"], {})
        self.assertEqual(
            (
                out["aic"]["agents"]["atk-w1"]["aic"],
                out["aic"]["agents"]["atk-w1"]["complete"],
                out["aic"]["agents"]["atk-w1"]["problems"],
            ),
            (0.0, True, []),
        )
        measured = herdr_queue_runner.copilot_session_aic(open_turn)
        self.assertFalse(measured.complete)
        self.assertEqual(measured.problems, ("no-usage-record@line:1",))

        closed_turn = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174027",
            json.dumps(
                {"type": "assistant.turn_start", "data": {"turnId": "0"}}
            )
            + "\n"
            + json.dumps(
                {"type": "assistant.message", "data": {"content": "working"}}
            )
            + "\n"
            + json.dumps(
                {"type": "assistant.turn_end", "data": {"turnId": "0"}}
            )
            + "\n",
        )
        code, out, _ = self.run_watch(
            ["atk-w1", "--aic-cap-agent", "1"],
            [_copilot_agent("atk-w1", "working", 3, closed_turn)],
        )

        self.assertEqual(code, 0)
        alert = out["aic"]["alerts"]["agent:atk-w1"]
        self.assertEqual(alert["reason"], "incomplete")
        self.assertEqual(
            out["aic"]["agents"]["atk-w1"]["problems"],
            ["no-usage-record@line:1"],
        )

        second_turn = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174028",
            json.dumps({"type": "assistant.turn_start", "data": {"turnId": "0"}})
            + "\n"
            + json.dumps(
                {"type": "assistant.message", "data": {"content": "first"}}
            )
            + "\n"
            + json.dumps({"type": "assistant.turn_start", "data": {"turnId": "1"}})
            + "\n"
            + json.dumps(
                {"type": "assistant.message", "data": {"content": "second"}}
            )
            + "\n",
        )
        measured = herdr_queue_runner.copilot_session_aic(
            second_turn, allow_open_first_turn=True
        )
        self.assertFalse(measured.complete)
        self.assertEqual(measured.problems, ("no-usage-record@line:1",))

        malformed_turn = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174029",
            json.dumps({"type": "assistant.turn_start", "data": {"turnId": " "}})
            + "\n"
            + json.dumps(
                {"type": "assistant.message", "data": {"content": "working"}}
            )
            + "\n",
        )
        measured = herdr_queue_runner.copilot_session_aic(
            malformed_turn, allow_open_first_turn=True
        )
        self.assertFalse(measured.complete)
        self.assertEqual(measured.problems, ("no-usage-record@line:1",))

        renamed_start = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174032",
            json.dumps(
                {"type": "assistant.turn_start.v2", "data": {"turnId": "0"}}
            )
            + "\n",
        )
        measured = herdr_queue_runner.copilot_session_aic(
            renamed_start, allow_open_first_turn=True
        )
        self.assertFalse(measured.complete)
        self.assertEqual(measured.problems, ("no-usage-record@line:1",))

        renamed_end = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174031",
            json.dumps({"type": "assistant.turn_start", "data": {"turnId": "0"}})
            + "\n"
            + json.dumps(
                {"type": "assistant.message", "data": {"content": "working"}}
            )
            + "\n"
            + json.dumps(
                {"type": "assistant.turn_end.v2", "data": {"turnId": "0"}}
            )
            + "\n",
        )
        measured = herdr_queue_runner.copilot_session_aic(
            renamed_end, allow_open_first_turn=True
        )
        self.assertFalse(measured.complete)
        self.assertEqual(measured.problems, ("no-usage-record@line:1",))

    def test_copilot_aic_default_closed_turn_stays_incomplete(self) -> None:
        closed_turn = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174033",
            json.dumps({"type": "user.message", "data": {"content": "go"}})
            + "\n"
            + json.dumps(
                {"type": "assistant.turn_start", "data": {"turnId": "0"}}
            )
            + "\n"
            + json.dumps(
                {"type": "assistant.turn_end", "data": {"turnId": "0"}}
            )
            + "\n",
        )

        measured = herdr_queue_runner.copilot_session_aic(closed_turn)

        self.assertEqual(
            (measured.aic, measured.complete, measured.unreadable, measured.problems),
            (0.0, False, False, ("no-usage-record@line:2",)),
        )

        for boundary in ("user.message.v2", "session.error.v2"):
            revoked = self.copilot_session(
                "123e4567-e89b-12d3-a456-426614174034"
                if boundary == "user.message.v2"
                else "123e4567-e89b-12d3-a456-426614174035",
                json.dumps(
                    {"type": "assistant.turn_start", "data": {"turnId": "0"}}
                )
                + "\n"
                + json.dumps(
                    {"type": "assistant.message", "data": {"content": "working"}}
                )
                + "\n"
                + json.dumps({"type": boundary, "data": {}})
                + "\n",
            )
            measured = herdr_queue_runner.copilot_session_aic(
                revoked, allow_open_first_turn=True
            )
            self.assertFalse(measured.complete)

    @pytest.mark.regression(
        "copilot-aic-activity-without-usage-is-complete",
        "AssertionError: Tuples differ: (0.0, True, False) != (0.0, False, False)",
    )
    def test_copilot_aic_active_pre_spend_log_is_incomplete_not_zero(self) -> None:
        session_id = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174015",
            json.dumps(
                {
                    "type": "tool.execution_start",
                    "data": {"toolName": "bash", "arguments": {"command": "pwd"}},
                }
            )
            + "\n",
        )

        measured = herdr_queue_runner.copilot_session_aic(session_id)

        self.assertEqual(
            (measured.aic, measured.complete, measured.unreadable),
            (0.0, False, False),
        )
        self.assertEqual(measured.problems, ("no-usage-record@line:1",))

        # An open question is waiting on the operator, not missing spend, even
        # when assistant activity was written before the ask_user tool call.
        open_question = (
            json.dumps({"type": "assistant.message", "data": {"content": "ask"}})
            + "\n"
            + (COPILOT_EVENTS_DIR / "ask-user-open-text.jsonl").read_text()
        )
        waiting = herdr_queue_runner.copilot_session_aic(
            self.copilot_session(
                "123e4567-e89b-12d3-a456-426614174016", open_question
            )
        )
        self.assertEqual(
            (waiting.aic, waiting.complete, waiting.unreadable, waiting.problems),
            (0.0, True, False, ()),
        )

        # The transient state clears once this same session's usage lands.
        (
            Path.home()
            / ".copilot"
            / "session-state"
            / session_id
            / "events.jsonl"
        ).write_text(
            json.dumps(
                {
                    "type": "tool.execution_start",
                    "data": {"toolName": "bash", "arguments": {"command": "pwd"}},
                }
            )
            + "\n"
            + _usage_record(1_000_000_000)
            + "\n"
        )
        settled = herdr_queue_runner.copilot_session_aic(session_id)
        self.assertEqual(
            (settled.aic, settled.complete, settled.unreadable),
            (1.0, True, False),
        )

    @pytest.mark.regression(
        "copilot-aic-cap-silent-after-rename", "AssertionError: 124 != 0"
    )
    def test_aic_cap_alerts_unmeasured_for_renamed_usage_event(self) -> None:
        # A recognised floor below the cap must not leak into an unmeasured
        # report or its ack token once a later usage event has been renamed.
        session_id = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174017",
            _usage_record(4_000_000_000)
            + "\n"
            + json.dumps({"type": "assistant.message", "data": {"content": "working"}})
            + "\n"
            + _renamed_usage_record(1_000_000_000)
            + "\n",
        )
        agents = [_copilot_agent("atk-w1", "working", 3, session_id)]

        code, out, _ = self.run_watch(["atk-w1", "--aic-cap-agent", "5"], agents)

        self.assertEqual(code, 0)
        alert = out["aic"]["alerts"]["agent:atk-w1"]
        self.assertEqual(alert["reason"], "incomplete")
        self.assertEqual(out["aic"]["agents"]["atk-w1"]["aic"], 4.0)

        # Control: the same recognised floor with no drift is measured and
        # below the cap, so it stays quiet.
        recognised = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174020",
            _usage_record(4_000_000_000) + "\n",
        )
        code, out, _ = self.run_watch(
            ["atk-w1", "--aic-cap-agent", "5"],
            [_copilot_agent("atk-w1", "working", 3, recognised)],
        )
        self.assertEqual(code, 124)
        self.assertEqual(out["aic"]["alerts"], {})

        # With no recognised floor there is no value to report or ack.
        no_floor = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174025",
            json.dumps({"type": "assistant.message", "data": {"content": "working"}})
            + "\n"
            + _renamed_usage_record(5_000_000_000)
            + "\n",
        )
        code, out, _ = self.run_watch(
            ["atk-w1", "--aic-cap-agent", "5"],
            [_copilot_agent("atk-w1", "working", 3, no_floor)],
        )
        self.assertEqual(code, 0)
        self.assertEqual(out["aic"]["alerts"]["agent:atk-w1"]["reason"], "unmeasured")
        self.assertIsNone(out["aic"]["agents"]["atk-w1"]["aic"])

        # Drift cannot hide a recognised floor that is already over the cap:
        # over_cap keeps its floor even though the log is also unmeasured.
        over = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174023",
            _usage_record(6_000_000_000)
            + "\n"
            + json.dumps({"type": "assistant.message", "data": {"content": "working"}})
            + "\n"
            + _renamed_usage_record(1_000_000_000)
            + "\n",
        )
        code, out, _ = self.run_watch(
            ["atk-w1", "--aic-cap-agent", "5"],
            [_copilot_agent("atk-w1", "working", 3, over)],
        )
        self.assertEqual(code, 0)
        alert = out["aic"]["alerts"]["agent:atk-w1"]
        self.assertEqual(alert["reason"], "over_cap")
        self.assertEqual(alert["aic"], 6.0)
        self.assertEqual(out["aic"]["agents"]["atk-w1"]["aic"], 6.0)

    @pytest.mark.regression(
        "copilot-aic-idless-ask-user-reads-as-waiting",
        "AssertionError: True is not false",
    )
    def test_copilot_aic_idless_ask_user_start_is_not_a_waiting_question(self) -> None:
        session_id = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174021",
            json.dumps({"type": "assistant.message", "data": {"content": "ask"}})
            + "\n"
            + json.dumps(
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolName": "ask_user",
                        "arguments": {"message": "Approve?"},
                    },
                }
            )
            + "\n",
        )

        measured = herdr_queue_runner.copilot_session_aic(session_id)

        self.assertFalse(measured.complete)
        self.assertEqual(measured.problems, ("no-usage-record@line:1",))

        # Control: a question with a usable call id is genuinely open.
        valid = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174024",
            json.dumps({"type": "assistant.message", "data": {"content": "ask"}})
            + "\n"
            + json.dumps(
                {
                    "type": "tool.execution_start",
                    "toolCallId": "ask_1",
                    "data": {
                        "toolName": "ask_user",
                        "arguments": {"message": "Approve?"},
                    },
                }
            )
            + "\n",
        )
        waiting = herdr_queue_runner.copilot_session_aic(valid)
        self.assertEqual(
            (waiting.aic, waiting.complete, waiting.unreadable, waiting.problems),
            (0.0, True, False, ()),
        )

    def test_aic_watched_cap_fails_closed_for_an_unresolved_session(self) -> None:
        agents = [_copilot_agent("atk-w1", "working", 3, None)]

        code, out, _ = self.run_watch(["atk-w1", "--aic-cap-watched", "4"], agents)

        self.assertEqual(code, 0)
        self.assertIsNone(out["aic"]["watched"]["aic"])
        alert = out["aic"]["alerts"]["watched"]
        self.assertEqual(alert["reason"], "unmeasured")
        self.assertTrue(alert["ack"].startswith("aic:watched:unmeasured:unmeasured:"))

        _, out, _ = self.run_watch(["atk-w1", "--aic-cap-agent", "4"], agents)
        self.assertEqual(out["aic"]["alerts"]["agent:atk-w1"]["reason"], "unmeasured")

    def test_aic_watched_totals_exclude_other_harnesses_and_dedup(self) -> None:
        session_id = self.copilot_session(
            "123e4567-e89b-12d3-a456-426614174015", _usage_record(1000000000) + "\n"
        )
        pi_session = self.session("pi-watch-2", [50.0])
        agents = [
            _copilot_agent("atk-a", "working", 3, session_id),
            _copilot_agent("atk-b", "working", 3, session_id),
            _pi_agent("atk-pi", "working", 3, pi_session),
        ]

        code, out, _ = self.run_watch(
            [
                "atk-a",
                "atk-b",
                "atk-pi",
                "--aic-cap-agent",
                "4",
                "--aic-cap-watched",
                "4",
            ],
            agents,
        )

        self.assertEqual(code, 124)
        # The pi agent is neither an AIC agent nor part of the AIC watched sum,
        # and the shared Copilot session counts once.
        self.assertEqual(set(out["aic"]["agents"]), {"atk-a", "atk-b"})
        self.assertEqual(out["aic"]["watched"]["aic"], 1.0)
        self.assertEqual(out["aic"]["watched"]["sessions"], 1)

        # No Copilot worker watched at all is a complete zero, never unmeasured.
        code, out, _ = self.run_watch(["atk-pi", "--aic-cap-watched", "4"], agents)
        self.assertEqual(code, 124)
        self.assertEqual(
            (out["aic"]["watched"]["aic"], out["aic"]["watched"]["complete"]),
            (0.0, True),
        )

    # ── fail closed ─────────────────────────────────────────────────────────

    def test_agent_without_session_path_is_unmeasured(self) -> None:
        code, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-agent", "4"], [_pi_agent("atk-w1", "working", 3, None)]
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            out["cost"]["alerts"]["agent:atk-w1"]["reason"], "unmeasured"
        )
        self.assertIsNone(out["cost"]["agents"]["atk-w1"]["session"])

    def test_interior_corruption_is_unmeasured_but_torn_tail_is_not(self) -> None:
        torn = self.session("torn", [1.0], tail='\n{"type": "mess')
        code, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-agent", "4"], [_pi_agent("atk-w1", "working", 3, torn)]
        )
        self.assertEqual(code, 124)
        self.assertTrue(out["cost"]["agents"]["atk-w1"]["complete"])

        bad = self.sessions / "--proj--" / "bad.jsonl"
        bad.write_text("garbage\n" + _assistant(1.0) + "\n")
        code, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-agent", "4"],
            [_pi_agent("atk-w1", "working", 3, str(bad))],
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            out["cost"]["alerts"]["agent:atk-w1"]["reason"], "unmeasured"
        )

    def test_known_overspend_beats_incompleteness(self) -> None:
        bad = self.sessions / "--proj--" / "bad.jsonl"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("garbage\n" + _assistant(9.0) + "\n")
        _, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-agent", "4"],
            [_pi_agent("atk-w1", "working", 3, str(bad))],
        )
        alert = out["cost"]["alerts"]["agent:atk-w1"]
        self.assertEqual((alert["reason"], alert["usd"]), ("over_cap", 9.0))

    def test_acked_incomplete_over_cap_still_gets_reminders(self) -> None:
        bad = self.sessions / "--proj--" / "bad.jsonl"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("garbage\n" + _assistant(9.0) + "\n")
        agents = [_pi_agent("atk-w1", "working", 3, str(bad))]
        argv = ["atk-w1", "--cost-cap-agent", "4", "--cost-remind-s", "600"]
        _, out, _ = self.run_watch(argv, agents)
        token = out["cost"]["alerts"]["agent:atk-w1"]["ack"]
        self.assertEqual(self.run_watch([*argv, "--ack-cost", token], agents)[0], 124)
        self.now = COST_NOW + timedelta(seconds=600)
        code, out, _ = self.run_watch(argv, agents)
        self.assertEqual(code, 0)
        self.assertEqual(out["cost"]["alerts"]["agent:atk-w1"]["reason"], "over_cap")

    def test_acked_unmeasured_re_alerts_after_remind_or_on_spend(self) -> None:
        bad = self.sessions / "--proj--" / "bad.jsonl"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("garbage\n" + _assistant(0.5) + "\n")
        agents = [_pi_agent("atk-w1", "working", 3, str(bad))]
        argv = ["atk-w1", "--cost-cap-agent", "4", "--cost-remind-s", "600"]
        _, out, _ = self.run_watch(argv, agents)
        token = out["cost"]["alerts"]["agent:atk-w1"]["ack"]
        code, out, _ = self.run_watch([*argv, "--ack-cost", token], agents)
        self.assertEqual(code, 124)

        # Unobservable spend: the measurement never moves, the reminder fires.
        self.now = COST_NOW + timedelta(seconds=599)
        self.assertEqual(self.run_watch(argv, agents)[0], 124)
        self.now = COST_NOW + timedelta(seconds=600)
        code, out, _ = self.run_watch(argv, agents)
        self.assertEqual(code, 0)
        self.assertEqual(
            out["cost"]["alerts"]["agent:atk-w1"]["reason"], "unmeasured"
        )

        # Acking unmeasured never suppresses a later over_cap.
        self.now = COST_NOW
        bad.write_text("garbage\n" + _assistant(4.0) + "\n")
        _, out, _ = self.run_watch(argv, agents)
        self.assertEqual(out["cost"]["alerts"]["agent:atk-w1"]["reason"], "over_cap")

    def test_overflow_is_json_safe_and_ackable_by_reminder(self) -> None:
        s = self.session("w1", [1.7e308, 1.7e308])
        agents = [_pi_agent("atk-w1", "working", 3, s)]
        argv = ["atk-w1", "--cost-cap-agent", "4", "--cost-remind-s", "600"]
        code, out, _ = self.run_watch(argv, agents)  # json.loads would choke on Infinity
        alert = out["cost"]["alerts"]["agent:atk-w1"]
        self.assertEqual((alert["reason"], alert["usd"]), ("over_cap", None))
        code, out, _ = self.run_watch([*argv, "--ack-cost", alert["ack"]], agents)
        self.assertEqual(code, 124)
        self.now = COST_NOW + timedelta(seconds=600)
        self.assertEqual(self.run_watch(argv, agents)[0], 0)

    # ── daily total ─────────────────────────────────────────────────────────

    def test_total_counts_unwatched_sessions_and_rearms_next_day(self) -> None:
        mine = self.session("w1", [1.0])
        self.session("someone-else", [3.0])
        agents = [_pi_agent("atk-w1", "working", 3, mine)]
        code, out, _ = self.run_watch(["atk-w1", "--cost-cap-total", "4"], agents)
        self.assertEqual(code, 0)
        self.assertEqual(out["cost"]["total"]["usd"], 4.0)
        self.assertEqual(out["cost"]["agents"], {})  # no agent cap set
        alert = out["cost"]["alerts"]["total"]
        code, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-total", "4", "--ack-cost", alert["ack"]], agents
        )
        self.assertEqual(code, 124)

        # Next day: yesterday's messages fall out of the window entirely.
        self.now = COST_NOW + timedelta(days=1)
        code, out, _ = self.run_watch(["atk-w1", "--cost-cap-total", "4"], agents)
        self.assertEqual(code, 124)
        self.assertEqual(out["cost"]["day"], "2026-10-16")
        self.assertEqual(out["cost"]["total"]["usd"], 0.0)

    def test_total_ack_does_not_carry_into_a_new_day(self) -> None:
        self.session("a", [5.0])
        agents = [_agent("atk-w1", "working", 3)]
        _, out, _ = self.run_watch(["atk-w1", "--cost-cap-total", "4"], agents)
        token = out["cost"]["alerts"]["total"]["ack"]
        self.run_watch(["atk-w1", "--cost-cap-total", "4", "--ack-cost", token], agents)
        self.now = COST_NOW + timedelta(days=1)
        path = self.sessions / "--proj--" / "a.jsonl"
        path.write_text(_assistant(5.0, ts="2026-10-16T12:00:00Z") + "\n")
        os.utime(path, (self.now.timestamp(), self.now.timestamp()))
        code, out, _ = self.run_watch(["atk-w1", "--cost-cap-total", "4"], agents)
        self.assertEqual(code, 0)
        self.assertEqual(out["cost"]["alerts"]["total"]["reason"], "over_cap")

    def test_incomplete_total_alerts(self) -> None:
        path = self.sessions / "--proj--" / "x.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("garbage\n")
        code, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-total", "4"], [_agent("atk-w1", "working", 3)]
        )
        self.assertEqual(code, 0)
        self.assertEqual(out["cost"]["alerts"]["total"]["reason"], "incomplete")
        self.assertFalse(out["cost"]["total"]["complete"])

    def test_agent_named_total_does_not_collide(self) -> None:
        s = self.session("w1", [5.0])
        _, out, _ = self.run_watch(
            ["total", "--cost-cap-total", "4", "--cost-cap-agent", "4"],
            [_pi_agent("total", "working", 3, s)],
        )
        self.assertEqual(set(out["cost"]["alerts"]), {"total", "agent:total"})
        token = out["cost"]["alerts"]["agent:total"]["ack"]
        code, out, _ = self.run_watch(
            ["total", "--cost-cap-total", "4", "--cost-cap-agent", "4",
             "--ack-cost", token],
            [_pi_agent("total", "working", 3, s)],
        )
        self.assertEqual(set(out["cost"]["alerts"]), {"total"})

    def test_local_midnight_across_dst_transitions(self) -> None:
        with mock.patch.dict(os.environ, {"TZ": "America/New_York"}):
            time.tzset()
            try:
                spring = herdr_queue_runner._local_midnight(
                    datetime(2026, 3, 8, 12, 0, tzinfo=UTC).astimezone()
                )
                fall = herdr_queue_runner._local_midnight(
                    datetime(2026, 11, 1, 18, 0, tzinfo=UTC).astimezone()
                )
            finally:
                os.environ["TZ"] = "UTC"
                time.tzset()
        # Midnight before each switch is still on the old offset.
        self.assertEqual(spring.astimezone(UTC), datetime(2026, 3, 8, 5, 0, tzinfo=UTC))
        self.assertEqual(fall.astimezone(UTC), datetime(2026, 11, 1, 4, 0, tzinfo=UTC))

    # ── watched aggregate ────────────────────────────────────────────────────

    def test_watched_counts_only_watched_sessions(self) -> None:
        mine = self.session("w1", [3.0, 1.5])
        self.session("someone-else", [3.0])  # unwatched: must not count
        agents = [_pi_agent("atk-w1", "working", 3, mine)]
        code, out, _ = self.run_watch(["atk-w1", "--cost-cap-watched", "4"], agents)
        self.assertEqual(code, 0)
        self.assertEqual(out["cost"]["watched"]["usd"], 4.5)
        self.assertEqual(out["cost"]["cap_watched"], 4.0)
        self.assertEqual(out["cost"]["alerts"]["watched"]["reason"], "over_cap")
        # --cost-cap-total, by contrast, still sums every session since midnight.
        code, out, _ = self.run_watch(["atk-w1", "--cost-cap-total", "4"], agents)
        self.assertEqual(out["cost"]["total"]["usd"], 7.5)

    def test_watched_agy_watcher_does_not_contribute_usd(self) -> None:
        s = self.session("w1", [1.0])
        agents = [
            _pi_agent("atk-w1", "working", 3, s),
            _agy_agent("atk-agy", "working", 3, "conv-1"),
        ]
        code, out, _ = self.run_watch(
            ["atk-w1", "atk-agy", "--cost-cap-watched", "4"], agents
        )
        self.assertEqual(code, 124)
        self.assertEqual(out["cost"]["watched"]["usd"], 1.0)
        self.assertTrue(out["cost"]["watched"]["complete"])

    def test_watched_non_pi_watcher_is_excluded_not_incomplete(self) -> None:
        s = self.session("w1", [1.0])
        agents = [
            _pi_agent("atk-w1", "working", 3, s),
            _agent("atk-other", "working", 3),
        ]
        code, out, _ = self.run_watch(
            ["atk-w1", "atk-other", "--cost-cap-watched", "4"], agents
        )
        self.assertEqual(code, 124)
        self.assertEqual(out["cost"]["watched"]["usd"], 1.0)
        self.assertTrue(out["cost"]["watched"]["complete"])

    def test_watched_unresolved_pi_worker_is_incomplete(self) -> None:
        agents = [
            _pi_agent("atk-w1", "working", 3, None),
            _pi_agent("atk-w2", "working", 3, None),
        ]
        code, out, _ = self.run_watch(
            ["atk-w1", "atk-w2", "--cost-cap-watched", "4"], agents
        )
        self.assertEqual(code, 0)
        self.assertEqual(out["cost"]["alerts"]["watched"]["reason"], "incomplete")
        self.assertFalse(out["cost"]["watched"]["complete"])

    def test_watched_mixed_resolved_and_unresolved_pi_is_incomplete(self) -> None:
        s = self.session("w1", [1.0])
        agents = [
            _pi_agent("atk-w1", "working", 3, s),
            _pi_agent("atk-w2", "working", 3, None),
        ]
        code, out, _ = self.run_watch(
            ["atk-w1", "atk-w2", "--cost-cap-watched", "4"], agents
        )
        self.assertEqual(code, 0)
        self.assertEqual(out["cost"]["watched"]["usd"], 1.0)
        self.assertEqual(out["cost"]["alerts"]["watched"]["reason"], "incomplete")
        self.assertFalse(out["cost"]["watched"]["complete"])

    def test_watched_no_pi_workers_is_zero_complete(self) -> None:
        agents = [_agy_agent("atk-agy", "working", 3, "conv-1")]
        code, out, _ = self.run_watch(
            ["atk-agy", "--cost-cap-watched", "4"], agents
        )
        self.assertEqual(code, 124)
        self.assertEqual(out["cost"]["watched"]["usd"], 0.0)
        self.assertTrue(out["cost"]["watched"]["complete"])

    def test_watched_ack_rearms_on_membership_change(self) -> None:
        s1 = self.session("w1", [4.0])
        agents = [_pi_agent("atk-w1", "working", 3, s1)]
        code, out, _ = self.run_watch(["atk-w1", "--cost-cap-watched", "4"], agents)
        self.assertEqual(code, 0)
        token = out["cost"]["alerts"]["watched"]["ack"]
        # Acked: quiet while the watched set is unchanged.
        code, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-watched", "4", "--ack-cost", token], agents
        )
        self.assertEqual(code, 124)
        # A new watched session changes the set -> re-alert at once.
        s2 = self.session("w2", [0.5])
        agents2 = [
            _pi_agent("atk-w1", "working", 3, s1),
            _pi_agent("atk-w2", "working", 3, s2),
        ]
        code, out, _ = self.run_watch(
            ["atk-w1", "atk-w2", "--cost-cap-watched", "4", "--ack-cost", token],
            agents2,
        )
        self.assertEqual(code, 0)
        self.assertIn("watched", out["cost"]["alerts"])

    def test_watched_ack_not_day_windowed(self) -> None:
        s = self.session("w1", [4.0])
        agents = [_pi_agent("atk-w1", "working", 3, s)]
        code, out, _ = self.run_watch(["atk-w1", "--cost-cap-watched", "4"], agents)
        token = out["cost"]["alerts"]["watched"]["ack"]
        self.run_watch(
            ["atk-w1", "--cost-cap-watched", "4", "--ack-cost", token], agents
        )
        # Next day, same watched set: the ack still holds (not day-windowed).
        self.now = COST_NOW + timedelta(days=1)
        code, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-watched", "4", "--ack-cost", token], agents
        )
        self.assertEqual(code, 124)

    def test_watched_ack_needs_the_flag(self) -> None:
        agents = [_agent("atk-w1", "working", 3)]
        code, _, err = self.run_watch(
            ["atk-w1", "--ack-cost", "cost:watched:over_cap:4.0:-:-:2026-10-15"],
            agents,
        )
        self.assertEqual(code, 2)
        self.assertIn("cost-cap-watched", err)

    def test_watched_non_cost_tokens_refused(self) -> None:
        agents = [_agent("atk-w1", "working", 3)]
        code, _, _ = self.run_watch(
            [
                "atk-w1",
                "--cost-cap-watched",
                "4",
                "--ack-cost",
                "call:watched:over_cap:4.0:-:-:2026-10-15",
            ],
            agents,
        )
        self.assertEqual(code, 2)

    def test_watched_duplicate_paths_count_once(self) -> None:
        s = self.session("w1", [4.0])
        agents = [
            _pi_agent("atk-w1", "working", 3, s),
            _pi_agent("atk-w2", "working", 3, s),
        ]
        code, out, _ = self.run_watch(
            ["atk-w1", "atk-w2", "--cost-cap-watched", "4"], agents
        )
        self.assertEqual(code, 0)
        self.assertEqual(out["cost"]["watched"]["usd"], 4.0)

    def test_watched_overflow_reports_over_cap(self) -> None:
        s = self.session("w1", [1.7e308, 1.7e308])
        agents = [_pi_agent("atk-w1", "working", 3, s)]
        code, out, _ = self.run_watch(["atk-w1", "--cost-cap-watched", "4"], agents)
        self.assertEqual(code, 0)
        self.assertEqual(out["cost"]["alerts"]["watched"]["reason"], "over_cap")
        self.assertIsNone(out["cost"]["watched"]["usd"])

    def test_watched_cross_session_overflow_is_json_safe(self) -> None:
        s1 = self.session("w1", [1.7e308])
        s2 = self.session("w2", [1.7e308])
        agents = [
            _pi_agent("atk-w1", "working", 3, s1),
            _pi_agent("atk-w2", "working", 3, s2),
        ]
        code, out, _ = self.run_watch(
            ["atk-w1", "atk-w2", "--cost-cap-watched", "4"], agents
        )
        self.assertEqual(code, 0)
        alert = out["cost"]["alerts"]["watched"]
        self.assertEqual(alert["reason"], "over_cap")
        self.assertIsNone(alert["usd"])  # not Infinity
        self.assertFalse(out["cost"]["watched"]["complete"])

    def test_watched_unreadable_session_is_incomplete(self) -> None:
        bad = self.sessions / "--proj--" / "bad.jsonl"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("garbage\n" + _assistant(1.0) + "\n")
        agents = [_pi_agent("atk-w1", "working", 3, str(bad))]
        code, out, _ = self.run_watch(["atk-w1", "--cost-cap-watched", "4"], agents)
        self.assertEqual(code, 0)
        self.assertEqual(out["cost"]["alerts"]["watched"]["reason"], "incomplete")
        self.assertFalse(out["cost"]["watched"]["complete"])

    # ── compatibility and input validation ──────────────────────────────────

    def test_no_cap_flags_means_no_cost_key_and_no_new_state(self) -> None:
        s = self.session("w1", [50.0])
        code, out, _ = self.run_watch(["atk-w1"], [_pi_agent("atk-w1", "working", 3, s)])
        self.assertEqual(code, 124)
        self.assertNotIn("cost", out)
        self.assertNotIn("cost_acks", json.loads(self.state.read_text()))

    def test_settle_and_cost_alert_share_one_report(self) -> None:
        s = self.session("w1", [5.0])
        code, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-agent", "4"], [_pi_agent("atk-w1", "blocked", 7, s)]
        )
        self.assertEqual(out["attention"]["atk-w1"]["seq"], 7)
        self.assertIn("agent:atk-w1", out["cost"]["alerts"])

    def test_cost_acks_round_trip_and_old_state_loads(self) -> None:
        self.state.write_text('{"agents": {}, "membership": [], "pending_gone": []}')
        s = self.session("w1", [5.0])
        agents = [_pi_agent("atk-w1", "working", 3, s)]
        _, out, _ = self.run_watch(["atk-w1", "--cost-cap-agent", "4"], agents)
        token = out["cost"]["alerts"]["agent:atk-w1"]["ack"]
        self.run_watch(["atk-w1", "--cost-cap-agent", "4", "--ack-cost", token], agents)
        saved = json.loads(self.state.read_text())
        self.assertIn("agent:atk-w1", saved["cost_acks"])
        loaded = herdr_queue_runner._load_watch_state(self.state)
        self.assertEqual(loaded["cost_acks"], saved["cost_acks"])
        # The ack persists across runs.
        self.assertEqual(self.run_watch(["atk-w1", "--cost-cap-agent", "4"], agents)[0], 124)

    def test_corrupt_cost_acks_state_is_refused(self) -> None:
        self.state.write_text(
            '{"agents": {}, "membership": [], "pending_gone": [], "cost_acks": []}'
        )
        code, _, err = self.run_watch(
            ["atk-w1", "--cost-cap-agent", "4"], [_agent("atk-w1", "working", 3)]
        )
        self.assertEqual(code, 2)
        self.assertIn("cost_acks", err)

    def test_bad_cli_values_are_refused(self) -> None:
        cases = [
            ["--cost-cap-agent", "nan"],
            ["--cost-cap-agent", "inf"],
            ["--cost-cap-total", "0"],
            ["--cost-cap-total", "-1"],
            ["--cost-cap-agent", "4", "--cost-step", "0"],
            ["--cost-cap-agent", "4", "--cost-remind-s", "nan"],
            ["--ack-cost", "cost:total:over_cap:5.0:-:-:2026-10-15"],
            ["--cost-cap-total", "4", "--ack-cost", "cost:agent:x:over_cap:5.0:-:-:d"],
            ["--cost-cap-total", "4", "--ack-cost", "nonsense"],
            ["--cost-cap-total", "4", "--ack-cost", "cost:total:bogus:5.0:-:-:d"],
        ]
        for extra in cases:
            with self.subTest(extra=extra):
                code, _, _ = self.run_watch(
                    ["atk-w1", *extra], [_agent("atk-w1", "working", 3)]
                )
                self.assertEqual(code, 2)


def _copilot_event_log(*records: str) -> str:
    """One Copilot event-log body: each argument is one JSON record."""
    return "".join(record + "\n" for record in records)


def _copilot_user(content: str = "do the work", *, kind: str = "user.message") -> str:
    return json.dumps({"type": kind, "data": {"content": content}})


def _copilot_error(
    message: object = "You have exceeded your monthly quota",
    *,
    data: object | None = None,
) -> str:
    payload = (
        data
        if data is not None
        else {"errorType": "quota", "message": message, "statusCode": 402}
    )
    return json.dumps(
        {
            "type": "session.error",
            "data": payload,
            "id": "2df20506-09f5-41a2-b1d4-79c716ead3ae",
            "timestamp": "2026-12-08T16:37:42.315Z",
        }
    )


class WatchCopilotTurnErrorTests(unittest.TestCase):
    """`watch`: a Copilot `session.error` after its last user turn is a failure."""

    session_id = "123e4567-e89b-12d3-a456-426614174010"

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = self.tmp / "watch.json"

    def events(self, *records: str, session: str | None = None) -> str:
        ident = session or self.session_id
        directory = Path.home() / ".copilot" / "session-state" / ident
        directory.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, directory, True)
        (directory / "events.jsonl").write_text(_copilot_event_log(*records))
        return ident

    def events_body(self, body: str, session: str | None = None) -> str:
        """Write an exact (possibly unterminated) log body."""
        ident = session or self.session_id
        directory = Path.home() / ".copilot" / "session-state" / ident
        directory.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, directory, True)
        (directory / "events.jsonl").write_text(body)
        return ident

    def run_watch(
        self, agents: list[dict[str, object]], *extra: str
    ) -> tuple[int, dict[str, object], str]:
        fake = WatchFakeHerdr([agents])
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            sys.argv = [
                "herdr_queue_runner.py",
                "watch",
                *(a["name"] for a in agents),
                *extra,
                "--state",
                str(self.state),
                "--timeout-s",
                "0",
            ]
            out, err = io.StringIO(), io.StringIO()
            code = 0
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    herdr_queue_runner.main()
            except SystemExit as exc:
                code = int(exc.code or 0)
        text = out.getvalue()
        return code, (json.loads(text) if text.strip() else {}), err.getvalue()

    def test_error_after_last_user_turn_reports_failed_not_done(self) -> None:
        session = self.events(_copilot_user(), _copilot_error())
        agents = [_copilot_agent("atk-w1", "done", 5, session)]

        code, out, _ = self.run_watch(agents)

        self.assertEqual(code, 0)
        self.assertEqual(out["attention"]["atk-w1"], {"status": "failed", "seq": 5})
        entry = out["errors"]["atk-w1"]
        self.assertEqual(entry["message"], "You have exceeded your monthly quota")
        self.assertEqual(entry["type"], "quota")
        self.assertTrue(entry["ack"].startswith("error:atk-w1:"))

    def test_later_user_turn_clears_the_error(self) -> None:
        session = self.events(_copilot_user(), _copilot_error())
        agents = [_copilot_agent("atk-w1", "done", 5, session)]
        code, out, _ = self.run_watch(agents)
        self.assertEqual(code, 0)  # positive control: the error was reported
        self.assertEqual(sorted(out.get("errors", {})), ["atk-w1"])

        for boundary in ("user.message", "user.message.renamed"):
            with self.subTest(boundary=boundary):
                self.events(_copilot_user(), _copilot_error(), _copilot_user(kind=boundary))
                self.state.unlink(missing_ok=True)
                code, out, _ = self.run_watch(agents)
                self.assertNotIn("errors", out)
                self.assertEqual(out["attention"]["atk-w1"], {"status": "done", "seq": 5})

    def test_unparseable_error_payload_is_reported_without_rewriting_the_pane(self) -> None:
        for bad_record in (
            _copilot_error(message=None),
            _copilot_error(data="boom"),
            _copilot_error(message="  "),
        ):
            with self.subTest(record=bad_record):
                session = self.events(_copilot_user(), bad_record)
                self.state.unlink(missing_ok=True)
                agents = [_copilot_agent("atk-w1", "working", 5, session)]

                code, out, _ = self.run_watch(agents)

                self.assertEqual(code, 0)
                self.assertEqual(out["attention"], {})
                self.assertEqual(sorted(out.get("errors", {})), ["atk-w1"])
                entry = out["errors"]["atk-w1"]
                self.assertIsNone(entry["message"])
                self.assertEqual(entry["problems"], ["unparseable-error@line:2"])

    def test_ack_silences_the_error_and_the_acked_turns_done_status(self) -> None:
        session = self.events(_copilot_user(), _copilot_error())
        agents = [_copilot_agent("atk-w1", "done", 5, session)]
        _, out, _ = self.run_watch(agents)
        self.assertEqual(sorted(out.get("errors", {})), ["atk-w1"])
        token = out["errors"]["atk-w1"]["ack"]

        code, out, _ = self.run_watch(agents, "--ack-error", token)

        self.assertEqual(code, 124)
        self.assertEqual(out["attention"], {})
        self.assertNotIn("errors", out)
        self.assertEqual(json.loads(self.state.read_text())["agents"]["atk-w1"]["error_ack"]["identity"], token.rsplit(":", 1)[1])

    def test_ack_of_a_working_failure_does_not_leak_a_later_done(self) -> None:
        session = self.events(_copilot_user(), _copilot_error())
        _, out, _ = self.run_watch([_copilot_agent("atk-w1", "working", 5, session)])
        self.assertEqual(out["attention"].get("atk-w1"), {"status": "failed", "seq": 5})
        token = out["errors"]["atk-w1"]["ack"]

        # The same dead turn finally settles to done at a higher seq.
        code, out, _ = self.run_watch(
            [_copilot_agent("atk-w1", "done", 6, session)], "--ack-error", token
        )

        self.assertEqual(code, 124)
        self.assertEqual(out["attention"], {})
        self.assertNotIn("errors", out)

    def test_acked_error_does_not_hide_a_later_blocked_status(self) -> None:
        session = self.events(_copilot_user(), _copilot_error())
        done = [_copilot_agent("atk-w1", "done", 5, session)]
        _, out, _ = self.run_watch(done)
        self.assertEqual(sorted(out.get("errors", {})), ["atk-w1"])
        token = out["errors"]["atk-w1"]["ack"]

        code, out, _ = self.run_watch(
            [_copilot_agent("atk-w1", "blocked", 9, session)], "--ack-error", token
        )

        self.assertEqual(code, 0)
        self.assertEqual(out["attention"]["atk-w1"], {"status": "blocked", "seq": 9})
        self.assertNotIn("errors", out)

    def test_newer_error_re_reports_after_an_ack(self) -> None:
        session = self.events(_copilot_user(), _copilot_error())
        agents = [_copilot_agent("atk-w1", "done", 5, session)]
        _, out, _ = self.run_watch(agents)
        self.assertEqual(sorted(out.get("errors", {})), ["atk-w1"])
        token = out["errors"]["atk-w1"]["ack"]

        self.events(_copilot_user(), _copilot_error(), _copilot_error("another"))
        code, out, _ = self.run_watch(agents, "--ack-error", token)

        self.assertEqual(code, 0)
        self.assertEqual(out["errors"]["atk-w1"]["message"], "another")

    def test_malformed_ack_error_token_is_refused(self) -> None:
        session = self.events(_copilot_user(), _copilot_error())
        agents = [_copilot_agent("atk-w1", "done", 5, session)]
        _, out, _ = self.run_watch(agents)
        self.assertEqual(sorted(out.get("errors", {})), ["atk-w1"])
        good = out["errors"]["atk-w1"]["ack"]

        for token in (
            "nonsense",
            "cost:atk-w1:-",
            "error:atk-w1:",
            "error::x:y",
            "error:atk-w1:bogus:bogus",
            "error:atk-w1:0123456789abcdef:not-a-digest",
        ):
            with self.subTest(token=token):
                code, _, _ = self.run_watch(agents, "--ack-error", token)
                self.assertEqual(code, 2)

        # Positive control: the flag is known, and a reported token is accepted.
        code, _, _ = self.run_watch(agents, "--ack-error", good)
        self.assertEqual(code, 124)

    def test_non_copilot_agent_is_never_read(self) -> None:
        # The codex record names a codex session, the pane has a *stale* Copilot
        # launch row pointing at a log with a real error, and a pi worker sits
        # beside them: only the Copilot agent may be read.
        session = self.events(_copilot_user(), _copilot_error())
        log = Path.home() / ".agent-toolkit" / "data" / "launch_log.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, log.parent.parent, True)
        log.write_text(
            json.dumps(
                {
                    "pane": "pane-codex",
                    "worker_harness": "copilot",
                    "worker_session": session,
                }
            )
            + "\n"
        )
        codex = _agent("atk-codex", "done", 4)
        codex["agent"] = "codex"
        codex["pane_id"] = "pane-codex"
        codex["agent_session"] = {
            "agent": "codex",
            "kind": "session",
            "value": "some-codex-rollout",
        }
        copilot = _copilot_agent("atk-w1", "done", 5, session)
        pi_worker = _pi_agent("atk-pi", "done", 6, str(self.tmp / "pi-session.jsonl"))
        (self.tmp / "pi-session.jsonl").write_text("")
        agents = [copilot, codex, pi_worker]

        code, out, _ = self.run_watch(agents)

        self.assertEqual(code, 0)
        self.assertEqual(sorted(out.get("errors", {})), ["atk-w1"])
        self.assertEqual(out["attention"]["atk-codex"], {"status": "done", "seq": 4})
        self.assertIn("atk-pi", out["attention"])

    def test_legacy_state_without_error_ack_still_loads(self) -> None:
        session = self.events(_copilot_user(), _copilot_error())
        self.state.write_text(
            json.dumps(
                {
                    "agents": {
                        "atk-w1": {
                            "acked_seq": 0,
                            "first_seen_at": 1.0,
                            "ever_working": True,
                        }
                    },
                    "membership": ["atk-w1"],
                    "pending_gone": [],
                }
            )
        )

        code, out, _ = self.run_watch([_copilot_agent("atk-w1", "done", 5, session)])

        self.assertEqual(code, 0)
        self.assertEqual(sorted(out.get("errors", {})), ["atk-w1"])

    def test_unreadable_log_is_a_problem_not_a_failed_turn(self) -> None:
        session = self.events(_copilot_user(), _copilot_error())
        log = Path.home() / ".copilot" / "session-state" / session / "events.jsonl"
        log.unlink()
        log.mkdir()  # an established path this reader cannot open as a file
        agents = [_copilot_agent("atk-w1", "working", 5, session)]

        code, out, _ = self.run_watch(agents)

        self.assertEqual(code, 0)
        self.assertEqual(out["attention"], {})
        self.assertEqual(sorted(out.get("errors", {})), ["atk-w1"])
        entry = out["errors"]["atk-w1"]
        self.assertIsNone(entry["message"])
        self.assertEqual(entry["problems"], ["unreadable"])
        code, out, _ = self.run_watch(agents, "--ack-error", entry["ack"])
        self.assertEqual(code, 124)

    def test_pane_ack_alone_leaves_the_error_reporting(self) -> None:
        session = self.events(_copilot_user(), _copilot_error())
        agents = [_copilot_agent("atk-w1", "done", 5, session)]

        code, out, _ = self.run_watch(agents, "--ack", "atk-w1=5")

        # A pane ack acknowledges the pane status, not the dead turn: only
        # `--ack-error` clears the failure the log records.
        self.assertEqual(code, 0)
        self.assertEqual(out["attention"]["atk-w1"], {"status": "failed", "seq": 5})
        self.assertEqual(sorted(out.get("errors", {})), ["atk-w1"])

    def test_identical_error_on_a_later_line_re_reports_after_an_ack(self) -> None:
        session = self.events(_copilot_user(), _copilot_error())
        agents = [_copilot_agent("atk-w1", "done", 5, session)]
        _, out, _ = self.run_watch(agents)
        self.assertEqual(sorted(out.get("errors", {})), ["atk-w1"])
        token = out["errors"]["atk-w1"]["ack"]

        # Byte-identical error record, but on a later turn (and later line).
        self.events(
            _copilot_user(), _copilot_error(), _copilot_user(), _copilot_error()
        )
        code, out, _ = self.run_watch(agents, "--ack-error", token)

        self.assertEqual(code, 0)
        self.assertEqual(sorted(out.get("errors", {})), ["atk-w1"])

    def test_ack_is_bound_to_its_session(self) -> None:
        first = self.events(_copilot_user(), _copilot_error())
        agents = [_copilot_agent("atk-w1", "done", 5, first)]
        _, out, _ = self.run_watch(agents)
        self.assertEqual(sorted(out.get("errors", {})), ["atk-w1"])
        token = out["errors"]["atk-w1"]["ack"]

        relaunched = self.events(
            _copilot_user(), _copilot_error(), session=f"{self.session_id}-b"
        )
        code, out, _ = self.run_watch(
            [_copilot_agent("atk-w1", "done", 7, relaunched)], "--ack-error", token
        )

        self.assertEqual(code, 0)
        self.assertEqual(sorted(out.get("errors", {})), ["atk-w1"])

    def test_torn_final_line_is_not_read(self) -> None:
        # A complete error, then a second one whose final line is still being
        # written: the torn tail is ignored, so the reported failure is the
        # complete record, with no unparseable-problem from the half line.
        session = self.events_body(
            _copilot_user() + "\n" + _copilot_error() + "\n" + _copilot_error()[:-5]
        )

        code, out, _ = self.run_watch([_copilot_agent("atk-w1", "done", 5, session)])

        self.assertEqual(code, 0)
        entry = out["errors"]["atk-w1"]
        self.assertEqual(entry["message"], "You have exceeded your monthly quota")
        self.assertNotIn("problems", entry)

    @pytest.mark.regression(
        "copilot-turn-error-overflow-integer",
        "ValueError: Exceeds the limit (4300 digits) for integer string conversion: value has 5000 digits; use sys.set_int_max_str_digits() to increase the limit",
    )
    def test_turn_error_skips_an_overflowing_integer_record(self) -> None:
        # A literal integer beyond CPython's digit limit raises a plain
        # ValueError from ``json.loads``, not a JSONDecodeError. The error
        # before it stays the answer, and its ack identity is the persisted
        # value: it hashes line 2's text **including** its trailing newline.
        error = json.dumps(
            {
                "type": "session.error",
                "timestamp": "2026-12-09T00:00:00Z",
                "data": {"message": "boom", "errorType": "apiError"},
            }
        )
        overflow = '{"type": "session.usage_record", "data": {"n": ' + "9" * 5000 + "}}"
        previous_limit = sys.get_int_max_str_digits()
        sys.set_int_max_str_digits(4300)
        self.addCleanup(sys.set_int_max_str_digits, previous_limit)
        session = self.events_body(
            _copilot_user() + "\n" + error + "\n" + overflow + "\n"
        )

        result = herdr_queue_runner.copilot_turn_error(session)

        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.message, "boom")
        self.assertEqual(result.identity, "50d183ded5ef94df")

    def test_session_path_as_a_regular_file_is_unreadable(self) -> None:
        path = Path.home() / ".copilot" / "session-state" / self.session_id
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
        self.addCleanup(path.unlink)

        code, out, _ = self.run_watch(
            [_copilot_agent("atk-w1", "working", 5, self.session_id)]
        )

        self.assertEqual(code, 0)
        self.assertEqual(sorted(out.get("errors", {})), ["atk-w1"])
        self.assertEqual(out["errors"]["atk-w1"]["problems"], ["unreadable"])
        self.assertEqual(out["attention"], {})

    @pytest.mark.regression(
        "copilot-turn-error-renamed-type-is-no-failure",
        "AssertionError: unexpectedly None",
    )
    def test_turn_error_renamed_error_type_is_a_reading_problem(
        self,
    ) -> None:
        session = self.events(
            _copilot_user(),
            json.dumps(
                {
                    "type": "session.failure",
                    "data": {
                        "message": "quota exhausted",
                        "errorType": "quota",
                    },
                }
            ),
        )

        result = herdr_queue_runner.copilot_turn_error(session)

        self.assertIsNotNone(result)
        assert result is not None
        self.assertFalse(result.confirmed)
        self.assertIsNone(result.message)
        self.assertEqual(result.problems, ("unrecognised-error@line:2",))

        # Positive controls: empty and prompt-only logs still say no failure.
        empty = self.events(session=f"{self.session_id}-empty")
        prompt = self.events(_copilot_user(), session=f"{self.session_id}-prompt")
        self.assertIsNone(herdr_queue_runner.copilot_turn_error(empty))
        self.assertIsNone(herdr_queue_runner.copilot_turn_error(prompt))

    @pytest.mark.regression(
        "copilot-turn-error-later-rename-inherits-ack",
        "AssertionError: Tuples differ: () != ('unrecognised-error@line:3',)",
    )
    def test_turn_error_later_suspect_is_not_silenced_by_earlier_confirmed(
        self,
    ) -> None:
        confirmed = _copilot_event_log(_copilot_user(), _copilot_error())
        before = herdr_queue_runner.copilot_turn_error(
            self.events_body(confirmed, session=f"{self.session_id}-before")
        )
        session = self.events_body(
            confirmed
            + json.dumps(
                {
                    "type": "session.failure",
                    "data": {
                        "message": "quota exhausted",
                        "errorType": "quota",
                    },
                }
            )
            + "\n"
        )

        result = herdr_queue_runner.copilot_turn_error(session)

        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.problems, ("unrecognised-error@line:3",))
        self.assertIsNotNone(before)
        assert before is not None
        self.assertNotEqual(result.identity, before.identity)

        # The reverse order still reports the confirmed provider failure.
        reverse = self.events_body(
            json.dumps(
                {
                    "type": "session.failure",
                    "data": {"message": "old", "errorType": "quota"},
                }
            )
            + "\n"
            + confirmed,
            session=f"{self.session_id}-reverse",
        )
        confirmed_result = herdr_queue_runner.copilot_turn_error(reverse)
        self.assertIsNotNone(confirmed_result)
        assert confirmed_result is not None
        self.assertTrue(confirmed_result.confirmed)
        self.assertEqual(confirmed_result.message, "You have exceeded your monthly quota")

    @pytest.mark.regression(
        "copilot-error-ack-hides-later-renamed-error",
        "AssertionError: 124 != 0",
    )
    def test_ack_of_confirmed_error_does_not_hide_a_later_renamed_error(self) -> None:
        session = self.events(_copilot_user(), _copilot_error())
        agents = [_copilot_agent("atk-w1", "done", 5, session)]
        _, out, _ = self.run_watch(agents)
        token = out["errors"]["atk-w1"]["ack"]

        self.events_body(
            _copilot_event_log(_copilot_user(), _copilot_error())
            + json.dumps(
                {
                    "type": "session.failure",
                    "data": {
                        "message": "quota exhausted",
                        "errorType": "quota",
                    },
                }
            )
            + "\n"
        )

        code, out, _ = self.run_watch(agents, "--ack-error", token)

        self.assertEqual(code, 0)
        entry = out["errors"]["atk-w1"]
        self.assertEqual(entry["problems"], ["unrecognised-error@line:3"])
        self.assertIsNone(entry["message"])

    @pytest.mark.regression(
        "copilot-turn-error-renamed-start-failure-missed",
        "AssertionError: unexpectedly None",
    )
    def test_turn_error_renamed_start_failure_is_a_reading_problem(self) -> None:
        session = self.events(
            _copilot_user(),
            json.dumps(
                {
                    "type": "session.startup_failure",
                    "data": {
                        "message": "quota exhausted",
                        "errorType": "quota",
                    },
                }
            ),
        )

        result = herdr_queue_runner.copilot_turn_error(session)

        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.problems, ("unrecognised-error@line:2",))

        # Control: a recognised error is still a confirmed failure.
        confirmed = herdr_queue_runner.copilot_turn_error(
            self.events(_copilot_user(), _copilot_error(), session=f"{self.session_id}-ok")
        )
        self.assertIsNotNone(confirmed)
        assert confirmed is not None
        self.assertTrue(confirmed.confirmed)

    @pytest.mark.regression(
        "copilot-turn-error-renamed-boundary-keeps-old-error",
        "AssertionError: CopilotTurnError(message='You have exceeded your monthly quota', error_type='quota', at='2026-12-08T16:37:42.315Z', identity='658d65c35b84007a', problems=(), confirmed=True) is not None",
    )
    def test_turn_error_renamed_user_boundary_clears_a_failure(self) -> None:
        session = self.events(_copilot_error(), _copilot_user(kind="user.message_v2"))

        result = herdr_queue_runner.copilot_turn_error(session)

        self.assertIsNone(result)

        # Control: an error after that renamed boundary is still reported.
        later = herdr_queue_runner.copilot_turn_error(
            self.events(
                _copilot_user(kind="user.message_v2"),
                _copilot_error(),
                session=f"{self.session_id}-later",
            )
        )
        self.assertIsNotNone(later)
        assert later is not None
        self.assertTrue(later.confirmed)

    @pytest.mark.regression(
        "copilot-turn-error-info-warning-read-as-failure",
        "AssertionError: False is not true",
    )
    def test_turn_error_session_info_and_warning_are_not_failures(self) -> None:
        # Real Copilot logs carry these shapes; a confirmed error before them
        # must stay the answer instead of being replaced by a false alarm.
        session = self.events(
            _copilot_user(),
            _copilot_error(),
            json.dumps(
                {
                    "type": "session.info",
                    "data": {"infoType": "notice", "message": "worker started"},
                }
            ),
            json.dumps(
                {
                    "type": "session.warning",
                    "data": {
                        "message": "retrying",
                        "warningType": "network",
                    },
                }
            ),
        )

        result = herdr_queue_runner.copilot_turn_error(session)

        self.assertIsNotNone(result)
        assert result is not None
        self.assertTrue(result.confirmed)
        self.assertEqual(result.message, "You have exceeded your monthly quota")

    def test_corrupt_error_ack_in_state_is_refused(self) -> None:
        session = self.events(_copilot_user(), _copilot_error())
        self.state.write_text(
            json.dumps(
                {
                    "agents": {
                        "atk-w1": {
                            "acked_seq": 0,
                            "first_seen_at": 1.0,
                            "ever_working": True,
                            "error_ack": [],
                        }
                    },
                    "membership": [],
                    "pending_gone": [],
                }
            )
        )

        code, _, err = self.run_watch([_copilot_agent("atk-w1", "done", 5, session)])

        self.assertEqual(code, 2)
        self.assertIn("error_ack", err)


def _agy_agent(
    name: str, status: str, seq: int, db_path: Path | str | None
) -> dict[str, object]:
    rec = _agent(name, status, seq)
    rec["agent"] = "agy"
    if db_path is not None:
        rec["agent_session"] = {
            "agent": "agy",
            "source": "herdr:antigravity_cli",
            "value": str(db_path),
        }
    return rec


def _make_req_proto(req_id: str) -> bytes:
    val = req_id.encode("utf-8")
    f11 = bytes([(11 << 3) | 2, len(val)]) + val
    f4 = bytes([(4 << 3) | 2, len(f11)]) + f11
    f1 = bytes([(1 << 3) | 2, len(f4)]) + f4
    return f1


class WatchAgyCallsTests(unittest.TestCase):
    """`watch --call-cap-*` and `--elapsed-cap-*`: agy call count and fallback elapsed caps."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "watch.json"
        self.dbs = self.tmp / "dbs"
        self.dbs.mkdir(parents=True, exist_ok=True)
        self.now = COST_NOW
        env = mock.patch.dict(os.environ, {"TZ": "UTC"})
        env.start()
        time.tzset()
        self.addCleanup(env.stop)
        self.addCleanup(time.tzset)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def db(self, name: str, req_ids: list[str | bytes]) -> Path:
        path = self.dbs / f"{name}.db"
        con = sqlite3.connect(path)
        cur = con.cursor()
        cur.execute(
            "CREATE TABLE IF NOT EXISTS gen_metadata (idx integer primary key, data blob)"
        )
        cur.execute("DELETE FROM gen_metadata")
        for idx, item in enumerate(req_ids, 1):
            blob = item if isinstance(item, bytes) else _make_req_proto(item)
            cur.execute(
                "INSERT INTO gen_metadata (idx, data) VALUES (?, ?)", (idx, blob)
            )
        con.commit()
        con.close()
        return path

    def run_watch(
        self, argv: list[str], agents: list[dict[str, object]]
    ) -> tuple[int, dict[str, object], str]:
        fake = WatchFakeHerdr([agents])
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.object(
                herdr_queue_runner.time, "time", lambda: self.now.timestamp()
            ),
            mock.patch.object(herdr_queue_runner, "_watch_now", lambda: self.now),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            sys.argv = [
                "herdr_queue_runner.py",
                "watch",
                *argv,
                "--state",
                str(self.state),
                "--timeout-s",
                "0",
            ]
            out, err = io.StringIO(), io.StringIO()
            code = 0
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    herdr_queue_runner.main()
            except SystemExit as e:
                code = int(e.code or 0)
        text = out.getvalue()
        return code, (json.loads(text) if text.strip() else {}), err.getvalue()

    def test_agent_over_call_cap_alerts_and_ack_snoozes(self) -> None:
        db_path = self.db("w1", ["req-1", "req-2", "req-3", "req-4", "req-5"])
        agents = [_agy_agent("atk-w1", "working", 3, db_path)]
        code, out, _ = self.run_watch(["atk-w1", "--call-cap-agent", "4"], agents)
        self.assertEqual(code, 0)
        alert = out["calls"]["alerts"]["agent:atk-w1"]
        self.assertEqual(
            (alert["reason"], alert["calls"], alert["unit"]),
            ("over_cap", 5, "calls"),
        )
        token = alert["ack"]
        self.assertTrue(token.startswith("call:agent:atk-w1:over_cap:5:"))

        # Level-triggered: still reported until acked
        code, out2, _ = self.run_watch(["atk-w1", "--call-cap-agent", "4"], agents)
        self.assertEqual(out2["calls"]["alerts"]["agent:atk-w1"]["ack"], token)

        # Acked: quiet while call count stays at 5
        code, out, _ = self.run_watch(
            ["atk-w1", "--call-cap-agent", "4", "--ack-cost", token], agents
        )
        self.assertEqual(code, 124)
        self.assertEqual(out["calls"]["alerts"], {})

        # New call added (total 6): re-alerts!
        self.db("w1", ["req-1", "req-2", "req-3", "req-4", "req-5", "req-6"])
        code, out, _ = self.run_watch(
            ["atk-w1", "--call-cap-agent", "4", "--ack-cost", token], agents
        )
        self.assertEqual(code, 0)
        self.assertEqual(out["calls"]["alerts"]["agent:atk-w1"]["calls"], 6)

    @pytest.mark.regression(
        "watch-call-cap-follows-launch-recorded-agy-session",
        "AssertionError: 0 != 124 :",
    )
    def test_call_cap_follows_the_launch_recorded_session(self) -> None:
        worker_db = self.db("worker", ["req-1"])
        probe_db = self.db("probe", [f"req-{i}" for i in range(2, 7)])
        log = herdr_queue_runner.launch_log_file()
        self.addCleanup(lambda: log.unlink(missing_ok=True))
        herdr_queue_runner.cli_common.append_jsonl(
            log,
            {
                "pane": "w:p1",
                "worker_harness": "agy",
                "worker_session": str(worker_db),
            },
            on_error="raise",
        )
        rec = _agy_agent("atk-w1", "working", 3, probe_db)
        rec["pane_id"] = "w:p1"
        code, out, err = self.run_watch(
            ["atk-w1", "--call-cap-agent", "4"], [rec]
        )
        self.assertEqual(code, 124, out)
        measured = out["calls"]["agents"]["atk-w1"]
        self.assertEqual(measured["session"], str(worker_db))
        self.assertEqual(measured["calls"], 1)
        self.assertTrue(measured["complete"])
        self.assertEqual(out["calls"]["alerts"], {})

    @pytest.mark.regression(
        "watch-total-call-cap-drops-cached-probe-session",
        "AssertionError: 7 != 4",
    )
    def test_total_call_cap_drops_a_prior_child_session_snapshot(self) -> None:
        worker_db = self.db("worker", ["req-1", "req-2"])
        probe_db = self.db("probe", [f"req-p{i}" for i in range(1, 6)])
        other_db = self.db("other", ["req-o1", "req-o2"])
        log = herdr_queue_runner.launch_log_file()
        log.unlink(missing_ok=True)
        self.addCleanup(lambda: log.unlink(missing_ok=True))
        rec = _agy_agent("atk-w1", "working", 3, probe_db)
        rec["pane_id"] = "w:p1"
        other = _agy_agent("atk-w2", "working", 3, other_db)
        other["pane_id"] = "w:p2"

        def install_launch_on_second_poll(poll: int) -> None:
            if poll == 2:
                herdr_queue_runner.cli_common.append_jsonl(
                    log,
                    {
                        "pane": "w:p1",
                        "worker_harness": "agy",
                        "worker_session": str(worker_db),
                    },
                    on_error="raise",
                )

        ticks = iter(range(1_000))
        with (
            mock.patch.object(
                herdr_queue_runner,
                "herdr",
                WatchFakeHerdr(
                    [[rec, other], [rec]],
                    on_poll=install_launch_on_second_poll,
                ),
            ),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.object(
                herdr_queue_runner.time, "monotonic", lambda: float(next(ticks))
            ),
            mock.patch.object(
                herdr_queue_runner.time, "time", lambda: self.now.timestamp()
            ),
            mock.patch.object(herdr_queue_runner, "_watch_now", lambda: self.now),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            sys.argv = [
                "herdr_queue_runner.py",
                "watch",
                "atk-w1",
                "atk-w2",
                "--call-cap-total",
                "10",
                "--state",
                str(self.state),
                "--timeout-s",
                "2",
                "--poll-s",
                "0",
            ]
            out, err = io.StringIO(), io.StringIO()
            code = 0
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    herdr_queue_runner.main()
            except SystemExit as exc:
                code = int(exc.code or 0)
        self.assertEqual(code, 0, err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["calls"]["total"]["calls"], 4)
        self.assertEqual(payload["calls"]["alerts"], {})
        self.assertEqual(payload["gone"], ["atk-w2"])

    def test_agent_unmeasured_when_db_missing(self) -> None:
        missing_db = self.dbs / "missing.db"
        agents = [_agy_agent("atk-w1", "working", 3, missing_db)]
        code, out, _ = self.run_watch(["atk-w1", "--call-cap-agent", "4"], agents)
        self.assertEqual(code, 0)
        alert = out["calls"]["alerts"]["agent:atk-w1"]
        self.assertEqual((alert["reason"], alert["unit"]), ("unmeasured", "calls"))

    def test_agent_incomplete_when_db_corrupt_row(self) -> None:
        db_path = self.db("w1", ["req-1", b"not-a-proto"])
        agents = [_agy_agent("atk-w1", "working", 3, db_path)]
        code, out, _ = self.run_watch(["atk-w1", "--call-cap-agent", "4"], agents)
        self.assertEqual(code, 0)
        alert = out["calls"]["alerts"]["agent:atk-w1"]
        self.assertEqual((alert["reason"], alert["calls"]), ("incomplete", 1))

    @pytest.mark.regression(
        "agy-call-cap-failed-ro-open-never-reopens-rw",
        "AssertionError: 2 != 1 : no second connection after ro open fails",
    )
    def test_failed_read_only_open_reports_unmeasured_without_fallback(self) -> None:
        db_path = self.db("w1", ["req-1"])
        agents = [_agy_agent("atk-w1", "working", 3, db_path)]
        ro_uri = f"file:{db_path}?mode=ro"
        real_connect = sqlite3.connect
        attempts: list[tuple[str, bool]] = []

        def fail_fixture_ro(
            target: str | Path, *args: object, **kwargs: object
        ) -> sqlite3.Connection:
            uri = kwargs.get("uri") is True
            attempts.append((str(target), uri))
            if str(target) == ro_uri and uri:
                raise sqlite3.OperationalError("simulated read-only open failure")
            return real_connect(target, *args, **kwargs)

        # sqlite3 is a shared module: the patch is process-global, so the fixture
        # is built first and the working-status worker never reaches watch's own
        # later agy connect.
        with mock.patch.object(
            herdr_queue_runner.analyze_sessions.sqlite3, "connect", fail_fixture_ro
        ):
            code, out, _ = self.run_watch(
                ["atk-w1", "--call-cap-agent", "4"], agents
            )

        self.assertEqual(
            len(attempts),
            1,
            "no second connection after ro open fails",
        )
        self.assertEqual(
            attempts, [(ro_uri, True)], "only the fixture's mode=ro open"
        )
        alert = out["calls"]["alerts"]["agent:atk-w1"]
        self.assertEqual(
            (alert["reason"], alert["calls"], alert["unit"]),
            ("unmeasured", None, "calls"),
        )
        self.assertEqual(code, 0)

    def test_elapsed_cap_fallback_only_on_unreadable_db(self) -> None:
        missing_db = self.dbs / "missing.db"
        agents = [_agy_agent("atk-w1", "working", 3, missing_db)]

        # First run records first_seen_at in state
        self.run_watch(
            ["atk-w1", "--call-cap-agent", "4", "--elapsed-cap-agent", "10"], agents
        )

        # Advance time by 15 seconds
        self.now = self.now + timedelta(seconds=15)
        code, out, _ = self.run_watch(
            ["atk-w1", "--call-cap-agent", "4", "--elapsed-cap-agent", "10"], agents
        )
        self.assertEqual(code, 0)
        self.assertIn("elapsed", out)
        elapsed_alert = out["elapsed"]["alerts"]["agent:atk-w1"]
        self.assertEqual(
            (elapsed_alert["reason"], elapsed_alert["unit"]),
            ("over_cap", "seconds"),
        )
        self.assertGreaterEqual(elapsed_alert["seconds"], 10.0)

        # If DB is readable but incomplete, elapsed cap does NOT fire as fallback
        db_path = self.db("w2", ["req-1", b"corrupt"])
        agents2 = [_agy_agent("atk-w2", "working", 3, db_path)]
        self.run_watch(
            ["atk-w2", "--call-cap-agent", "4", "--elapsed-cap-agent", "10"], agents2
        )
        self.now = self.now + timedelta(seconds=15)
        code, out, _ = self.run_watch(
            ["atk-w2", "--call-cap-agent", "4", "--elapsed-cap-agent", "10"], agents2
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            out["calls"]["alerts"]["agent:atk-w2"]["reason"], "incomplete"
        )
        self.assertEqual(out.get("elapsed", {}).get("alerts", {}), {})

    def test_total_call_cap_deduplicates_and_alerts(self) -> None:
        db1 = self.db("w1", ["req-1", "req-2"])
        db2 = self.db("w2", ["req-2", "req-3"])
        agents = [
            _agy_agent("atk-w1", "working", 3, db1),
            _agy_agent("atk-w2", "working", 3, db2),
        ]
        code, out, _ = self.run_watch(
            ["atk-w1", "atk-w2", "--call-cap-total", "3"], agents
        )
        self.assertEqual(code, 0)
        self.assertEqual(out["calls"]["total"]["calls"], 3)
        self.assertIn("total", out["calls"]["alerts"])
        self.assertEqual(out["calls"]["alerts"]["total"]["reason"], "over_cap")

    def test_invalid_cli_arguments_refused(self) -> None:
        cases = [
            ["--call-cap-agent", "0"],
            ["--call-cap-agent", "-1"],
            ["--call-cap-agent", "abc"],
            ["--call-cap-total", "0"],
            ["--elapsed-cap-agent", "0"],
            ["--elapsed-cap-agent", "-5"],
            ["--elapsed-cap-total", "inf"],
        ]
        for extra in cases:
            with self.subTest(extra=extra):
                code, _, _ = self.run_watch(
                    ["atk-w1", *extra], [_agy_agent("atk-w1", "working", 3, None)]
                )
                self.assertEqual(code, 2)


class WatchPlanningTests(unittest.TestCase):
    """`watch --planning-note-usd`: report-only planning checkpoint notes."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "watch.json"
        self.sessions = Path.home() / ".pi" / "agent" / "sessions"
        self.now = COST_NOW
        env = mock.patch.dict(os.environ, {"TZ": "UTC"})
        env.start()
        time.tzset()
        self.addCleanup(env.stop)
        self.addCleanup(time.tzset)
        self.addCleanup(shutil.rmtree, self.sessions, True)

    @staticmethod
    def _msg(cost: object, write: str | None = None) -> str:
        content: list[dict[str, object]] = [{"type": "text", "text": "doing"}]
        if write is not None:
            content.append(
                {"type": "toolCall", "name": "write", "arguments": {"path": write}}
            )
        return json.dumps(
            {
                "type": "message",
                "timestamp": "2026-10-15T12:00:00Z",
                "message": {
                    "role": "assistant",
                    "content": content,
                    "usage": {"cost": {"total": cost}},
                },
            }
        )

    def session(self, name: str, events: list[tuple[float, str | None]]) -> str:
        path = self.sessions / "--proj--" / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(self._msg(c, w) for c, w in events) + "\n")
        stamp = self.now.timestamp()
        os.utime(path, (stamp, stamp))
        return str(path)

    def run_watch(
        self, argv: list[str], agents: list[dict[str, object]]
    ) -> tuple[int, dict[str, object], str]:
        fake = WatchFakeHerdr([agents])
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.object(
                herdr_queue_runner.time, "time", lambda: self.now.timestamp()
            ),
            mock.patch.object(herdr_queue_runner, "_watch_now", lambda: self.now),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            sys.argv = [
                "herdr_queue_runner.py",
                "watch",
                *argv,
                "--state",
                str(self.state),
                "--timeout-s",
                "0",
            ]
            out, err = io.StringIO(), io.StringIO()
            code = 0
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    herdr_queue_runner.main()
            except SystemExit as e:
                code = int(e.code or 0)
        text = out.getvalue()
        return code, (json.loads(text) if text.strip() else {}), err.getvalue()

    def test_note_fires_past_threshold_with_no_write(self) -> None:
        s = self.session("w1", [(2.0, None), (2.5, None)])
        agents = [_pi_agent("atk-w1", "working", 3, s)]
        code, out, _ = self.run_watch(["atk-w1", "--planning-note-usd", "4"], agents)
        self.assertEqual(code, 0)
        alert = out["planning"]["alerts"]["agent:atk-w1"]
        self.assertEqual(alert["usd"], 4.5)
        self.assertTrue(alert["ack"].startswith("planning:agent:atk-w1:no-write:"))
        self.assertEqual(out["planning"]["agents"]["atk-w1"]["first_write"], None)
        self.assertEqual(out["planning"]["threshold"], 4.0)

    def test_no_note_once_a_file_is_written(self) -> None:
        s = self.session("w1", [(2.0, None), (2.5, "src/a.py")])
        agents = [_pi_agent("atk-w1", "working", 3, s)]
        code, out, _ = self.run_watch(["atk-w1", "--planning-note-usd", "4"], agents)
        self.assertEqual(code, 124)
        self.assertEqual(out["planning"]["alerts"], {})
        self.assertEqual(out["planning"]["agents"]["atk-w1"]["first_write"], "src/a.py")

    def test_no_note_under_threshold(self) -> None:
        s = self.session("w1", [(0.2, None)])
        agents = [_pi_agent("atk-w1", "working", 3, s)]
        code, out, _ = self.run_watch(["atk-w1", "--planning-note-usd", "4"], agents)
        self.assertEqual(code, 124)
        self.assertEqual(out["planning"]["alerts"], {})

    def test_level_triggered_until_acked_then_fires_once(self) -> None:
        s = self.session("w1", [(2.0, None), (2.5, None)])
        agents = [_pi_agent("atk-w1", "working", 3, s)]
        _, out, _ = self.run_watch(["atk-w1", "--planning-note-usd", "4"], agents)
        token = out["planning"]["alerts"]["agent:atk-w1"]["ack"]

        # Unacknowledged: re-fires on every poll.
        code, out2, _ = self.run_watch(["atk-w1", "--planning-note-usd", "4"], agents)
        self.assertEqual(code, 0)
        self.assertEqual(out2["planning"]["alerts"]["agent:atk-w1"]["ack"], token)

        # Acked: quiet for the same session.
        code, out, _ = self.run_watch(
            ["atk-w1", "--planning-note-usd", "4", "--ack-cost", token], agents
        )
        self.assertEqual(code, 124)
        self.assertEqual(out["planning"]["alerts"], {})

    def test_acked_spend_growth_does_not_refire(self) -> None:
        s = self.session("w1", [(2.0, None), (2.5, None)])
        agents = [_pi_agent("atk-w1", "working", 3, s)]
        _, out, _ = self.run_watch(["atk-w1", "--planning-note-usd", "4"], agents)
        token = out["planning"]["alerts"]["agent:atk-w1"]["ack"]
        self.run_watch(
            ["atk-w1", "--planning-note-usd", "4", "--ack-cost", token], agents
        )
        # Spend rises past any cost-style step; the note stays acked.
        self.session("w1", [(2.0, None), (2.5, None), (10.0, None)])
        code, out, _ = self.run_watch(["atk-w1", "--planning-note-usd", "4"], agents)
        self.assertEqual(code, 124)
        self.assertEqual(out["planning"]["alerts"], {})

    def test_new_session_under_same_name_refires(self) -> None:
        s1 = self.session("w1", [(2.0, None), (2.5, None)])
        _, out, _ = self.run_watch(
            ["atk-w1", "--planning-note-usd", "4"], [_pi_agent("atk-w1", "working", 3, s1)]
        )
        token = out["planning"]["alerts"]["agent:atk-w1"]["ack"]
        s2 = self.session("w1-restart", [(2.0, None), (2.5, None)])
        code, out, _ = self.run_watch(
            ["atk-w1", "--planning-note-usd", "4", "--ack-cost", token],
            [_pi_agent("atk-w1", "working", 4, s2)],
        )
        self.assertEqual(code, 0)
        self.assertIn("agent:atk-w1", out["planning"]["alerts"])

    def test_planning_ack_does_not_revive_cost_alert(self) -> None:
        s = self.session("w1", [(2.0, None), (2.5, None)])
        agents = [_pi_agent("atk-w1", "working", 3, s)]
        _, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-agent", "4", "--planning-note-usd", "4"], agents
        )
        cost_token = out["cost"]["alerts"]["agent:atk-w1"]["ack"]
        plan_token = out["planning"]["alerts"]["agent:atk-w1"]["ack"]
        # Ack the planning note; the cost alert must remain independent.
        code, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-agent", "4", "--planning-note-usd", "4",
             "--ack-cost", plan_token],
            agents,
        )
        self.assertEqual(code, 0)  # cost alert still fires (unacked)
        self.assertEqual(out["cost"]["alerts"]["agent:atk-w1"]["ack"], cost_token)
        self.assertEqual(out["planning"]["alerts"], {})

    def test_cost_ack_does_not_clobber_planning_note(self) -> None:
        s = self.session("w1", [(2.0, None), (2.5, None)])
        agents = [_pi_agent("atk-w1", "working", 3, s)]
        _, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-agent", "4", "--planning-note-usd", "4"], agents
        )
        cost_token = out["cost"]["alerts"]["agent:atk-w1"]["ack"]
        plan_token = out["planning"]["alerts"]["agent:atk-w1"]["ack"]
        # Ack the cost alert; the planning note must remain independent.
        code, out, _ = self.run_watch(
            ["atk-w1", "--cost-cap-agent", "4", "--planning-note-usd", "4",
             "--ack-cost", cost_token],
            agents,
        )
        self.assertEqual(code, 0)  # planning note still fires (unacked)
        self.assertEqual(out["planning"]["alerts"]["agent:atk-w1"]["ack"], plan_token)
        self.assertEqual(out["cost"]["alerts"], {})

    def test_no_planning_key_without_flag(self) -> None:
        s = self.session("w1", [(2.0, None), (2.5, None)])
        agents = [_pi_agent("atk-w1", "working", 3, s)]
        code, out, _ = self.run_watch(["atk-w1"], agents)
        self.assertEqual(code, 124)
        self.assertNotIn("planning", out)

    def test_non_pi_agent_never_fires(self) -> None:
        agents = [_agent("atk-w1", "working", 3)]
        code, out, _ = self.run_watch(["atk-w1", "--planning-note-usd", "4"], agents)
        self.assertEqual(code, 124)
        self.assertEqual(out["planning"]["alerts"], {})
        self.assertIsNone(out["planning"]["agents"]["atk-w1"]["usd"])

    def test_malformed_write_bearing_record_still_fires(self) -> None:
        path = self.sessions / "--proj--" / "w1.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            self._msg(4.5)
            + "\n"
            + '{"type": "message", "message": {"role": "assistant", "content": [{"type": "toolCall", "name": "write", "arguments": {"path": "src/a.py"}}]',
        )  # torn tail would have been the first write; it is unreadable
        stamp = self.now.timestamp()
        os.utime(path, (stamp, stamp))
        agents = [_pi_agent("atk-w1", "working", 3, str(path))]
        code, out, _ = self.run_watch(["atk-w1", "--planning-note-usd", "4"], agents)
        self.assertEqual(code, 0)  # no write observed -> note fires
        self.assertIn("agent:atk-w1", out["planning"]["alerts"])

    def test_valid_unterminated_final_write_is_seen(self) -> None:
        path = self.sessions / "--proj--" / "w1.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        # A valid but unterminated final line (no trailing newline) is parsed.
        path.write_bytes(
            (
                self._msg(4.5, "src/a.py") + "\n" + self._msg(0.1, "src/b.py")
            ).encode()
        )
        stamp = self.now.timestamp()
        os.utime(path, (stamp, stamp))
        agents = [_pi_agent("atk-w1", "working", 3, str(path))]
        code, out, _ = self.run_watch(["atk-w1", "--planning-note-usd", "4"], agents)
        self.assertEqual(code, 124)  # a write was observed
        self.assertEqual(
            out["planning"]["agents"]["atk-w1"]["first_write"], "src/a.py"
        )

    def test_no_write_reason_refused_for_cost_token(self) -> None:
        s = self.session("w1", [(5.0, None)])
        agents = [_pi_agent("atk-w1", "working", 3, s)]
        code, _, err = self.run_watch(
            ["atk-w1", "--planning-note-usd", "4",
             "--ack-cost", "cost:agent:atk-w1:no-write:5.0:-:-:2026-10-15"],
            agents,
        )
        self.assertEqual(code, 2)
        self.assertIn("unknown reason", err)

    def test_planning_ack_requires_flag(self) -> None:
        s = self.session("w1", [(5.0, None)])
        agents = [_pi_agent("atk-w1", "working", 3, s)]
        code, _, err = self.run_watch(
            ["atk-w1", "--ack-cost", "planning:agent:atk-w1:no-write:5.0:-:-:2026-10-15"],
            agents,
        )
        self.assertEqual(code, 2)
        self.assertIn("needs --planning-note-usd", err)

    def test_planning_ack_round_trips_through_state(self) -> None:
        s = self.session("w1", [(2.0, None), (2.5, None)])
        agents = [_pi_agent("atk-w1", "working", 3, s)]
        _, out, _ = self.run_watch(["atk-w1", "--planning-note-usd", "4"], agents)
        token = out["planning"]["alerts"]["agent:atk-w1"]["ack"]
        self.run_watch(
            ["atk-w1", "--planning-note-usd", "4", "--ack-cost", token], agents
        )
        saved = json.loads(self.state.read_text())
        self.assertIn("planning:agent:atk-w1", saved["cost_acks"])
        self.assertNotIn("agent:atk-w1", saved["cost_acks"])
        # Reload the state and confirm the ack still silences.
        code, out, _ = self.run_watch(["atk-w1", "--planning-note-usd", "4"], agents)
        self.assertEqual(code, 124)
        self.assertEqual(out["planning"]["alerts"], {})


class LaunchLogBackfillWatchTests(WatchTests):
    """`watch` backfills each worker's session id into the launch ledger."""

    def setUp(self) -> None:
        super().setUp()
        path = herdr_queue_runner.launch_log_file()
        if path.exists():
            path.unlink()
        self.addCleanup(lambda: path.unlink(missing_ok=True))

    def _seed_launch(self, pane: str, worker_session: str | None = None) -> None:
        herdr_queue_runner._append_launch_record(
            kind="worker",
            slug="atk-x",
            model=None,
            agent="atk-x-worker",
            pane=pane,
            tab="w1:t1",
            worker_session=worker_session,
        )

    def _records(self) -> list[dict[str, object]]:
        path = herdr_queue_runner.launch_log_file()
        if not path.exists():
            return []
        return [
            json.loads(line)
            for line in path.read_text().splitlines()
            if line.strip()
        ]

    def _agent_with_session(self, pane: str, session: object) -> dict[str, object]:
        agent = _agent("atk-x-worker", "working", 1)
        agent["pane_id"] = pane
        agent["agent_session"] = session
        return agent

    def test_worker_session_id_pi_path(self) -> None:
        self.assertEqual(
            herdr_queue_runner._worker_session_id(
                {"agent": "pi", "kind": "path", "value": "/sessions/pi-1.jsonl"}
            ),
            "/sessions/pi-1.jsonl",
        )

    def test_worker_session_id_agy_value(self) -> None:
        self.assertEqual(
            herdr_queue_runner._worker_session_id(
                {"agent": "agy", "source": "herdr:antigravity_cli", "value": "conv-9"}
            ),
            "conv-9",
        )

    def test_worker_session_id_rejects_empty_and_unknown(self) -> None:
        self.assertEqual(herdr_queue_runner._worker_session_id("conv-2"), "conv-2")
        self.assertIsNone(herdr_queue_runner._worker_session_id(""))
        self.assertIsNone(herdr_queue_runner._worker_session_id("   "))
        self.assertIsNone(
            herdr_queue_runner._worker_session_id({"agent": "other", "value": "x"})
        )
        self.assertIsNone(
            herdr_queue_runner._worker_session_id(
                {"agent": "pi", "kind": "path", "value": ""}
            )
        )

    @pytest.mark.regression(
        "watch-backfills-pi-worker-session-id",
        "AssertionError: None != '/sessions/pi-1.jsonl'",
    )
    def test_watch_backfills_pi_worker_session_id(self) -> None:
        self._seed_launch("w1:p1")
        state = Path(tempfile.mkdtemp()) / "watch.json"
        self.run_watch(
            ["watch", "atk-x-worker", "--state", str(state), "--timeout-s", "1"],
            WatchFakeHerdr(
                [[
                    self._agent_with_session(
                        "w1:p1",
                        {"agent": "pi", "kind": "path", "value": "/sessions/pi-1.jsonl"},
                    )
                ]]
            ),
        )
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["worker_session"], "/sessions/pi-1.jsonl")

    def test_backfill_records_nothing_when_the_first_field_is_blank(self) -> None:
        self._seed_launch("w1:p1")
        state = Path(tempfile.mkdtemp()) / "watch.json"
        self.run_watch(
            ["watch", "atk-x-worker", "--state", str(state), "--timeout-s", "1"],
            WatchFakeHerdr(
                [[
                    self._agent_with_session(
                        "w1:p1",
                        {
                            "agent": "agy",
                            "source": "herdr:antigravity_cli",
                            "value": "",
                            "agent_session_path": "/previous/launch.db",
                        },
                    )
                ]]
            ),
        )
        # A blank first field is "absent", never a licence to record a later
        # one -- that path can belong to a previous launch on this pane.
        self.assertIsNone(self._records()[0]["worker_session"])

    @pytest.mark.regression(
        "watch-backfills-agy-worker-session-id",
        "AssertionError: None != 'conv-9'",
    )
    def test_watch_backfills_agy_worker_session_id(self) -> None:
        self._seed_launch("w1:p1")
        state = Path(tempfile.mkdtemp()) / "watch.json"
        self.run_watch(
            ["watch", "atk-x-worker", "--state", str(state), "--timeout-s", "1"],
            WatchFakeHerdr(
                [[
                    self._agent_with_session(
                        "w1:p1",
                        {"agent": "agy", "source": "herdr:antigravity_cli", "value": "conv-9"},
                    )
                ]]
            ),
        )
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["worker_session"], "conv-9")

    @pytest.mark.regression(
        "launch-log-backfill-updates-not-duplicates",
        "AttributeError: module 'herdr_delegate' has no attribute '_record_worker_session'",
    )
    def test_record_worker_session_updates_most_recent_null_only(self) -> None:
        self._seed_launch("w1:p1", worker_session="old-session")
        self._seed_launch("w1:p1")
        recorded = herdr_queue_runner._record_worker_session(
            pane="w1:p1",
            session={"agent": "pi", "kind": "path", "value": "/sessions/new.jsonl"},
        )
        self.assertTrue(recorded)
        records = self._records()
        self.assertEqual(len(records), 2)  # updated, never duplicated
        self.assertEqual(records[0]["worker_session"], "old-session")  # untouched
        self.assertEqual(records[1]["worker_session"], "/sessions/new.jsonl")

    def test_record_worker_session_returns_false_without_matching_record(self) -> None:
        self._seed_launch("w1:p9")  # a different pane
        recorded = herdr_queue_runner._record_worker_session(
            pane="w1:p1",
            session={"agent": "pi", "kind": "path", "value": "/sessions/new.jsonl"},
        )
        self.assertFalse(recorded)

    @pytest.mark.regression(
        "launch-log-backfill-distinguishes-recorded-session",
        "AssertionError: True is not false",
    )
    def test_record_worker_session_does_not_claim_different_session(self) -> None:
        self._seed_launch("w1:p1", worker_session="old-session")
        recorded = herdr_queue_runner._record_worker_session(
            pane="w1:p1",
            session={"agent": "pi", "kind": "path", "value": "/sessions/new.jsonl"},
        )
        self.assertFalse(recorded)  # a different session is not yet recorded
        self.assertEqual(self._records()[0]["worker_session"], "old-session")


# ── agy workers: handoff transcript and background-step watching ────────────


def _agy_brain_logs(conv_id: str) -> Path:
    return (
        Path.home()
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / conv_id
        / ".system_generated"
        / "logs"
    )


def _agy_agent_session(conv_id: str) -> dict[str, object]:
    return {"agent": "agy", "source": "herdr:antigravity_cli", "value": conv_id}


class AgyHandoffTests(unittest.TestCase):
    """`handoff` reads an agy worker's line from agy's own transcript.

    Antigravity CLI records one JSONL line per step in
    ``brain/<id>/.system_generated/logs/transcript_full.jsonl``. The pane is
    still the fallback. The template line, a user prompt, tool output and
    ``thinking`` text all carry the marker's shape, so the decoys are written
    *after* the real line: a whole-file scan, or a scan that accepts every
    record type, reports the placeholder instead of the handoff.
    """

    def setUp(self) -> None:
        self.addCleanup(shutil.rmtree, Path.home() / ".gemini", True)
        path = herdr_queue_runner.launch_log_file()
        if path.exists():
            path.unlink()
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        self.conv_id = uuid4().hex
        self.logs = _agy_brain_logs(self.conv_id)
        self.logs.mkdir(parents=True, exist_ok=True)
        self.git = HandoffGitStub()

    def transcript(self, *records: dict[str, object]) -> Path:
        path = self.logs / "transcript_full.jsonl"
        _write_session(path, *records)
        return path

    def append_ledger(
        self,
        *,
        harness: str | None = None,
        session: str | None = None,
        pane: str = "w:p1",
    ) -> None:
        record: dict[str, object] = {
            "pane": pane,
            "agent": "atk-agy",
            "worker_session": session,
        }
        if harness is not None:
            record["worker_harness"] = harness
        log = herdr_queue_runner.launch_log_file()
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

    def run_handoff(
        self, fake: Callable, pane: str = "w:p1"
    ) -> tuple[int, str, str]:
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.cli_common, "run_git", self.git),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            sys.argv = [
                "herdr_queue_runner.py",
                "handoff",
                "atk-agy",
                "--expect-pane",
                pane,
            ]
            out, err = io.StringIO(), io.StringIO()
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    herdr_queue_runner.main()
            except SystemExit as e:
                return int(e.code or 0), out.getvalue(), err.getvalue()
            return 0, out.getvalue(), err.getvalue()

    def live(self, pane_text: str = "") -> Callable:
        return HandoffSubcommandFakeHerdr(
            session=_agy_agent_session(self.conv_id), pane_text=pane_text
        )

    def assert_refused(self, fake: Callable, *tokens: str) -> None:
        code, out, err = self.run_handoff(fake)
        self.assertEqual(code, 2, f"expected a refusal: {out!r} {err!r}")
        self.assertEqual(out, "")
        self.assertIn("[herdr_queue_runner]", err)
        for token in tokens:
            self.assertIn(token, err)

    @pytest.mark.regression(
        "handoff-reads-an-agy-transcript",
        "AssertionError: 3 != 0 :",
    )
    def test_reads_the_line_from_the_transcript_and_ignores_later_decoys(self) -> None:
        self.transcript(
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": HANDOFF_TEMPLATE_LINE,
            },
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "content": f"Landing now.\n{HANDOFF_LINE}\n",
            },
            # Everything below carries the marker's shape and comes after the
            # real line.
            {"type": "GENERIC", "source": "MODEL", "content": HANDOFF_TEMPLATE_LINE},
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": HANDOFF_TEMPLATE_LINE,
            },
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "thinking": HANDOFF_TEMPLATE_LINE,
                "content": "no marker in this response",
            },
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "content": None,
                "tool_calls": [
                    {"name": "run_command", "arguments": HANDOFF_TEMPLATE_LINE}
                ],
            },
            {
                "type": "SYSTEM_MESSAGE",
                "source": "SYSTEM",
                "content": HANDOFF_TEMPLATE_LINE,
            },
            {
                "type": "CHECKPOINT",
                "source": "SYSTEM",
                "content": HANDOFF_TEMPLATE_LINE,
            },
            {
                "type": "ERROR_MESSAGE",
                "source": "MODEL",
                "content": HANDOFF_TEMPLATE_LINE,
            },
        )
        code, out, err = self.run_handoff(
            self.live("Jump to latest message · Ctrl+End")
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": HANDOFF_LINE, "source": "session"})

    def test_reads_the_fallback_transcript_file(self) -> None:
        # Some conversations have only `transcript.jsonl`; the line must still
        # be found there rather than in the pane.
        self.logs.joinpath("transcript.jsonl").write_text(
            json.dumps(
                {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": HANDOFF_LINE}
            )
            + "\n",
            encoding="utf-8",
        )
        self.assertFalse((self.logs / "transcript_full.jsonl").exists())
        code, out, err = self.run_handoff(self.live(""))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": HANDOFF_LINE, "source": "session"})

    def test_falls_back_to_the_pane_when_the_transcript_has_no_line(self) -> None:
        self.transcript(
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "nothing here"}
        )
        pane_line = _handoff_line(slug="atk-fallback", commit="def456")
        self.git.head = _head_sha("def456")
        code, out, err = self.run_handoff(self.live(pane_line))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": pane_line, "source": "pane"})
        # Positive control through the new path: the same fixture answers from
        # the session once the transcript carries the line.
        self.transcript(
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": HANDOFF_LINE}
        )
        self.git.head = _head_sha("abc123")
        code, out, err = self.run_handoff(self.live(pane_line))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": HANDOFF_LINE, "source": "session"})

    def test_needs_manual_only_when_neither_source_has_the_line(self) -> None:
        self.transcript(
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "nothing here"}
        )
        code, out, _ = self.run_handoff(self.live(""))
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out)["state"], "no-line")
        reason = json.loads(out)["reason"]
        # A record exists, so this is "a record with no line", not "no record
        # at all" -- the distinction the agy reader adds.
        self.assertIn("session record", reason)
        self.assertNotIn("no worker session record", reason)

    def test_reads_an_agy_ledger_row_when_live_metadata_names_no_harness(self) -> None:
        self.append_ledger(harness="agy", session=self.conv_id)
        self.transcript(
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": HANDOFF_LINE}
        )
        code, out, err = self.run_handoff(
            HandoffSubcommandFakeHerdr(session=None, pane_text="")
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": HANDOFF_LINE, "source": "session"})

    @pytest.mark.regression(
        "handoff-ignores-an-older-launch-on-a-reused-pane",
        "AssertionError: 3 != 0 :",
    )
    def test_a_reused_pane_never_answers_with_the_previous_pi_session(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        pi_session = tmp / "pi.jsonl"
        _write_session(
            pi_session,
            _message(
                "assistant",
                _text_block(_handoff_line(slug="atk-old", commit="111111")),
            ),
        )
        self.append_ledger(harness="pi", session=str(pi_session))
        self.append_ledger(harness="agy", session=self.conv_id)  # this launch
        self.transcript(
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": HANDOFF_LINE}
        )
        code, out, err = self.run_handoff(self.live(""))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": HANDOFF_LINE, "source": "session"})

    def test_a_live_codex_worker_never_reads_the_older_agy_record(self) -> None:
        self.append_ledger(harness="agy", session=self.conv_id)
        self.transcript(
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": HANDOFF_LINE}
        )
        codex = {"agent": "codex", "kind": "session", "value": "a-codex-rollout"}
        code, out, _ = self.run_handoff(
            HandoffSubcommandFakeHerdr(session=codex, pane_text="")
        )
        self.assertEqual(code, 3)
        payload = json.loads(out)
        self.assertEqual(
            (payload["state"], payload["result"]), ("no-line", "needs_manual")
        )
        self.assertIn("no worker session record", payload["reason"])
        # Positive control: the same ledger row and transcript answer when the
        # live metadata names agy.
        code, out, err = self.run_handoff(self.live(""))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": HANDOFF_LINE, "source": "session"})

    def test_refuses_an_unterminated_trailing_record(self) -> None:
        (self.logs / "transcript_full.jsonl").write_text(
            json.dumps(
                {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": HANDOFF_LINE}
            ),
            encoding="utf-8",
        )
        self.assert_refused(self.live(""), "newline", "atk-agy")

    def test_refuses_an_unrecognised_record_type(self) -> None:
        self.transcript({"type": "MYSTERY", "content": HANDOFF_LINE})
        self.assert_refused(self.live(""), "MYSTERY", "atk-agy")

    def test_a_truncated_newer_response_is_not_read_as_an_older_handoff(self) -> None:
        older = _handoff_line(slug="atk-older", commit="111111")
        newer = _handoff_line(slug="atk-newer", commit="222222")
        self.transcript(
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": older},
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "content": "",
                "truncated_fields": ["content"],
            },
        )
        # A truncated response may have cut off a newer handoff line, so the
        # older one must not be returned as final.
        self.assert_refused(self.live(""), "truncated", "atk-agy")
        # Positive control: a later complete response supersedes it.
        self.transcript(
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": older},
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "content": "",
                "truncated_fields": ["content"],
            },
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": newer},
        )
        self.git.head = _head_sha("222222")
        code, out, err = self.run_handoff(self.live(""))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": newer, "source": "session"})

    def test_refuses_a_non_string_content(self) -> None:
        self.transcript(
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": {"a": 1}}
        )
        self.assert_refused(self.live(""), "content", "atk-agy")

    def test_refuses_an_unfamiliar_planner_source(self) -> None:
        self.transcript(
            {
                "type": "PLANNER_RESPONSE",
                "source": "ASSISTANT",
                "content": HANDOFF_LINE,
            }
        )
        self.assert_refused(self.live(""), "ASSISTANT", "atk-agy")

    def test_refuses_a_transcript_that_is_not_a_regular_file(self) -> None:
        (self.logs / "transcript_full.jsonl").mkdir()
        self.assert_refused(self.live(""), "regular file", "atk-agy")

    def test_refuses_a_dangling_transcript_symlink(self) -> None:
        (self.logs / "transcript_full.jsonl").symlink_to(self.logs / "missing.jsonl")
        self.assert_refused(self.live(""), "symlink", "atk-agy")

    @test_bootstrap.json_nesting_overflow()
    def test_refuses_a_pathologically_nested_line(self) -> None:
        (self.logs / "transcript_full.jsonl").write_text(
            "[[]]\n", encoding="utf-8"
        )
        self.assert_refused(self.live(""), "atk-agy")

    def test_refuses_an_over_long_integer_literal(self) -> None:
        (self.logs / "transcript_full.jsonl").write_text(
            "1" * 5_000 + "\n", encoding="utf-8"
        )
        self.assert_refused(self.live(""), "atk-agy")

    def test_refuses_an_unrecognised_agent_session_shape(self) -> None:
        live = HandoffSubcommandFakeHerdr(
            session={
                "agent": "agy",
                "source": "herdr:antigravity_cli",
                "conversation_id": self.conv_id,
            },
            pane_text="",
        )
        self.assert_refused(live, "agent_session", "atk-agy")

    def test_refuses_a_lookup_error_that_is_not_a_missing_file(self) -> None:
        # ENOTDIR: the transcript's parent is a regular file, so the record tree
        # itself is broken -- not "not written yet".
        shutil.rmtree(self.logs.parent)
        (self.logs.parent).write_text("not a directory", encoding="utf-8")
        self.assert_refused(self.live(""), "cannot look up transcript", "atk-agy")

    def test_refuses_a_relative_session_path(self) -> None:
        live = HandoffSubcommandFakeHerdr(
            session={
                "agent": "agy",
                "source": "herdr:antigravity_cli",
                "agent_session_path": "old.jsonl",
            },
            pane_text="",
        )
        self.assert_refused(live, "agent_session", "atk-agy")

    @pytest.mark.regression(
        "handoff-live-agy-never-reads-the-previous-launch",
        "AssertionError: 0 != 3 :",
    )
    def test_a_live_agy_worker_without_a_session_reads_no_older_launch(self) -> None:
        # The pane's newest ledger row is an earlier *pi* launch whose session
        # still carries a handoff line; live metadata says agy and publishes no
        # session. The old row must not answer.
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        pi_session = tmp / "pi.jsonl"
        _write_session(
            pi_session,
            _message(
                "assistant",
                _text_block(_handoff_line(slug="atk-old", commit="111111")),
            ),
        )
        self.append_ledger(harness="pi", session=str(pi_session))
        code, out, _ = self.run_handoff(HandoffSubcommandFakeHerdr(agent="agy", pane_text=""))
        self.assertEqual(code, 3)
        payload = json.loads(out)
        self.assertEqual(
            (payload["state"], payload["result"]), ("no-line", "needs_manual")
        )
        self.assertIn("no worker session record", payload["reason"])
        # Positive control: the pane is the fallback that actually answers.
        pane_line = _handoff_line(slug="atk-pane", commit="fff999")
        self.git.head = _head_sha("fff999")
        code, out, err = self.run_handoff(
            HandoffSubcommandFakeHerdr(agent="agy", pane_text=pane_line)
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"state": "line-found", "line": pane_line, "source": "pane"})

    def test_expect_pane_mismatch_outranks_a_corrupt_transcript(self) -> None:
        (self.logs / "transcript_full.jsonl").write_text("not json\n", encoding="utf-8")
        code, out, _ = self.run_handoff(self.live(""), pane="w:p9")
        self.assertEqual(code, 3)
        self.assertEqual(
            (json.loads(out)["state"], json.loads(out)["result"]),
            ("wrong-worker", "needs_manual"),
        )
        # Positive control: on the right pane the same corrupt transcript is a
        # refusal, so the pane check cannot be what answers.
        self.assert_refused(self.live(""), "transcript", "atk-agy")


class AgyHarnessResolutionTests(unittest.TestCase):
    """One resolver decides which harness a watched agent is."""

    def test_live_metadata_wins_over_the_ledger(self) -> None:
        live = {"agent": "pi", "agent_session": _pi_session(Path("/tmp/pi.jsonl"))}
        record = {"worker_harness": "agy", "worker_session": "conv-9"}
        self.assertEqual(herdr_queue_runner._worker_harness(live, record), "pi")

    def test_nested_metadata_outranks_a_top_level_label(self) -> None:
        live = {"agent": "pi", "agent_session": _agy_agent_session("conv-1")}
        self.assertEqual(
            herdr_queue_runner._worker_harness(live, None), "agy"
        )

    def test_an_identified_other_harness_is_not_none(self) -> None:
        live = {
            "agent": "codex",
            "agent_session": {"agent": "codex", "kind": "session", "value": "r"},
        }
        self.assertEqual(
            herdr_queue_runner._worker_harness(live, {"worker_harness": "agy"}), "codex"
        )

    def test_the_ledger_decides_only_without_live_metadata(self) -> None:
        record = {"worker_harness": "agy", "worker_session": "conv-9"}
        self.assertEqual(
            herdr_queue_runner._worker_harness({"agent_status": "done"}, record), "agy"
        )
        self.assertIsNone(
            herdr_queue_runner._worker_harness({"agent_status": "done"}, {})
        )

    def test_agy_session_ident_shapes(self) -> None:
        ident = herdr_queue_runner._agy_session_ident
        self.assertEqual(ident("conv-9"), ("conv-9", True))
        self.assertEqual(ident(""), (None, True))
        self.assertEqual(ident(None), (None, True))
        self.assertEqual(
            ident(_agy_agent_session("conv-9")), ("conv-9", True)
        )
        self.assertEqual(
            ident({"agent": "agy", "source": "herdr:antigravity_cli"}),
            (None, False),
        )
        self.assertEqual(
            ident({"agent": "agy", "source": "herdr:antigravity_cli", "value": 7}),
            (None, False),
        )
        # The first present field decides: a blank one is "absent", not a
        # licence to read a later field that may name an older launch.
        self.assertEqual(
            ident(
                {
                    "agent": "agy",
                    "source": "herdr:antigravity_cli",
                    "value": "",
                    "agent_session_path": "/tmp/old.jsonl",
                }
            ),
            (None, True),
        )


class WatchAgyBackgroundTaskTests(unittest.TestCase):
    """`watch` holds a `done`/`idle` back while an agy step is still running."""

    def setUp(self) -> None:
        self.addCleanup(shutil.rmtree, Path.home() / ".gemini", True)
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state_path = self.tmp / "watch.json"
        path = herdr_queue_runner.launch_log_file()
        if path.exists():
            path.unlink()
        self.addCleanup(lambda: path.unlink(missing_ok=True))

    def seed_launch(self, pane: str, worker_db: Path) -> None:
        herdr_queue_runner.cli_common.append_jsonl(
            herdr_queue_runner.launch_log_file(),
            {
                "pane": pane,
                "worker_harness": "agy",
                "worker_session": str(worker_db),
            },
            on_error="raise",
        )

    def db(self, statuses: list[int], name: str = "w1") -> Path:
        """A conversation database; an empty list leaves the table out."""
        path = self.tmp / f"{name}.db"
        con = sqlite3.connect(path)
        if statuses:
            con.execute(
                "CREATE TABLE IF NOT EXISTS steps "
                "(idx integer primary key, step_type integer, status integer)"
            )
            con.execute("DELETE FROM steps")
            for idx, status in enumerate(statuses, 1):
                con.execute(
                    "INSERT INTO steps (idx, step_type, status) VALUES (?, 132, ?)",
                    (idx, status),
                )
        else:
            con.execute(
                "CREATE TABLE gen_metadata (idx integer primary key, data blob)"
            )
        con.commit()
        con.close()
        return path

    def write_statuses(self, path: Path, statuses: list[int]) -> None:
        con = sqlite3.connect(path)
        con.execute("DELETE FROM steps")
        for idx, status in enumerate(statuses, 1):
            con.execute(
                "INSERT INTO steps (idx, step_type, status) VALUES (?, 132, ?)",
                (idx, status),
            )
        con.commit()
        con.close()

    def run_watch_with(
        self, argv: list[str], fake: WatchFakeHerdr
    ) -> tuple[int, dict[str, object], str]:
        """Drive `watch` with a prebuilt fake, so a test can inspect its polls."""
        ticks = iter(range(1_000))
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.object(
                herdr_queue_runner.time, "monotonic", lambda: float(next(ticks))
            ),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            sys.argv = [
                "herdr_queue_runner.py",
                "watch",
                *argv,
                "--state",
                str(self.state_path),
            ]
            out, err = io.StringIO(), io.StringIO()
            code = 0
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    herdr_queue_runner.main()
            except SystemExit as e:
                code = int(e.code or 0)
        text = out.getvalue()
        return code, (json.loads(text) if text.strip() else {}), err.getvalue()

    def run_watch(
        self,
        argv: list[str],
        script: list[list[dict[str, object]]],
        on_poll: Callable[[int], None] | None = None,
    ) -> tuple[int, dict[str, object], str]:
        # The deadline is driven by a fake clock that advances once per poll, so
        # a timeout costs no wall-clock time and the poll count is exact even on
        # a loaded machine.
        ticks = iter(range(1_000))
        with (
            mock.patch.object(
                herdr_queue_runner, "herdr", WatchFakeHerdr(script, on_poll=on_poll)
            ),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.object(
                herdr_queue_runner.time, "monotonic", lambda: float(next(ticks))
            ),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            sys.argv = [
                "herdr_queue_runner.py",
                "watch",
                *argv,
                "--state",
                str(self.state_path),
            ]
            out, err = io.StringIO(), io.StringIO()
            code = 0
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    herdr_queue_runner.main()
            except SystemExit as e:
                code = int(e.code or 0)
        text = out.getvalue()
        self.last_stdout = text
        return code, (json.loads(text) if text.strip() else {}), err.getvalue()

    @pytest.mark.regression(
        "watch-holds-back-done-while-an-agy-step-runs",
        "AssertionError: 0 != 124 :",
    )
    def test_holds_back_done_while_a_step_is_running(self) -> None:
        agents = [_agy_agent("atk-agy", "done", 5, self.db([2]))]
        code, out, _ = self.run_watch(
            ["atk-agy", "--timeout-s", "3", "--poll-s", "0"], [agents]
        )
        self.assertEqual(code, 124, out)
        self.assertEqual(out["attention"], {})

    def test_holds_back_idle_too(self) -> None:
        agents = [_agy_agent("atk-agy", "idle", 6, self.db([2]))]
        code, out, _ = self.run_watch(
            ["atk-agy", "--timeout-s", "3", "--poll-s", "0", "--grace-s", "0"],
            [agents],
        )
        self.assertEqual(code, 124, out)
        self.assertEqual(out["attention"], {})
        # Positive control: the same idle worker reports once its step settles.
        settled = [_agy_agent("atk-agy", "idle", 6, self.db([3], name="settled"))]
        code, out, err = self.run_watch(
            ["atk-agy", "--timeout-s", "0", "--poll-s", "0", "--grace-s", "0"],
            [settled],
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(out["attention"], {"atk-agy": {"status": "idle", "seq": 6}})

    @pytest.mark.regression(
        "watch-holds-back-done-while-an-agy-queued-step-waits",
        "AssertionError: 2 != 0 : [herdr_queue_runner] agy worker 'atk-agy': "
        "agy session database /tmp/tmpoced70zj/w1.db has an unrecognised "
        "step status 1",
    )
    def test_holds_back_done_while_a_queued_step_waits(self) -> None:
        db = self.db([1])
        agents = [_agy_agent("atk-agy", "done", 5, db)]

        def settle_from_the_second_poll(poll: int) -> None:
            if poll >= 2:
                self.write_statuses(db, [3])

        seen = WatchFakeHerdr([agents] * 4, on_poll=settle_from_the_second_poll)
        code, out, err = self.run_watch_with(
            ["atk-agy", "--timeout-s", "3", "--poll-s", "0"], seen
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(out["attention"], {"atk-agy": {"status": "done", "seq": 5}})
        self.assertGreater(seen.polls, 1)

    @pytest.mark.regression(
        "watch-reports-agy-permission-wait-step-as-blocked",
        "AssertionError: 2 != 0 : [herdr_queue_runner] agy worker 'atk-agy': "
        "agy session database /tmp/tmpfxd5pwst/perm.db has an unrecognised "
        "step status 9",
    )
    def test_reports_a_permission_wait_step_as_blocked(self) -> None:
        cases = (
            ("done", [9], "perm"),
            ("done", [1, 9], "queued-perm"),
            ("idle", [9], "idle-perm"),
        )
        for herdr_status, statuses, name in cases:
            with self.subTest(statuses=statuses, herdr_status=herdr_status):
                self.state_path.unlink(missing_ok=True)
                agents = [
                    _agy_agent(
                        "atk-agy",
                        herdr_status,
                        5,
                        self.db(statuses, name=name),
                    )
                ]
                code, out, err = self.run_watch(
                    ["atk-agy", "--timeout-s", "0"], [agents]
                )
                self.assertEqual(code, 0, err)
                self.assertEqual(
                    out["attention"],
                    {"atk-agy": {"status": "blocked", "seq": 5}},
                )
        # Positive control for grace: a fresh idle worker with no readable
        # database stays quiet inside grace, and refuses once grace has passed.
        self.state_path.unlink(missing_ok=True)
        fresh = [_agy_agent("atk-agy", "idle", 6, None)]
        code, out, _ = self.run_watch(["atk-agy", "--timeout-s", "0"], [fresh])
        self.assertEqual(code, 124, out)
        self.assertEqual(out["attention"], {})
        code, _, err = self.run_watch(
            ["atk-agy", "--timeout-s", "0", "--grace-s", "0"], [fresh]
        )
        self.assertEqual(code, 2, err)
        self.assertIn("atk-agy", err)

    def test_reports_the_settle_at_the_same_seq_once_the_step_finishes(self) -> None:
        db = self.db([2])
        agents = [_agy_agent("atk-agy", "done", 5, db)]

        def settle_from_the_second_poll(poll: int) -> None:
            self.write_statuses(db, [2] if poll < 2 else [3])

        seen = WatchFakeHerdr([agents] * 3, on_poll=settle_from_the_second_poll)
        code, out, err = self.run_watch_with(
            ["atk-agy", "--timeout-s", "3", "--poll-s", "0"], seen
        )
        self.assertEqual(code, 0, err)
        # The same state_change_seq that was held back on the first poll is the
        # one that reports: nothing was acked and the settle is sequence-stable.
        self.assertEqual(out["attention"], {"atk-agy": {"status": "done", "seq": 5}})
        # More than one poll: the first reported nothing, so a regression that
        # reports on the first poll cannot satisfy this.
        self.assertGreater(seen.polls, 1)

    @pytest.mark.regression(
        "watch-refuses-an-unreadable-agy-step-record",
        "AssertionError: 0 != 2 :",
    )
    def test_refuses_an_unreadable_record_and_delivers_a_blocked_peer(self) -> None:
        agents = [
            _agy_agent("atk-agy", "done", 5, self.db([], name="no-steps")),
            _agent("atk-peer", "blocked", 3),
        ]
        code, out, err = self.run_watch(
            ["atk-agy", "atk-peer", "--timeout-s", "0"], [agents]
        )
        self.assertEqual(code, 2, err)
        self.assertIn("atk-agy", err)
        self.assertIn("steps", err)
        self.assertEqual(
            out["attention"], {"atk-peer": {"status": "blocked", "seq": 3}}
        )
        self.assertIn("atk-agy", out["refused"])
        default_refused = out["refused"]
        # Nothing printed was acked: the peer reports again next time. Compact
        # keeps the refused map and prints one line.
        code, out, err = self.run_watch(
            ["atk-agy", "atk-peer", "--timeout-s", "0", "--compact"], [agents]
        )
        self.assertEqual(code, 2, err)
        self.assertEqual(
            out["attention"], {"atk-peer": {"status": "blocked", "seq": 3}}
        )
        self.assertEqual(out["refused"], default_refused)
        self.assertEqual(len(self.last_stdout.splitlines()), 1)

    @pytest.mark.regression(
        "watch-refuses-an-unrecognised-step-status",
        "AssertionError: 0 != 2 :",
    )
    def test_refuses_an_unrecognised_step_status(self) -> None:
        agents = [_agy_agent("atk-agy", "done", 5, self.db([3, 42]))]
        code, _, err = self.run_watch(["atk-agy", "--timeout-s", "0"], [agents])
        self.assertEqual(code, 2, err)
        self.assertIn("42", err)
        self.assertIn("atk-agy", err)

    @pytest.mark.regression(
        "watch-refuses-unknown-status-behind-queued-or-permission-step",
        "AssertionError: '42' not found in \"[herdr_queue_runner] agy worker "
        "'atk-agy': agy session database /tmp/tmpa90zis3p/unknown-1.db has an "
        'unrecognised step status 1"',
    )
    def test_unknown_step_status_still_refuses_after_known_1_or_9(self) -> None:
        for statuses in ([1, 42], [9, 42]):
            with self.subTest(statuses=statuses):
                agents = [
                    _agy_agent(
                        "atk-agy",
                        "done",
                        5,
                        self.db(statuses, name=f"unknown-{statuses[0]}"),
                    )
                ]
                code, _, err = self.run_watch(
                    ["atk-agy", "--timeout-s", "0"], [agents]
                )
                self.assertEqual(code, 2, err)
                self.assertIn("42", err)
                self.assertIn("atk-agy", err)

    @pytest.mark.regression(
        "watch-ignores-an-older-launch-record",
        "AssertionError: 0 != 2 :",
    )
    def test_a_live_agy_worker_reads_no_previous_launch_record(self) -> None:
        # The pane's newest ledger row is an earlier agy launch whose step has
        # settled; the live worker publishes no record at all.
        log = herdr_queue_runner.launch_log_file()
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(
            json.dumps(
                {
                    "pane": "w:p1",
                    "worker_harness": "agy",
                    "worker_session": str(self.db([3], name="old")),
                }
            )
            + "\n",
            encoding="utf-8",
        )
        stale = _agent("atk-agy", "done", 5)
        stale["agent"] = "agy"
        stale["pane_id"] = "w:p1"
        code, _, err = self.run_watch(["atk-agy", "--timeout-s", "0"], [[stale]])
        self.assertEqual(code, 2, err)
        self.assertIn("atk-agy", err)

    def test_refuses_a_session_path_that_names_no_conversation(self) -> None:
        # An unrelated transcript path must not be guessed into
        # ``conversations/<stem>.db``: that database can belong to a different
        # conversation and make a live worker look settled.
        other = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, other, True)
        conversations = Path.home() / ".gemini" / "antigravity-cli" / "conversations"
        conversations.mkdir(parents=True, exist_ok=True)
        settled = self.db([3], name="other")
        settled.replace(conversations / "other.db")
        transcript = other / "other.jsonl"
        transcript.write_text("", encoding="utf-8")
        rec = _agent("atk-agy", "done", 5)
        rec["agent"] = "agy"
        rec["agent_session"] = {
            "agent": "agy",
            "source": "herdr:antigravity_cli",
            "agent_session_path": str(transcript),
        }
        code, _, err = self.run_watch(["atk-agy", "--timeout-s", "0"], [[rec]])
        self.assertEqual(code, 2, err)
        self.assertIn("atk-agy", err)

    def test_refuses_an_impossible_session_path(self) -> None:
        rec = _agent("atk-agy", "done", 5)
        rec["agent"] = "agy"
        rec["agent_session"] = {
            "agent": "agy",
            "source": "herdr:antigravity_cli",
            "value": "/tmp/embedded\0nul.db",
        }
        code, _, err = self.run_watch(["atk-agy", "--timeout-s", "0"], [[rec]])
        self.assertEqual(code, 2, err)
        self.assertIn("atk-agy", err)
        self.assertNotIn("Traceback", err)

    def test_a_blocked_agy_worker_is_never_suppressed(self) -> None:
        db = self.db([2])
        blocked = [_agy_agent("atk-agy", "blocked", 7, db)]
        code, out, _ = self.run_watch(["atk-agy", "--timeout-s", "0"], [blocked])
        self.assertEqual(code, 0)
        self.assertEqual(out["attention"], {"atk-agy": {"status": "blocked", "seq": 7}})
        # Positive control: the same database holds a `done` at that same seq.
        done = [_agy_agent("atk-agy", "done", 7, db)]
        code, out, _ = self.run_watch(["atk-agy", "--timeout-s", "0"], [done])
        self.assertEqual(code, 124, out)
        self.assertEqual(out["attention"], {})

    @pytest.mark.regression(
        "watch-steps-follow-launch-recorded-agy-session",
        "AssertionError: 0 != 124 :",
    )
    def test_watch_steps_follow_the_launch_recorded_session(self) -> None:
        self.seed_launch("w:p1", self.db([2], name="worker-running"))
        probe = self.db([3], name="probe-settled")
        rec = _agy_agent("atk-agy", "done", 5, probe)
        rec["pane_id"] = "w:p1"
        code, out, _ = self.run_watch(["atk-agy", "--timeout-s", "0"], [[rec]])
        self.assertEqual(code, 124, out)
        self.assertEqual(out["attention"], {})
        # Positive control: a recorded settled session reports done even while
        # herdr's probe database has a running step.
        self.state_path.unlink(missing_ok=True)
        self.seed_launch("w:p1", self.db([3], name="worker-settled"))
        probe_running = self.db([2], name="probe-running")
        rec2 = _agy_agent("atk-agy", "done", 5, probe_running)
        rec2["pane_id"] = "w:p1"
        code, out, err = self.run_watch(["atk-agy", "--timeout-s", "0"], [[rec2]])
        self.assertEqual(code, 0, err)
        self.assertEqual(out["attention"], {"atk-agy": {"status": "done", "seq": 5}})

    def test_a_pi_worker_reads_no_agy_record_from_its_panes_ledger(self) -> None:
        pi_session = self.tmp / "pi.jsonl"
        _write_session(pi_session, _message("assistant", _text_block("working on it")))
        log = herdr_queue_runner.launch_log_file()
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(
            json.dumps(
                {
                    "pane": "w:p1",
                    "worker_harness": "agy",
                    "worker_session": str(self.db([2], name="old")),
                }
            )
            + "\n",
            encoding="utf-8",
        )
        pi_worker = _pi_agent("atk-pi", "done", 3, str(pi_session))
        pi_worker["pane_id"] = "w:p1"
        agy_peer = _agy_agent("atk-agy", "done", 4, self.db([], name="no-steps"))
        code, out, err = self.run_watch(
            ["atk-pi", "atk-agy", "--timeout-s", "0"], [[pi_worker, agy_peer]]
        )
        self.assertEqual(code, 2, err)
        self.assertEqual(out["attention"], {"atk-pi": {"status": "done", "seq": 3}})
        self.assertIn("atk-agy", out["refused"])


class WorkerRecordTestCase(unittest.TestCase):
    """Fake pi and Copilot session records, and a run of one subcommand on them."""

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        path = herdr_queue_runner.launch_log_file()
        path.unlink(missing_ok=True)
        self.addCleanup(lambda: path.unlink(missing_ok=True))

    def session_file(self, *records: dict[str, object]) -> Path:
        path = self.dir / "session.jsonl"
        _write_session(path, *records)
        return path

    def run_command(self, fake: Callable, command: str, *extra: str) -> tuple[int, str, str]:
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            sys.argv = ["herdr_queue_runner.py", command, "atk-w1", "--expect-pane", "w:p1", *extra]
            out, err = io.StringIO(), io.StringIO()
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    herdr_queue_runner.main()
            except SystemExit as exc:
                return int(exc.code or 0), out.getvalue(), err.getvalue()
            return 0, out.getvalue(), err.getvalue()

    def copilot(self, *records: dict[str, object]) -> str:
        session_id = "11111111-2222-4333-8444-555555555555"
        events = Path.home() / ".copilot" / "session-state" / session_id / "events.jsonl"
        events.parent.mkdir(parents=True, exist_ok=True)
        events.write_text("".join(f"{json.dumps(r)}\n" for r in records))
        self.addCleanup(lambda: events.unlink(missing_ok=True))
        launch = herdr_queue_runner.launch_log_file()
        launch.parent.mkdir(parents=True, exist_ok=True)
        launch.write_text(json.dumps({"pane": "w:p1", "worker_harness": "copilot", "worker_session": session_id}) + "\n")
        return session_id


class GateSubcommandTests(WorkerRecordTestCase):
    """`gate` reads a worker's open question and turn report from its record."""

    def run_gate(self, fake: Callable) -> tuple[int, str, str]:
        return self.run_command(fake, "gate")

    def test_pi_open_question_prints_full_report_of_its_turn(self) -> None:
        session = self.session_file(
            _message("user", _text_block("earlier turn")),
            _message("assistant", _text_block("EARLIER-TURN DECOY")),
            _message("user", _text_block("start the item")),
            _message("assistant", _text_block("Triage table:\n| row |")),
            _message(
                "assistant",
                {"type": "thinking", "thinking": "SECRET"},
                _text_block("Verification: 10 passed"),
                _pi_question("q_multi", ("Commit the staged work?", ["Yes, commit", "Stop here"]), ("Second?", ["A", "B"])),
                _text_block("TEXT AFTER QUESTION"),
            ),
            _message("user", _text_block("another prompt")),
        )
        fake = HandoffSubcommandFakeHerdr(session=_pi_session(session))
        code, out, err = self.run_gate(fake)
        expected = {
            "state": "gate-open", "harness": "pi",
            "questions": [{"question": "Commit the staged work?", "options": ["Yes, commit", "Stop here"]}, {"question": "Second?", "options": ["A", "B"]}],
            "report": "Triage table:\n| row |\nVerification: 10 passed",
        }
        self.assertEqual((code, json.loads(out)), (0, expected), err)
        bare = self.session_file(_message("assistant", _text_block("report"), _pi_question()))
        code, out, err = self.run_gate(HandoffSubcommandFakeHerdr(session=_pi_session(bare)))
        self.assertEqual((code, json.loads(out)["report"]), (0, "report"), err)

    def test_copilot_open_question_prints_message_options_and_report(self) -> None:
        session_id = self.copilot(
            {"type": "user.message", "data": {"content": "earlier"}},
            {"type": "assistant.message", "data": {"content": "DECOY"}},
            {"type": "user.message", "data": {"content": "start"}},
            {"type": "assistant.message", "data": {"content": "Triage table\n| row |"}},
            {"type": "assistant.message", "data": {"content": ""}},
            {"type": "assistant.message", "data": {"content": "Verification: 10 passed"}},
            {
                "type": "tool.execution_start",
                "toolCallId": "ask_1",
                "data": {
                    "toolName": "ask_user",
                    "arguments": {
                        "message": "Approve commit?",
                        "requestedSchema": {"type": "object", "properties": {"answer": {"type": "string", "enum": ["Yes, commit", "No"]}}},
                    },
                },
            },
        )
        fake = HandoffSubcommandFakeHerdr(
            agent="copilot",
            session={"kind": "id", "value": session_id, "agent": "copilot"},
            status="blocked",
        )
        code, out, err = self.run_gate(fake)
        expected = {"state": "gate-open", "harness": "copilot",
                    "questions": [{"question": "Approve commit?", "options": ["Yes, commit", "No"]}],
                    "report": "Triage table\n| row |\nVerification: 10 passed"}
        self.assertEqual((code, json.loads(out)), (0, expected), err)
        events = Path.home() / ".copilot" / "session-state" / session_id / "events.jsonl"
        events.write_text(json.dumps({"type": "tool.execution_start", "toolCallId": "ask_2", "data": {"toolName": "ask_user", "arguments": {"message": "Describe it", "requestedSchema": {"type": "object", "properties": {"answer": {"type": "string"}}}}}}) + "\n")
        code, out, err = self.run_gate(fake)
        self.assertEqual((code, json.loads(out)["questions"]), (0, [{"question": "Describe it", "options": []}]), err)

    def test_no_question_and_pane_mismatch_are_their_own_states(self) -> None:
        session = self.session_file(
            _message("user", _text_block("go")),
            _message("assistant", _text_block("all done")),
        )
        cases = (
            ("worker-not-asking", HandoffSubcommandFakeHerdr(session=_pi_session(session))),
            (
                "wrong-worker",
                HandoffSubcommandFakeHerdr(pane="w:other", session=_pi_session(session)),
            ),
        )
        for state, fake in cases:
            with self.subTest(state):
                code, out, err = self.run_gate(fake)
                self.assertEqual((code, json.loads(out)["state"]), (3, state), err)

    def test_agy_worker_reports_no_picker_without_pane_or_transcript_read(self) -> None:
        fake = HandoffSubcommandFakeHerdr(agent="agy", status="blocked")
        with mock.patch.object(herdr_queue_runner, "_agy_handoff_transcript") as probe:
            code, out, err = self.run_gate(fake)
        probe.assert_not_called()
        payload = json.loads(out)
        self.assertEqual((code, payload["state"], payload["result"]), (3, "agy-no-picker", "needs_manual"), err)
        self.assertIn("grant", payload["reason"])
        self.assertIn("herdr agent prompt", payload["reason"])
        self.assertEqual(len(fake.calls), 1)

    def test_unreadable_or_unrecognised_records_refuse_exit_2_with_no_stdout(self) -> None:
        bad = self.session_file(_message("assistant", _text_block("x")))
        bad.write_text(bad.read_text(encoding="utf-8") + '{"type": "message", }\n', encoding="utf-8")
        bad_question = self.dir / "bad_question.jsonl"
        _write_session(bad_question, _message("assistant", _pi_question("q_bad", ("Q", []))))
        good_pi = self.dir / "good.jsonl"
        _write_session(good_pi, _message("assistant", _text_block("report"), _pi_question()))
        copilot_id = self.copilot(
            {"type": "tool.execution_start", "toolCallId": "ask_1", "data": {"toolName": "ask_user", "arguments": {"message": "Q", "requestedSchema": {"type": "object", "properties": {"answer": {"type": "string", "enum": ["Yes", "No"]}}}}}}
        )
        cases = (
            ("missing pi record", HandoffSubcommandFakeHerdr(agent="pi")),
            ("malformed pi line", HandoffSubcommandFakeHerdr(session=_pi_session(bad))),
            ("malformed pi options", HandoffSubcommandFakeHerdr(session=_pi_session(bad_question))),
            ("unsupported harness", HandoffSubcommandFakeHerdr(agent="codex", status="blocked")),
            ("copilot without live id", HandoffSubcommandFakeHerdr(agent="copilot", status="blocked")),
            ("copilot mismatched live id", HandoffSubcommandFakeHerdr(agent="copilot", session={"kind": "id", "value": "99999999-2222-4333-8444-555555555555", "agent": "copilot"}, status="blocked")),
        )
        for label, fake in cases:
            with self.subTest(label):
                code, out, err = self.run_gate(fake)
                self.assertEqual((code, out), (2, ""), label)
                self.assertNotIn("next:", err, label)
        launch = herdr_queue_runner.launch_log_file()
        launch.write_text(json.dumps({"pane": "w:p1", "worker_harness": "pi", "worker_session": str(good_pi)}) + "\n")
        stale = HandoffSubcommandFakeHerdr(session=_pi_session(self.dir / "gone.jsonl"))
        code, out, err = self.run_gate(stale)
        self.assertEqual((code, out), (2, ""))
        with mock.patch.object(Path, "read_bytes", side_effect=OSError("denied")):
            fake = HandoffSubcommandFakeHerdr(session=_pi_session(good_pi))
            code, out, err = self.run_gate(fake)
        self.assertEqual((code, out), (2, ""))
        self.assertNotIn("next:", err)
        events = Path.home() / ".copilot" / "session-state" / copilot_id / "events.jsonl"
        events.write_text(json.dumps({"type": "tool.execution_start", "toolCallId": "ask_bad", "data": {"toolName": "ask_user", "arguments": {"message": "Q", "requestedSchema": []}}}) + "\n")
        fake = HandoffSubcommandFakeHerdr(agent="copilot", session={"kind": "id", "value": copilot_id, "agent": "copilot"}, status="blocked")
        code, out, err = self.run_gate(fake)
        self.assertEqual((code, out, "next:" in err), (2, "", False))


class ProgressSubcommandTests(WorkerRecordTestCase):
    """`progress` shows what a worker is doing from its session record and git."""

    def run_progress(self, fake: Callable, *extra: str) -> tuple[int, str, str]:
        return self.run_command(fake, "progress", *extra)

    @staticmethod
    def call(call_id: str, name: str, **arguments: object) -> dict[str, object]:
        return {"type": "toolCall", "id": call_id, "name": name, "arguments": arguments}

    def test_pi_session_shows_model_spend_text_and_call_outcomes(self) -> None:
        spent = {"model": "m-2", "usage": {"cost": {"total": 0.25}}}
        session = self.session_file(
            {"type": "a-record-type-added-later"},
            _message("assistant", _text_block("checking"), self.call("c1", "bash", command="cd /w && ls\npwd"), timestamp=1000, **spent),
            _message("toolResult", timestamp=2000, toolCallId="c1", isError=False),
            _message("assistant", self.call("c2", "read", offset=5, path="/x"), timestamp=3000, **spent),
            _message("toolResult", timestamp=4000, toolCallId="c2", isError=True),
            _message("assistant", self.call("c3", "todo", items=[1]), timestamp=5000, **spent),
        )
        fake = HandoffSubcommandFakeHerdr(session=_pi_session(session), status="working")
        code, out, err = self.run_progress(fake)
        calls = [
            {"tool": "bash", "argument": "ls pwd", "outcome": "ok"},
            {"tool": "read", "argument": "/x", "outcome": "error"},
            {"tool": "todo", "argument": '{"items": [1]}', "outcome": "running"},
        ]
        expected = {
            "agent": "atk-w1", "status": "working", "harness": "pi", "model": "m-2",
            "last_activity": "1970-01-01T00:00:05+00:00",
            "last_assistant_text": "checking", "tool_calls": calls,
            "spend": {"unit": "USD", "amount": 0.75, "complete": True, "problems": []},
            "worktree": None,
        }
        self.assertEqual((code, json.loads(out) if out else None), (0, expected), err)
        code, out, err = self.run_progress(fake, "--last", "1")
        self.assertEqual((code, json.loads(out)["tool_calls"]), (0, calls[-1:]), err)

    def test_no_calls_is_an_empty_list_and_unpriced_spend_is_incomplete(self) -> None:
        session = self.session_file(_message("assistant", _text_block("hi"), timestamp=1000, model="m"))
        code, out, err = self.run_progress(HandoffSubcommandFakeHerdr(session=_pi_session(session)))
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual((payload["tool_calls"], payload["spend"]["complete"]), ([], False))
        self.assertEqual(len(payload["spend"]["problems"]), 1)

    def test_copilot_session_shows_credits_text_and_call_outcomes(self) -> None:
        def event(second: int, kind: str, **data: object) -> dict[str, object]:
            return {"type": kind, "timestamp": f"2026-01-01T00:00:0{second}.000Z", "data": data}

        session_id = self.copilot(
            event(1, "user.message", content="go"),
            event(2, "assistant.message", content="checking", model="mai"),
            event(3, "session.usage_record", usage={"aiCreditsStatus": "complete", "copilotUsage": {"totalNanoAiu": 2_000_000_000}}),
            event(4, "tool.execution_start", toolCallId="t1", toolName="bash", arguments={"command": "git status"}),
            event(5, "tool.execution_complete", toolCallId="t1", success=False),
            event(6, "assistant.message", content=""),
            event(7, "tool.execution_start", toolCallId="t2", toolName="apply_patch", arguments="a patch"),
            event(8, "an.event_added_later"),
        )
        fake = HandoffSubcommandFakeHerdr(agent="copilot", session={"kind": "id", "value": session_id, "agent": "copilot"})
        code, out, err = self.run_progress(fake)
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(
            (payload["model"], payload["last_activity"], payload["last_assistant_text"]),
            ("mai", "2026-01-01T00:00:07+00:00", "checking"),
        )
        self.assertEqual(payload["spend"], {"unit": "AIC", "amount": 2.0, "complete": True, "problems": []})
        self.assertEqual(
            [tuple(call.values()) for call in payload["tool_calls"]],
            [("bash", "git status", "error"), ("apply_patch", "a patch", "running")],
        )

    def test_unrecognised_records_refuse_with_nothing_on_stdout(self) -> None:
        good = _message("assistant", _text_block("x"), timestamp=1, model="m")
        pi_cases = {
            "no messages": [{"type": "session"}],
            "no timestamp": [_message("assistant", _text_block("x"), model="m")],
            "timestamp out of range": [_message("assistant", _text_block("x"), timestamp=10**30, model="m")],
            "text is not text": [_message("assistant", _text_block(5), timestamp=1, model="m")],
            "result without a call": [good, _message("toolResult", timestamp=2, toolCallId="c9", isError=False)],
            "outcome is not a flag": [
                _message("assistant", self.call("c1", "bash", command="ls"), timestamp=1, model="m"),
                _message("toolResult", timestamp=2, toolCallId="c1", isError="no"),
            ],
        }
        fakes = {}
        for label, records in pi_cases.items():
            path = self.dir / f"{label}.jsonl"
            _write_session(path, *records)
            fakes[label] = HandoffSubcommandFakeHerdr(session=_pi_session(path))
        torn = self.dir / "torn.jsonl"
        _write_session(torn, good)
        torn.write_text(torn.read_text() + "{not json}\n")
        fakes["bad line"] = HandoffSubcommandFakeHerdr(session=_pi_session(torn))
        fakes["no file"] = HandoffSubcommandFakeHerdr(session=_pi_session(self.dir / "gone.jsonl"))
        for label, fake in fakes.items():
            with self.subTest(label):
                code, out, _ = self.run_progress(fake)
                self.assertEqual((code, out), (2, ""))
        start = {"type": "user.message", "timestamp": "2026-01-01T00:00:01Z", "data": {}}
        copilot_cases = {
            "no messages": {"type": "session.start", "data": {}},
            "renamed tool event": {"type": "tool.started", "timestamp": "2026-01-01T00:00:02Z", "data": {}},
            "call without a name": {"type": "tool.execution_start", "timestamp": "2026-01-01T00:00:02Z", "data": {"toolCallId": "t", "arguments": {}}},
            "call without an id": {"type": "tool.execution_start", "timestamp": "2026-01-01T00:00:02Z", "data": {"toolName": "bash", "arguments": {"command": "ls"}}},
            "not an object": [],
        }
        for label, record in copilot_cases.items():
            with self.subTest(f"copilot {label}"):
                records = [record] if label == "no messages" else [start, record]
                session_id = self.copilot(*records)
                session = {"kind": "id", "value": session_id, "agent": "copilot"}
                code, out, _ = self.run_progress(HandoffSubcommandFakeHerdr(agent="copilot", session=session))
                self.assertEqual((code, out), (2, ""))

    def test_default_output_is_capped_however_long_the_texts_are(self) -> None:
        for filler in ("x", "\U0001f600", "\x01"):
            with self.subTest(repr(filler)):
                long = filler * 5000
                session = self.session_file(
                    *(
                        _message("assistant", _text_block(long), self.call(f"c{i}", long, command=long), timestamp=i, model=long)
                        for i in range(30)
                    )
                )
                code, out, err = self.run_progress(HandoffSubcommandFakeHerdr(session=_pi_session(session)))
                self.assertEqual((code, len(json.loads(out)["tool_calls"])), (0, 10), err)
                self.assertLessEqual(len(out.encode()), 6000)
                self.assertGreater(len(json.dumps(json.loads(out)["last_assistant_text"])), 780)

    def test_wrong_pane_and_other_harnesses(self) -> None:
        code, out, err = self.run_progress(HandoffSubcommandFakeHerdr(pane="w:other"))
        self.assertEqual((code, json.loads(out)["state"]), (3, "wrong-worker"), err)
        for harness in ("agy", "codex", None):
            with self.subTest(harness):
                code, out, err = self.run_progress(HandoffSubcommandFakeHerdr(agent=harness))
                name = harness or "unknown"
                self.assertEqual((code, out, name in err), (2, "", True))

    def test_worktree_counts_come_from_git(self) -> None:
        root, worktree = self.dir / "repo", self.dir / "repo-atk-item"
        worktree.mkdir()
        launch = herdr_queue_runner.launch_log_file()
        launch.parent.mkdir(parents=True, exist_ok=True)
        session = self.session_file(_message("user", _text_block("go"), timestamp=1))
        fake = HandoffSubcommandFakeHerdr(session=_pi_session(session))
        outputs = {"rev-parse": str(worktree) + "\n", "rev-list": "3\n", "diff": "10\t2\ta.py\n-\t-\tb.png\n1\t0\tc.py\n", "ls-files": "u1\0u 2\0"}
        calls: list[tuple[list[str], dict[str, object]]] = []

        def run_git(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append((args, kwargs))
            failed = args[0] not in outputs
            return subprocess.CompletedProcess(args, int(failed), outputs.get(args[0], ""), "")

        def run(agent: str) -> tuple[int, str, str]:
            launch.write_text(json.dumps({"pane": "w:p1", "agent": agent, "slug": "atk-item"}) + "\n")
            with (
                mock.patch.object(herdr_queue_runner, "resolve_backlog_item", return_value={"integration_branch": "rel"}),
                mock.patch.object(herdr_queue_runner, "resolve_item_repos", return_value={root}),
                mock.patch.object(herdr_queue_runner.worktree_provenance, "_merge_target", side_effect=lambda _path, branch: (f"refs/heads/{branch}", None)),
                mock.patch.object(herdr_queue_runner.cli_common, "run_git", run_git),
            ):
                return self.run_progress(fake)

        code, out, err = run("atk-w1")
        self.assertEqual(code, 0, err)
        self.assertEqual(
            json.loads(out)["worktree"],
            {"path": str(worktree), "commits": 3, "added": 11, "removed": 2, "untracked": 2},
        )
        self.assertIn(["rev-list", "--count", "refs/heads/rel..HEAD"], [args for args, _ in calls])
        for _, kwargs in calls:
            self.assertEqual(kwargs, {"cwd": worktree, "env": {"GIT_OPTIONAL_LOCKS": "0"}})
        code, out, err = run("another-agent")
        self.assertEqual((code, json.loads(out)["worktree"]), (0, None), err)
        del outputs["diff"]
        code, out, _ = run("atk-w1")
        self.assertEqual((code, out), (2, ""))


class OutcomeStateTests(unittest.TestCase):
    """Every answer/handoff JSON outcome state is declared once and documented."""

    ANSWER_STATES = {
        "answered",
        "worker-not-asking",
        "whole-decision-needed",
        "answer-rejected",
        "wrong-worker",
        "record-unreadable",
        "channel-unwritable",
        "herdr-refused",
        "after-input",
        "answered-elsewhere",
        "unconfirmed",
    }
    HANDOFF_STATES = {"line-found", "stale-line", "no-line", "wrong-worker"}
    GATE_STATES = {"gate-open", "worker-not-asking", "wrong-worker", "agy-no-picker"}

    @staticmethod
    def _documented_states(doc: str | None) -> set[str]:
        text = inspect.cleandoc(doc or "")
        _, marker, block = text.partition("Each state's")
        assert marker, "state list marker missing"
        entries: set[str] = set()
        for line in block.splitlines():
            if not line.startswith("``"):
                continue
            match = re.match(r"^``([a-z][a-z0-9_-]*)``:\s+(\S.*)$", line.strip())
            assert match, f"malformed state entry: {line!r}"
            entries.add(match.group(1))
        return entries

    def test_state_enum_is_the_closed_set(self) -> None:
        self.assertTrue(issubclass(herdr_queue_runner.OutcomeState, StrEnum))
        self.assertEqual(
            {state.value for state in herdr_queue_runner.OutcomeState},
            self.ANSWER_STATES
            | self.GATE_STATES
            | {"line-found", "stale-line", "no-line", "granted", "frozen-files"},
        )

    def test_answer_docstring_documents_exactly_the_answer_states(self) -> None:
        self.assertEqual(
            self._documented_states(herdr_queue_runner.cmd_answer.__doc__),
            self.ANSWER_STATES,
        )

    def test_handoff_docstring_documents_exactly_the_handoff_states(self) -> None:
        self.assertEqual(
            self._documented_states(herdr_queue_runner.cmd_handoff.__doc__),
            self.HANDOFF_STATES,
        )

    def test_gate_docstring_documents_exactly_the_gate_states(self) -> None:
        self.assertEqual(
            self._documented_states(herdr_queue_runner.cmd_gate.__doc__),
            self.GATE_STATES,
        )

    def test_subcommand_help_renders_the_state_list(self) -> None:
        for subcommand, expected in (
            ("answer", self.ANSWER_STATES),
            ("handoff", self.HANDOFF_STATES),
            ("gate", self.GATE_STATES),
        ):
            with self.subTest(subcommand=subcommand):
                sys.argv = ["herdr_queue_runner.py", subcommand, "--help"]
                out, err = io.StringIO(), io.StringIO()
                with (
                    redirect_stdout(out),
                    redirect_stderr(err),
                    self.assertRaises(SystemExit) as caught,
                ):
                    herdr_queue_runner.main()
                self.assertEqual(caught.exception.code, 0, err.getvalue())
                self.assertEqual(
                    self._documented_states(out.getvalue()), expected, out.getvalue()
                )

    def test_handoff_help_documents_stale_line_next_step(self) -> None:
        sys.argv = ["herdr_queue_runner.py", "handoff", "--help"]
        out, err = io.StringIO(), io.StringIO()
        with (
            redirect_stdout(out),
            redirect_stderr(err),
            self.assertRaises(SystemExit) as caught,
        ):
            herdr_queue_runner.main()
        self.assertEqual(caught.exception.code, 0, err.getvalue())
        flat = " ".join(out.getvalue().split())
        for token in ("stale-line", "needs_manual", "do not land", "re-read", "send back", "park"):
            self.assertIn(token, flat)

    def test_top_level_help_names_stale_line(self) -> None:
        sys.argv = ["herdr_queue_runner.py", "--help"]
        out, err = io.StringIO(), io.StringIO()
        with (
            redirect_stdout(out),
            redirect_stderr(err),
            self.assertRaises(SystemExit) as caught,
        ):
            herdr_queue_runner.main()
        self.assertEqual(caught.exception.code, 0, err.getvalue())
        self.assertIn("stale-line", out.getvalue())


class WatchGuardErrorTests(unittest.TestCase):
    """Guard denies come from a temp audit trail; herdr is faked at its edge."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.audit = self.root / "data" / "guard_rails_audit.jsonl"
        self.audit.parent.mkdir(parents=True, exist_ok=True)
        self.ledger = self.root / "launch.jsonl"
        self.state = self.root / "watch.json"
        self.worker = "test-worker"
        self._write_ledger()

    def _write_ledger(self, *, agent: str = "atk-w1", slug: str | None = None) -> None:
        record = {"ts": "2026-12-20T01:00:00+00:00", "kind": "worker",
                  "agent": agent, "pane": "p1",
                  "slug": self.worker if slug is None else slug}
        self.ledger.write_text(json.dumps(record) + "\n", encoding="utf-8")

    @staticmethod
    def _working() -> dict[str, object]:
        return {"name": "atk-w1", "agent_status": "working",
                "state_change_seq": 5, "pane_id": "p1"}

    def _row(self, *, rule: str = "worker-guard-error", worker: str | None = None,
             nonce: str = "nonce-1", ts: str = "2026-12-20T01:10:00+00:00") -> str:
        return json.dumps({"ts": ts, "harness": "pi", "tool": "bash", "target": "",
                           "rule": rule, "decision": "deny",
                           "worker": self.worker if worker is None else worker,
                           "nonce": nonce})

    def _append(self, line: str) -> None:
        with self.audit.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def run_watch(self, *args: str, on_poll: Callable[[int], None] | None = None,
                  agents: tuple[str, ...] = ("atk-w1",), listing: object = None) -> tuple[int, str, str]:
        real = herdr_queue_runner.agent_toolkit_paths.path_for

        def path_for(domain: str) -> Path:
            return self.audit if domain == "guard-rail-log" else real(domain)

        fake = WatchFakeHerdr(listing or [[self._working()]], on_poll=on_poll)
        with (mock.patch.object(herdr_queue_runner, "herdr", fake),
              mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
              mock.patch.object(herdr_queue_runner, "launch_log_file", lambda: self.ledger),
              mock.patch.object(herdr_queue_runner.agent_toolkit_paths, "path_for", path_for),
              mock.patch.dict(os.environ, {"HERDR_ENV": "1"})):
            sys.argv = ["herdr_queue_runner.py", "watch", *agents,
                        "--state", str(self.state), "--timeout-s", "1", *args]
            out, err = io.StringIO(), io.StringIO()
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    herdr_queue_runner.main()
            except SystemExit as exc:
                return int(exc.code or 0), out.getvalue(), err.getvalue()
        return 0, out.getvalue(), err.getvalue()

    def test_guard_deny_reports_while_working_and_stays_until_acked(self) -> None:
        code, out, _ = self.run_watch(on_poll=lambda n: self._append(self._row()) if n == 1 else None)
        self.assertEqual(code, 0)
        report = json.loads(out)
        entry = report["errors"]["atk-w1"]
        self.assertEqual((entry["type"], entry["worker"]), ("worker-guard-error", self.worker))
        self.assertTrue(entry["ack"].startswith("error:atk-w1:-:guard-"))
        self.assertEqual(report["attention"]["atk-w1"]["status"], "failed")
        code, out, _ = self.run_watch()
        self.assertEqual(code, 0)
        self.assertIn("atk-w1", json.loads(out)["errors"])
        code, out, _ = self.run_watch("--ack-error", entry["ack"])
        self.assertEqual(code, 124)
        self.assertNotIn("errors", json.loads(out))
        code, out, _ = self.run_watch(on_poll=lambda n: self._append(self._row(nonce="n2")) if n == 1 else None)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["errors"]["atk-w1"]["worker"], self.worker)

    def test_other_rules_and_workers_are_silent(self) -> None:
        for row in (self._row(rule="default-allow"), self._row(worker="some-other-worker")):
            with self.subTest(row=row):
                self.state.unlink(missing_ok=True)
                self.audit.write_text("", encoding="utf-8")
                self._write_ledger()
                code, out, _ = self.run_watch(on_poll=lambda n, row=row: self._append(row) if n == 1 else None)
                self.assertEqual(code, 124)
                self.assertNotIn("errors", json.loads(out))
        # Positive control: a matching deny still reports.
        self.state.unlink(missing_ok=True)
        self.audit.write_text("", encoding="utf-8")
        code, out, _ = self.run_watch(on_poll=lambda n: self._append(self._row()) if n == 1 else None)
        self.assertEqual(code, 0)
        self.assertIn("atk-w1", json.loads(out)["errors"])

    def test_rows_from_workers_outside_the_watch_are_not_stored(self) -> None:
        self._write_ledger(agent="another-worker")
        code, out, _ = self.run_watch(on_poll=lambda n: self._append(self._row()) if n == 1 else None)
        self.assertEqual(code, 124)
        self._write_ledger()
        code, out, _ = self.run_watch(on_poll=lambda n: self._append(self._row(nonce="new")) if n == 1 else None)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["errors"]["atk-w1"]["worker"], self.worker)

    def test_problem_ack_is_per_agent(self) -> None:
        with self.ledger.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"ts": "2026-12-20T01:00:00+00:00",
                                     "agent": "atk-w2", "pane": "p2",
                                     "slug": "other-worker"}) + "\n")
        listing = [[self._working(),
                    {"name": "atk-w2", "agent_status": "working",
                     "state_change_seq": 6, "pane_id": "p2"}]]
        code, out, _ = self.run_watch(agents=("atk-w1", "atk-w2"), listing=listing,
                                      on_poll=lambda n: self._append("{not json") if n == 1 else None)
        self.assertEqual(code, 0)
        entries = json.loads(out)["errors"]
        self.assertEqual(set(entries), {"atk-w1", "atk-w2"})
        self.assertNotEqual(entries["atk-w1"]["ack"], entries["atk-w2"]["ack"])
        code, out, _ = self.run_watch("--ack-error", entries["atk-w1"]["ack"],
                                      agents=("atk-w1", "atk-w2"), listing=listing)
        self.assertEqual(code, 0)
        self.assertEqual(set(json.loads(out)["errors"]), {"atk-w2"})

    def test_deny_outranks_an_earlier_malformed_row(self) -> None:
        def on_poll(n: int) -> None:
            if n == 1:
                self._append("{not json")
                self._append(self._row(nonce="valid"))
        code, out, _ = self.run_watch(on_poll=on_poll)
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual(report["errors"]["atk-w1"]["type"], "worker-guard-error")
        self.assertEqual(report["attention"]["atk-w1"]["status"], "failed")

    def test_rows_older_than_the_launch_are_ignored_after_a_reset(self) -> None:
        code, out, _ = self.run_watch()  # seed the cursor
        self.assertEqual(code, 124)
        old = self._row(nonce="old", ts="2026-12-19T01:10:00+00:00")
        self.audit.unlink(missing_ok=True)
        self.audit.write_text(old + "\n", encoding="utf-8")
        code, out, _ = self.run_watch()
        self.assertEqual(code, 124)
        self.assertNotIn("errors", json.loads(out))
        self.audit.unlink()
        self.audit.write_text(old + "\n" + self._row(nonce="new") + "\n", encoding="utf-8")
        code, out, _ = self.run_watch()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["errors"]["atk-w1"]["worker"], self.worker)

    def test_non_object_audit_row_reports_a_problem(self) -> None:
        code, out, _ = self.run_watch(on_poll=lambda n: self._append("[]") if n == 1 else None)
        self.assertEqual(code, 0)
        entry = json.loads(out)["errors"]["atk-w1"]
        self.assertIn("guard-audit-invalid-row@line:1", entry["problems"])

    def test_corrupt_pending_problems_state_is_refused(self) -> None:
        state = {
            "agents": {}, "membership": [], "pending_gone": [],
            "guard_pending": {"guard-x": {"agent": "atk-w1", "worker": "w",
                                            "at": "t", "message": None,
                                            "problems": [123]}},
        }
        with self.assertRaises(herdr_queue_runner.RefusedError):
            herdr_queue_runner._validate_watch_state(state)

    def test_unreadable_trail_is_a_reported_problem(self) -> None:
        self.audit.mkdir()
        code, out, _ = self.run_watch()
        self.assertEqual(code, 0)
        entry = json.loads(out)["errors"]["atk-w1"]
        self.assertIsNone(entry["message"])
        self.assertIn("guard-audit-unreadable", entry["problems"])

    def test_malformed_row_problem_survives_a_reload_until_acked(self) -> None:
        code, out, _ = self.run_watch(on_poll=lambda n: self._append("{not json") if n == 1 else None)
        self.assertEqual(code, 0)
        entry = json.loads(out)["errors"]["atk-w1"]
        self.assertEqual(entry["problems"], ["guard-audit-unparseable@line:1"])
        code, out, _ = self.run_watch()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["errors"]["atk-w1"]["problems"],
                         ["guard-audit-unparseable@line:1"])
        code, out, _ = self.run_watch("--ack-error", entry["ack"])
        self.assertEqual(code, 124)
        self.assertNotIn("errors", json.loads(out))

if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
