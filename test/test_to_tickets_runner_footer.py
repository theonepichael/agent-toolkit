#!/usr/bin/env python3
"""to_tickets_runner.py's failure-contract adoption: footers, states, exits."""

from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402

import agent_toolkit_paths  # noqa: E402
import failure_contract  # noqa: E402
import test_layouts  # noqa: E402
import to_tickets_runner as runner  # noqa: E402
import work_tracker  # noqa: E402

_SHARED = {
    failure_contract.SharedState.USAGE,
    failure_contract.SharedState.INTERRUPTED,
    failure_contract.SharedState.UNCLASSIFIED,
}


def _run_main(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with patch.object(sys, "argv", ["to_tickets_runner.py", *argv]):
        with patch("sys.stdout", out), patch("sys.stderr", err):
            try:
                runner.main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
                return code, out.getvalue(), err.getvalue()
    return 0, out.getvalue(), err.getvalue()


def _assert_footer(test: unittest.TestCase, err: str, state: str) -> None:
    lines = err.rstrip("\n").splitlines()
    test.assertGreaterEqual(len(lines), 2, err)
    test.assertTrue(lines[-2].startswith("[to_tickets_runner] next: "), err)
    test.assertNotEqual(lines[-2], "[to_tickets_runner] next: ", err)
    test.assertEqual(lines[-1], f"[to_tickets_runner] reason={state}", err)
    test.assertEqual(err.count("[to_tickets_runner] reason="), 1, err)
    test.assertEqual(err.count("[to_tickets_runner] next: "), 1, err)


def _item(slug: str, status: str = "open") -> dict:
    return {
        "id": slug,
        "created": "2026-01-01",
        "updated": "2026-01-01",
        "status": status,
        "summary": f"Summary of {slug}",
        "category": "feature",
        "blocked_by": [],
        "related_files": [],
        "context": "",
        "next_steps": "",
    }


def _ticket(tid: str, blocked_by: list[str] | None = None) -> dict:
    return {
        "id": tid,
        "summary": f"Summary of {tid}",
        "category": "feature",
        "context": "",
        "next_steps": "",
        "related_files": [],
        "blocked_by": blocked_by or [],
    }


class StateTableTests(unittest.TestCase):
    def test_advice_covers_enum_and_shared_states(self) -> None:
        self.assertEqual(set(runner._ADVICE), set(runner.RunnerState) | _SHARED)

    def test_no_undeclared_shared_next_step(self) -> None:
        self.assertEqual(failure_contract.shared_next_step_violations(runner._ADVICE), [])

    def test_tracker_owned_advice_is_referenced_not_copied(self) -> None:
        self.assertIs(
            runner._ADVICE[runner.RunnerState.MACHINE_ID],
            work_tracker._ADVICE[work_tracker.TrackerState.MACHINE_ID],
        )
        self.assertIs(
            runner._ADVICE[runner.RunnerState.STORE_UNREADABLE],
            work_tracker._ADVICE[work_tracker.TrackerState.STORE_UNREADABLE],
        )
        self.assertIn(
            "work_tracker.py machine-id --repair",
            runner._ADVICE[runner.RunnerState.MACHINE_ID],
        )


class FooterCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp())
        test_layouts.activate_sandbox_home(self.tmpdir, self.addCleanup)
        self.data_dir = agent_toolkit_paths.path_for("work-items")
        self.data_dir.mkdir(parents=True)
        (self.data_dir / "_machine_id").write_text("0ee2ec8d")
        self.batch_path = self.tmpdir / "batch.json"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def _write_batch(self, tickets: list[dict], path: Path | None = None) -> Path:
        target = path or self.batch_path
        target.write_text(json.dumps(tickets))
        return target

    def _run(self, *args: str) -> tuple[int, str, str]:
        return _run_main(["run", *args])

    def test_usage_errors_and_success_footer_boundary(self) -> None:
        code, _out, err = _run_main(["--no-such-flag"])
        self.assertEqual(code, 2)
        _assert_footer(self, err, "usage")

        code, _out, err = _run_main([])
        self.assertEqual(code, 2)
        _assert_footer(self, err, "usage")

        self._write_batch([_ticket("solo-ticket")])
        code, _out, err = self._run(str(self.batch_path))
        self.assertEqual(code, 0, err)
        self.assertIn("solo-ticket", [i["id"] for i in work_tracker.load_items()])
        self.assertNotIn("reason=", err)
        self.assertNotIn("next:", err)

    def test_bad_batch_file_state_and_no_writes(self) -> None:
        malformed = (
            self.batch_path.parent
            / "bad-fallback=forged [to_tickets_runner] next: forged.json"
        )
        malformed.write_text("{not json")
        code, _out, err = self._run(str(malformed))
        self.assertEqual(code, 1)
        _assert_footer(self, err, "batch-invalid")
        self.assertNotIn("fallback=", err)
        self.assertNotIn("[to_tickets_runner] next: forged", err)
        self.assertIn("redacted marker", err)
        self.assertFalse(self.data_dir.joinpath("items.json").exists())

    def test_stale_state_state_preserves_sidecar(self) -> None:
        self._write_batch([_ticket("solo-ticket")])
        state_path = runner._state_path(self.batch_path)
        runner.write_state(
            self.batch_path, {"batch_hash": "stale-hash", "added": {}}
        )
        before = state_path.read_text()
        code, _out, err = self._run(str(self.batch_path))
        self.assertEqual(code, 1)
        _assert_footer(self, err, "stale-state")
        self.assertEqual(state_path.read_text(), before)
        self.assertIn(str(state_path), err)
        self.assertNotIn("delete", err)
        self.assertEqual(work_tracker.load_items(), [])

    def test_bad_batch_schema_names_batch_path(self) -> None:
        self.batch_path.write_text("[]")
        code, _out, err = self._run(str(self.batch_path))
        self.assertEqual(code, 1)
        _assert_footer(self, err, "batch-invalid")
        self.assertIn(str(self.batch_path), err)

    def test_slug_collision_state_names_batch_file(self) -> None:
        work_tracker.save_items([_item("solo-ticket")])
        self._write_batch([_ticket("solo-ticket")])
        code, _out, err = self._run(str(self.batch_path))
        self.assertEqual(code, 1)
        _assert_footer(self, err, "slug-collision")
        self.assertIn(str(self.batch_path), err)

    def test_duplicate_archived_slug_maps_to_slug_collision(self) -> None:
        work_tracker.save_archive([_item("archived-ticket")])
        self._write_batch([_ticket("archived-ticket")])
        code, _out, err = self._run(str(self.batch_path))
        self.assertEqual(code, 1)
        _assert_footer(self, err, "slug-collision")
        self.assertIn(str(self.batch_path), err)

    def test_obe_blocker_maps_to_batch_invalid(self) -> None:
        work_tracker.save_items([_item("old-thing", status="obe")])
        self._write_batch([_ticket("new-thing", blocked_by=["old-thing"])])
        code, _out, err = self._run(str(self.batch_path))
        self.assertEqual(code, 1)
        _assert_footer(self, err, "batch-invalid")
        self.assertIn("old-thing", err)

    def test_machine_id_refusal_exits_3_and_creates_nothing(self) -> None:
        self._write_batch([_ticket("never-made")])
        (self.data_dir / "_machine_id").write_text("bad id!")
        code, _out, err = self._run(str(self.batch_path))
        self.assertEqual(code, 3)
        _assert_footer(self, err, "machine-id")
        self.assertIn("work_tracker.py machine-id --repair", err)
        self.assertNotIn("(repair:", err)
        self.assertFalse((self.data_dir / "items.json").exists())

    def test_damaged_store_then_rerun_resumes_partial_batch(self) -> None:
        self._write_batch(
            [
                _ticket("step-one"),
                _ticket("step-two", blocked_by=["step-one"]),
            ]
        )
        work_tracker.save_items([_item("step-one")])
        runner.write_state(
            self.batch_path,
            {
                "batch_hash": runner._batch_hash(self.batch_path),
                "added": {"step-one": True},
            },
        )
        (self.data_dir / "pending_items.json").write_text("{not json")
        items_before = (self.data_dir / "items.json").read_bytes()
        state_path = runner._state_path(self.batch_path)
        state_before = state_path.read_text()
        journal = self.data_dir / "journal.jsonl"
        journal_before = journal.read_bytes() if journal.exists() else None

        code, _out, err = self._run(str(self.batch_path))
        self.assertEqual(code, 1)
        _assert_footer(self, err, "store-unreadable")
        self.assertNotIn("restore from backup", err)
        self.assertEqual((self.data_dir / "items.json").read_bytes(), items_before)
        self.assertEqual(state_path.read_text(), state_before)
        self.assertEqual(
            journal.read_bytes() if journal.exists() else None, journal_before
        )

        (self.data_dir / "pending_items.json").write_text(
            json.dumps({"schema_version": 1, "items": []})
        )
        code, _out, err = self._run(str(self.batch_path))
        self.assertEqual(code, 0, err)
        self.assertNotIn("reason=", err)
        self.assertNotIn("next:", err)
        ids = [item["id"] for item in work_tracker.load_items()]
        self.assertEqual(ids, ["step-one", "step-two"])


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
