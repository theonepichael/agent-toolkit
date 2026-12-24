#!/usr/bin/env python3
"""Tests for to_tickets_runner.py. Run with: python3 test_to_tickets_runner.py"""

import argparse
import fcntl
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
import test_layouts  # noqa: E402
import agent_toolkit_paths  # noqa: E402
import cli_common  # noqa: E402
import work_tracker
import to_tickets_runner as runner


def make_item(slug, blocked_by=None, status="open"):
    return {
        "id": slug,
        "created": "2026-01-01",
        "updated": "2026-01-01",
        "status": status,
        "summary": f"Summary of {slug}",
        "category": "feature",
        "blocked_by": blocked_by or [],
        "related_files": [],
        "context": "",
        "next_steps": "",
    }


def make_ticket(tid, summary=None, blocked_by=None):
    return {
        "id": tid,
        "summary": summary or f"Summary of {tid}",
        "category": "feature",
        "context": "",
        "next_steps": "",
        "related_files": [],
        "blocked_by": blocked_by or [],
    }


class RunnerTestCase(unittest.TestCase):
    """Base fixture: isolated tempdirs standing in for the backlog store and batch file."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        test_layouts.activate_sandbox_home(Path(self.tmpdir), self.addCleanup)
        data_dir = agent_toolkit_paths.path_for("work-items")
        self.items_file = data_dir / "items.json"
        self.pending_file = data_dir / "pending_items.json"
        self.meta_file = data_dir / "_meta.json"
        self.lock_file = data_dir / ".backlog.lock"
        self.journal_file = data_dir / "journal.jsonl"

        self.batch_dir = Path(self.tmpdir) / "batches"
        self.batch_dir.mkdir(parents=True)
        self.batch_path = self.batch_dir / "sample-tickets-batch.json"

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def write_batch(self, tickets):
        self.batch_path.write_text(json.dumps(tickets))

    def seed_items(self, items):
        work_tracker.save_items(items)

    def load_items(self):
        return work_tracker.load_items()


# ── schema validation ──────────────────────────────────────────────────────


class ValidateBatchSchemaTests(unittest.TestCase):
    def test_rejects_non_list(self):
        with self.assertRaises(runner.BatchError):
            runner._validate_batch_schema({"id": "x"})

    def test_rejects_empty_list(self):
        with self.assertRaises(runner.BatchError):
            runner._validate_batch_schema([])

    def test_rejects_missing_id(self):
        with self.assertRaises(runner.BatchError):
            runner._validate_batch_schema([{"summary": "no id"}])

    def test_rejects_missing_summary(self):
        with self.assertRaises(runner.BatchError):
            runner._validate_batch_schema([{"id": "some-slug"}])

    def test_rejects_invalid_slug(self):
        with self.assertRaises(runner.BatchError):
            runner._validate_batch_schema([{"id": "Not_A_Valid_Slug", "summary": "s"}])

    def test_rejects_duplicate_id(self):
        with self.assertRaises(runner.BatchError):
            runner._validate_batch_schema(
                [
                    {"id": "some-slug", "summary": "one"},
                    {"id": "some-slug", "summary": "two"},
                ]
            )

    def test_rejects_non_string_blocked_by_entry(self):
        with self.assertRaises(runner.BatchError):
            runner._validate_batch_schema(
                [{"id": "some-slug", "summary": "s", "blocked_by": [1]}]
            )

    def test_accepts_minimal_ticket_and_fills_defaults(self):
        tickets = runner._validate_batch_schema([{"id": "some-slug", "summary": "s"}])
        self.assertEqual(tickets[0]["category"], "feature")
        self.assertEqual(tickets[0]["blocked_by"], [])
        self.assertEqual(tickets[0]["related_files"], [])

    def test_rejects_empty_acceptance(self):
        with self.assertRaises(runner.BatchError):
            runner._validate_batch_schema(
                [{"id": "some-slug", "summary": "s", "acceptance": {}}]
            )

    def test_accepts_valid_acceptance(self):
        tickets = runner._validate_batch_schema(
            [
                {
                    "id": "some-slug",
                    "summary": "s",
                    "acceptance": {
                        "criteria": [{"text": "c", "refs": []}],
                        "independent_verifier": False,
                    },
                }
            ]
        )
        self.assertEqual(tickets[0]["acceptance"]["criteria"][0]["text"], "c")


# ── ordering / cycle detection ──────────────────────────────────────────────


class ComputeOrderTests(unittest.TestCase):
    def test_single_ticket_no_edges(self):
        tickets = [make_ticket("solo-ticket")]
        order = runner.compute_order(tickets, {})
        self.assertEqual(order, ["solo-ticket"])

    def test_linear_chain_in_declared_order(self):
        tickets = [
            make_ticket("step-one"),
            make_ticket("step-two", blocked_by=["step-one"]),
            make_ticket("step-three", blocked_by=["step-two"]),
        ]
        order = runner.compute_order(tickets, {})
        self.assertEqual(order, ["step-one", "step-two", "step-three"])

    def test_array_order_reversed_still_sorts_correctly(self):
        # Drafted in the opposite order of the true dependency chain — the
        # sort must still place step-one before step-two before step-three.
        tickets = [
            make_ticket("step-three", blocked_by=["step-two"]),
            make_ticket("step-two", blocked_by=["step-one"]),
            make_ticket("step-one"),
        ]
        order = runner.compute_order(tickets, {})
        self.assertEqual(order.index("step-one"), 0)
        self.assertLess(order.index("step-one"), order.index("step-two"))
        self.assertLess(order.index("step-two"), order.index("step-three"))

    def test_dependency_on_existing_slug_is_allowed(self):
        tickets = [make_ticket("new-ticket", blocked_by=["existing-item"])]
        index = {"existing-item": make_item("existing-item")}
        order = runner.compute_order(tickets, index)
        self.assertEqual(order, ["new-ticket"])

    def test_unknown_external_slug_raises(self):
        tickets = [make_ticket("new-ticket", blocked_by=["nonexistent-item"])]
        with self.assertRaises(runner.BatchError):
            runner.compute_order(tickets, {})

    def test_cycle_among_batch_entries_raises(self):
        tickets = [
            make_ticket("ticket-a", blocked_by=["ticket-b"]),
            make_ticket("ticket-b", blocked_by=["ticket-a"]),
        ]
        with self.assertRaises(runner.BatchError):
            runner.compute_order(tickets, {})


# ── state file ───────────────────────────────────────────────────────────


class StateFileTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.batch_path = Path(self.tmpdir) / "some-batch.json"
        self.batch_path.write_text(json.dumps([{"id": "x", "summary": "s"}]))

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def test_state_path_derivation(self):
        expected = Path(self.tmpdir) / "some-batch.state.json"
        self.assertEqual(runner._state_path(self.batch_path), expected)

    def test_load_state_returns_none_when_absent(self):
        self.assertIsNone(runner.load_state(self.batch_path))

    def test_write_then_load_round_trips(self):
        runner.write_state(self.batch_path, {"batch_hash": "abc", "added": {"x": True}})
        state = runner.load_state(self.batch_path)
        self.assertEqual(state, {"batch_hash": "abc", "added": {"x": True}})

    def test_write_state_is_atomic_no_tmp_file_left_behind(self):
        state_path = runner._state_path(self.batch_path)
        before = {p.name for p in state_path.parent.iterdir()}
        runner.write_state(self.batch_path, {"batch_hash": "abc", "added": {}})
        # Published, and exactly one new entry — no temp file under any name
        # (the retired fixed "<name>.tmp" included), and the write really ran.
        self.assertEqual(
            runner.load_state(self.batch_path),
            {"batch_hash": "abc", "added": {}},
        )
        self.assertTrue(state_path.is_file())
        after = {p.name for p in state_path.parent.iterdir()}
        self.assertEqual(after - before, {state_path.name})
        self.assertEqual(after, before | {state_path.name})

    def test_failed_write_leaves_the_previous_state_and_no_temp(self):
        state_path = runner._state_path(self.batch_path)
        runner.write_state(self.batch_path, {"batch_hash": "old", "added": {}})
        before = {p.name for p in state_path.parent.iterdir()}
        with patch.object(cli_common.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                runner.write_state(self.batch_path, {"batch_hash": "new", "added": {}})
        self.assertEqual(
            runner.load_state(self.batch_path),
            {"batch_hash": "old", "added": {}},
        )
        after = {p.name for p in state_path.parent.iterdir()}
        self.assertEqual(after, before)

    def test_delete_state_removes_file(self):
        runner.write_state(self.batch_path, {"batch_hash": "abc", "added": {}})
        runner.delete_state(self.batch_path)
        self.assertFalse(runner._state_path(self.batch_path).exists())

    def test_delete_state_is_a_no_op_when_absent(self):
        runner.delete_state(self.batch_path)  # must not raise


# ── run(): end-to-end against a real (temp-redirected) store ──────────────


class RunTests(RunnerTestCase):
    def test_single_ticket_creates_one_item(self):
        self.write_batch([make_ticket("solo-ticket")])
        created = runner.run(self.batch_path)
        self.assertEqual(created, ["solo-ticket"])
        items = self.load_items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], "solo-ticket")

    def test_linear_chain_creates_in_dependency_order(self):
        self.write_batch(
            [
                make_ticket("step-one"),
                make_ticket("step-two", blocked_by=["step-one"]),
            ]
        )
        created = runner.run(self.batch_path)
        self.assertEqual(created, ["step-one", "step-two"])
        items = {i["id"]: i for i in self.load_items()}
        self.assertEqual(items["step-two"]["blocked_by"], ["step-one"])

    def test_reversed_array_order_still_creates_correctly(self):
        self.write_batch(
            [
                make_ticket("step-two", blocked_by=["step-one"]),
                make_ticket("step-one"),
            ]
        )
        created = runner.run(self.batch_path)
        self.assertEqual(created, ["step-one", "step-two"])

    def test_blocked_by_existing_item_is_linked(self):
        self.seed_items([make_item("existing-item")])
        self.write_batch([make_ticket("new-ticket", blocked_by=["existing-item"])])
        runner.run(self.batch_path)
        items = {i["id"]: i for i in self.load_items()}
        self.assertEqual(items["new-ticket"]["blocked_by"], ["existing-item"])

    def test_state_file_deleted_after_full_success(self):
        self.write_batch([make_ticket("solo-ticket")])
        runner.run(self.batch_path)
        self.assertFalse(runner._state_path(self.batch_path).exists())

    def test_unknown_external_slug_raises_before_any_mutation(self):
        self.write_batch([make_ticket("new-ticket", blocked_by=["nonexistent"])])
        with self.assertRaises(runner.BatchError):
            runner.run(self.batch_path)
        self.assertEqual(self.load_items(), [])

    def test_cycle_raises_before_any_mutation(self):
        self.write_batch(
            [
                make_ticket("ticket-a", blocked_by=["ticket-b"]),
                make_ticket("ticket-b", blocked_by=["ticket-a"]),
            ]
        )
        with self.assertRaises(runner.BatchError):
            runner.run(self.batch_path)
        self.assertEqual(self.load_items(), [])

    def test_resume_after_partial_completion_skips_already_added(self):
        self.write_batch(
            [
                make_ticket("step-one"),
                make_ticket("step-two", blocked_by=["step-one"]),
            ]
        )
        # Simulate a prior run that created step-one and recorded state,
        # then was interrupted before step-two.
        self.seed_items([make_item("step-one")])
        runner.write_state(
            self.batch_path,
            {
                "batch_hash": runner._batch_hash(self.batch_path),
                "added": {"step-one": True},
            },
        )
        created = runner.run(self.batch_path)
        self.assertEqual(created, ["step-one", "step-two"])
        items = self.load_items()
        self.assertEqual(len(items), 2)  # step-one not duplicated

    def test_stale_state_file_refuses_to_resume(self):
        self.write_batch([make_ticket("solo-ticket")])
        runner.write_state(
            self.batch_path, {"batch_hash": "stale-hash-does-not-match", "added": {}}
        )
        with self.assertRaises(runner.BatchError):
            runner.run(self.batch_path)
        # The stale state file must not be silently consumed/deleted either.
        self.assertTrue(runner._state_path(self.batch_path).exists())

    def test_unrecorded_slug_collision_aborts_without_skipping(self):
        # An unrelated, pre-existing item happens to share a slug with a
        # freshly drafted ticket — no state file marks it as added by this
        # batch, so this must abort loudly, not be treated as a resume.
        self.seed_items([make_item("solo-ticket")])
        self.write_batch([make_ticket("solo-ticket")])
        with self.assertRaises(runner.SlugCollisionError):
            runner.run(self.batch_path)

    def test_pending_slug_collision_aborts(self):
        work_tracker.save_pending(
            [
                {
                    "id": "solo-ticket",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "d",
                    "kind": "email",
                    "source_ref": {},
                    "context": "",
                    "next_steps": [],
                    "blocking": [],
                    "outcome": None,
                }
            ]
        )
        self.write_batch([make_ticket("solo-ticket")])
        with self.assertRaises(runner.SlugCollisionError):
            runner.run(self.batch_path)

    def test_journal_event_recorded_per_ticket(self):
        self.write_batch([make_ticket("solo-ticket")])
        runner.run(self.batch_path)
        self.assertTrue(self.journal_file.exists())
        lines = self.journal_file.read_text().strip().splitlines()
        self.assertEqual(len(lines), 1)
        entry = json.loads(lines[0])
        self.assertEqual(entry["cmd"], "add")
        self.assertEqual(entry["slug"], "solo-ticket")


# ── data directory self-ensure ─────────────────────────────────────────────


class DataDirSelfEnsureTests(unittest.TestCase):
    """The batch directory holds files agents write, so to_tickets_runner.py owns it.

    The to-tickets skill has the agent write its batch JSON there with its own
    file tools before invoking this script — the same shape that had agents
    running `mkdir -p ~/.claude/data/grill` defensively. Every invocation
    ensures the directory, so that reflex has nothing left to guard against.
    """

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        test_layouts.activate_sandbox_home(Path(self.tmpdir), self.addCleanup)
        self.data_dir = agent_toolkit_paths.path_for("ticket-batches")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def test_ensure_data_dir_creates_missing_directory(self) -> None:
        self.assertFalse(self.data_dir.exists())
        runner.ensure_data_dir()
        self.assertTrue(self.data_dir.is_dir())

    def test_ensure_data_dir_is_idempotent(self) -> None:
        runner.ensure_data_dir()
        marker = self.data_dir / "keep-tickets-batch.json"
        marker.write_text("[]")
        runner.ensure_data_dir()
        self.assertEqual(marker.read_text(), "[]")

    def test_run_subcommand_creates_the_directory(self) -> None:
        self.assertFalse(self.data_dir.exists())
        with (
            patch.object(sys, "argv", ["to_tickets_runner.py", "run", "batch.json"]),
            patch.object(runner, "cmd_run"),
        ):
            runner.main()
        self.assertTrue(self.data_dir.is_dir())

    def test_data_dir_is_not_the_grill_dir(self) -> None:
        """Sharing grill's dir would break its private session glob — assert we don't."""
        import grill

        self.assertNotEqual(runner._data_dir(), grill._data_dir())


class Candidate13ServiceTests(RunnerTestCase):
    """Verify Candidate 13 service seams: validate_batch, plan_order, run_batch with transaction factory."""

    def test_validate_batch_loads_and_validates(self) -> None:
        self.write_batch([make_ticket("item-1", summary="One")])
        tickets = runner.validate_batch(self.batch_path)
        self.assertEqual(len(tickets), 1)
        self.assertEqual(tickets[0]["id"], "item-1")
        self.assertEqual(tickets[0]["summary"], "One")

    def test_plan_order_computes_dependency_order(self) -> None:
        tickets = [
            make_ticket("b-item", blocked_by=["a-item"]),
            make_ticket("a-item"),
        ]
        order = runner.plan_order(tickets, {})
        self.assertEqual(order, ["a-item", "b-item"])

    def test_run_batch_uses_injected_open_transaction_factory(self) -> None:
        self.write_batch([make_ticket("custom-tx-item")])
        called = False

        class FakeTransaction:
            def __init__(self) -> None:
                self._items: list[dict[str, object]] = []
                self._index: dict[str, dict[str, object]] = {}

            def index(self) -> dict[str, dict[str, object]]:
                return self._index

            def pending_items(self) -> list[dict[str, object]]:
                return []

            def add_item(self, req: object) -> None:
                nonlocal called
                called = True
                self._index[req.id] = {"id": req.id}
                return None

        from contextlib import contextmanager

        @contextmanager
        def fake_open_transaction():
            yield FakeTransaction()

        created = runner.run_batch(
            self.batch_path, open_transaction=fake_open_transaction
        )
        self.assertTrue(called)
        self.assertEqual(created, ["custom-tx-item"])

    def test_mid_batch_collision_aborts_immediately(self) -> None:
        # 3 tickets in order: t1, t2, t3.
        # t2 collides with pre-existing store item.
        self.seed_items([make_item("batch-mid-coll-2")])
        self.write_batch(
            [
                make_ticket("batch-mid-coll-1"),
                make_ticket("batch-mid-coll-2", blocked_by=["batch-mid-coll-1"]),
                make_ticket("batch-mid-coll-3", blocked_by=["batch-mid-coll-2"]),
            ]
        )
        with self.assertRaises(runner.SlugCollisionError):
            runner.run_batch(self.batch_path)

        # t1 was committed and recorded in state before collision
        state = runner.load_state(self.batch_path)
        self.assertIsNotNone(state)
        self.assertTrue(state.get("added", {}).get("batch-mid-coll-1"))
        # t3 was never created
        items = {i["id"]: i for i in self.load_items()}
        self.assertIn("batch-mid-coll-1", items)
        self.assertNotIn("batch-mid-coll-3", items)


class TargetRepoWarningTests(RunnerTestCase):
    """`run` warns per created ticket that names no single target repo."""

    def _plan_path(self) -> str:
        return str(agent_toolkit_paths.path_for("plans") / "some-plan.md")

    def _ticket(self, slug: str, path: str, **extra: object) -> dict:
        return {**make_ticket(slug), "related_files": [{"path": path}], **extra}

    def _run_cli(self) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        argv = ["to_tickets_runner.py", "run", str(self.batch_path)]
        with (
            patch("sys.stdout", out),
            patch("sys.stderr", err),
            patch.object(sys, "argv", argv),
        ):
            try:
                runner.main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def _add_warning_line(self, slug: str, path: str) -> str:
        err = io.StringIO()
        with patch("sys.stderr", err), patch("sys.stdout", io.StringIO()):
            work_tracker.cmd_add(
                argparse.Namespace(json=json.dumps(self._ticket(slug, path)), quiet=True)
            )
        return err.getvalue().splitlines()[0]

    def test_plan_only_ticket_warns_the_same_as_add(self) -> None:
        self.write_batch([self._ticket("plan-item", self._plan_path())])
        code, out, err = self._run_cli()
        add_line = self._add_warning_line("added-item", self._plan_path())
        expected = add_line.replace("[add] added-item", "[to-tickets] plan-item")
        self.assertEqual(code, 0)
        self.assertEqual(err.splitlines()[0], expected)
        self.assertEqual(out, "Created 1 ticket(s):\n  plan-item\n")
        self.assertEqual(self.load_items()[0]["status"], "open")

    def test_repo_target_and_no_worker_tickets_stay_quiet(self) -> None:
        plan_path = self._plan_path()
        self.write_batch(
            [
                self._ticket("warn-item", plan_path),
                self._ticket("repo-item", "/repos/app/a.py"),
                self._ticket("opt-item", plan_path, no_worker=True),
            ]
        )
        with patch.object(
            work_tracker,
            "_repo_name_for_path",
            side_effect=lambda path: "app" if path == "/repos/app/a.py" else None,
        ):
            _code, _out, err = self._run_cli()
        self.assertIn("[to-tickets] warn-item: warning — ", err)
        self.assertNotIn("repo-item", err)
        self.assertNotIn("opt-item", err)
        items = {i["id"]: i for i in self.load_items()}
        self.assertTrue(items["opt-item"]["no_worker"])

    def test_resolver_runs_unlocked_and_failure_keeps_outcome(self) -> None:
        self.write_batch(
            [
                self._ticket("boom-item", "/repos/elsewhere/a.py"),
                self._ticket("lock-item", "/repos/elsewhere/b.py"),
            ]
        )
        lock_free: list[bool] = []

        def resolver(path: str) -> None:
            if path.endswith("a.py"):
                raise RuntimeError("resolver exploded")
            with open(self.lock_file, "a+") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_free.append(True)

        with patch.object(work_tracker, "_repo_name_for_path", side_effect=resolver):
            code, out, err = self._run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(lock_free, [True])
        self.assertIn("[to-tickets] lock-item: warning — ", err)
        self.assertNotIn("boom-item: warning", err)
        self.assertEqual(out.splitlines()[0], "Created 2 ticket(s):")
        self.assertEqual(out.splitlines()[1:], ["  boom-item", "  lock-item"])
        self.assertEqual([i["id"] for i in self.load_items()], ["boom-item", "lock-item"])

    def test_mid_batch_collision_still_warns_for_committed_ticket(self) -> None:
        self.seed_items([make_item("taken-item")])
        self.write_batch(
            [
                self._ticket("first-item", self._plan_path()),
                make_ticket("taken-item"),
            ]
        )
        code, _out, err = self._run_cli()
        self.assertEqual(code, 1)
        lines = err.splitlines()
        self.assertIn("[to-tickets] first-item: warning — ", lines[0])
        self.assertTrue(lines[-2].startswith("[to_tickets_runner] next:"))
        self.assertTrue(lines[-1].endswith("reason=slug-collision"))

    def test_non_boolean_no_worker_is_refused_before_any_write(self) -> None:
        self.write_batch(
            [
                self._ticket("good-item", self._plan_path()),
                self._ticket("bad-item", self._plan_path(), no_worker="yes"),
            ]
        )
        code, _out, err = self._run_cli()
        self.assertEqual(code, 1)
        self.assertTrue(err.splitlines()[-1].endswith("reason=batch-invalid"))
        self.assertEqual(self.load_items(), [])


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
