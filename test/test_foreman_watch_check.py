#!/usr/bin/env python3
"""Tests for foreman_watch_check.py; herdr, locks and run files are faked."""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402, F401
import foreman_queue  # noqa: E402
import foreman_watch_check as check  # noqa: E402
import herdr_queue_runner as runner  # noqa: E402


class WatchCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.foreman = Path(tmp.name) / "foreman"
        self.foreman.mkdir()
        self._p("foreman_queue.foreman_dir", lambda: self.foreman)
        self._p("herdr_queue_runner.foreman_authority.foreman_dir", lambda: self.foreman)
        self.calls: list[list[str]] = []
        self._p("herdr_queue_runner.herdr", self._herdr)

    def _p(self, target: str, value: object) -> None:
        patcher = mock.patch(target, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _herdr(self, argv: list[str], *, timeout: float | None = None) -> object:
        self.calls.append(argv)
        return {"result": {"agents": self.agents}}

    def _busy(self, status: str = "working") -> None:
        (self.foreman / "run-a-coordinator.json").write_text('{"session_id": "s-1"}')
        foreman_queue.add("run-a", ["item-one"])
        self.agents = [
            {"name": "item-one", "agent_status": status, "state_change_seq": 1}
        ]

    def _arm(self) -> None:
        state = runner.run_watch_state_path("run-a")
        state.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(state.with_name(state.name + ".lock"), os.O_CREAT | os.O_RDONLY, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(os.close, fd)

    def test_block_names_run_and_workers(self) -> None:
        self._busy()
        result = check.decide({"session_id": "s-1"})
        assert result is not None
        self.assertEqual(result["decision"], "block")
        self.assertIn("run-a", result["reason"])
        self.assertIn("item-one", result["reason"])
        self.assertTrue(self.calls)

    def test_session_keys_and_retry_flag(self) -> None:
        self._busy()
        self.assertIsNone(check.decide({"session_id": "s-1", "stop_hook_active": True}))
        self.assertIsNone(check.decide({"sessionId": "other"}))
        self.assertIsNone(check.decide({}))
        self.assertEqual(self.calls, [])
        for hook_input in ({"sessionId": "s-1"}, {"session_id": "s-1", "stop_hook_active": "false"}):
            result = check.decide(hook_input)
            assert result is not None
            self.assertEqual(result["decision"], "block")

    def test_armed_and_non_working_are_silent(self) -> None:
        for status in ("blocked", "done", "idle", "gone"):
            with self.subTest(status=status):
                self.agents = (
                    [] if status == "gone" else [
                        {"name": "item-one", "agent_status": status, "state_change_seq": 1}
                    ]
                )
                (self.foreman / "run-a-coordinator.json").write_text('{"session_id": "s-1"}')
                foreman_queue.add("run-a", ["item-one"])
                self.assertIsNone(check.decide({"session_id": "s-1"}))
                foreman_queue.remove("run-a", ["item-one"])
                (self.foreman / "run-a-coordinator.json").unlink()
        self._busy()
        self._arm()
        self.assertIsNone(check.decide({"session_id": "s-1"}))

    def test_failures_block_with_reasons(self) -> None:
        self._busy()
        (self.foreman / "run-b-coordinator.json").write_text("{not json")
        self._p("herdr_queue_runner._watch_lock_held", mock.Mock(side_effect=OSError("no lock")))
        result = check.decide({"session_id": "s-1"})
        assert result is not None
        self.assertIn("no lock", result["reason"])
        self._p("herdr_queue_runner._watch_lock_held", lambda _path: False)
        self._busy("working-renamed")
        result = check.decide({"session_id": "s-1"})
        assert result is not None
        self.assertIn("working-renamed", result["reason"])

    def test_herdr_timeout_is_bounded_and_reported(self) -> None:
        self._busy()
        self.timeouts: list[float] = []

        def timeout(*_args: object, **kwargs: object) -> object:
            self.timeouts.append(kwargs["timeout"])
            raise subprocess.TimeoutExpired("herdr", 1)

        self._p("herdr_queue_runner.herdr", timeout)
        result = check.decide({"session_id": "s-1"})
        assert result is not None
        self.assertIn("timed out", result["reason"])
        self.assertLessEqual(self.timeouts[0], 4.0)

    def test_other_agents_never_trigger_a_warning(self) -> None:
        self._busy("done")
        self.agents += [
            {"name": name, "agent_status": status, "state_change_seq": 1}
            for name, status in (("x", "unknown"), ("x", "working"))
        ]
        self.assertIsNone(check.decide({"session_id": "s-1"}))
        self.agents[0]["agent_status"] = "working"
        result = check.decide({"session_id": "s-1"})
        assert result is not None
        self.assertNotIn("x (", result["reason"])

    def test_coordinator_helpers_are_latest_wins(self) -> None:
        foreman_queue.record_coordinator("run-a", None)
        self.assertFalse((self.foreman / "run-a-coordinator.json").exists())
        for run, sid in (("run-a", "s-1"), ("run-b", "s-2"), ("run-a", "s-2")):
            foreman_queue.record_coordinator(run, sid)
        self.assertEqual(foreman_queue.coordinated_runs("s-1"), [])
        self.assertEqual(sorted(foreman_queue.coordinated_runs("s-2")), ["run-a", "run-b"])


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
