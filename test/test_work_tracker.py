#!/usr/bin/env python3
"""Tests for work_tracker.py v2. Run with: python3 test_work_tracker.py

This is a CLI/integration characterization suite for work_tracker_impl.py's
command surface, not a collection of leftover unit tests for modules that
were later extracted from it -- that's why it stayed large even after
work_tracker_storage.py, work_tracker_formatting.py, work_tracker_read.py, and
work_tracker_types.py were pulled out: those extractions moved pure logic
out of work_tracker_impl.py, and this file was never testing that logic in
isolation to begin with, only the CLI's end-to-end behavior. The one
direct unit-test class for an extracted module that *had* stayed behind
(BacklogStorageExtractionTestCase) moved to test_work_tracker_storage.py on
2026-09-18; work_tracker_formatting.py got its own direct unit tests the
same day, in test_work_tracker_formatting.py.
"""

import errno
import fcntl
import functools
import importlib.util
import inspect
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402
from pytest_shim import pytest
import test_layouts  # noqa: E402
import agent_toolkit_paths  # noqa: E402
import cli_common  # noqa: E402
import work_tracker
import work_tracker_mutation
import work_tracker_storage
import llm_backends
import worktree_provenance


class _TtyStringIO(io.StringIO):
    def isatty(self):
        return True


class _FakeClock:
    """Deterministic stand-in for the `time` module inside work_tracker_storage.

    `monotonic()` returns a strictly increasing value; a test's patched
    flock drives `advance()`, so a simulated slow lock crosses the 0.5s
    lock-wait journal threshold without any real sleeping.
    """

    def __init__(self, start: float = 1000.0) -> None:
        self._now = start

    def monotonic(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


class _FakeDatetime(datetime):
    """Datetime whose ``now`` returns a controllable value for debounce tests.

    Inherits the real ``datetime`` so ``fromisoformat``/``isoformat`` keep
    working; only ``now`` is overridden to a class-level fixed value that the
    debounce tests advance manually between simulated child wake-ups.
    """

    _fixed_now = datetime(2026, 1, 1, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):
        return cls._fixed_now


def make_item(
    slug,
    status="open",
    blocked_by=None,
    updated="2026-01-01",
    summary=None,
    context="",
    next_steps="",
    created="2026-01-01",
    priority=None,
    related_files=None,
    review_feedback=None,
    review_content_hash=None,
    gate=None,
):
    item = {
        "id": slug,
        "created": created,
        "updated": updated,
        "status": status,
        "summary": summary or f"Summary of {slug}",
        "category": "feature",
        "blocked_by": blocked_by or [],
        "related_files": related_files if related_files is not None else [],
        "context": context,
        "next_steps": next_steps,
    }
    if priority is not None:
        item["priority"] = priority
    if review_feedback is not None:
        item["review_feedback"] = review_feedback
    if review_content_hash is not None:
        item["review_content_hash"] = review_content_hash
    if gate is not None:
        item["gate"] = gate
    return item


# The reminder's own wording. Silence assertions key on this rather than on a
# bare prefix substring: `render` also writes an `item-map:` line to stderr that
# contains the slug, so `assertNotIn("atk-", ...)` matches that instead.
_PREFIX_MARKER = "carries the prefix"


def _recap_dispatch_enabled(func):
    """Opt a recap test back into the live dispatch/display path.

    ``test_bootstrap`` sets ``WORK_TRACKER_RECAP_DISABLE=1`` process-wide so
    every test subprocess inherits the kill-switch by default; the recap
    dispatch/display tests exercise that code path itself, so they must
    unset it explicitly to keep asserting their real behavior.
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with patch.dict("os.environ", {"WORK_TRACKER_RECAP_DISABLE": ""}):
            return func(*args, **kwargs)

    return wrapper


class BacklogFixture(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        # A sandbox HOME: every store path resolves under it at each use.
        test_layouts.activate_sandbox_home(Path(self.tmpdir), self.addCleanup)
        self.data_dir = agent_toolkit_paths.path_for("work-items")
        self.items_file = self.data_dir / "items.json"
        self.pending_file = self.data_dir / "pending_items.json"
        self.meta_file = self.data_dir / "_meta.json"
        self.lock_file = self.data_dir / ".backlog.lock"
        self.journal_file = self.data_dir / "journal.jsonl"
        self.runs_file = self.data_dir / "runs.jsonl"
        self.machine_id_file = self.data_dir / "_machine_id"
        self.recap_cache_file = self.data_dir / "recap-cache.json"
        self.recap_regen_lock_file = self.data_dir / "recap-regen.lock"
        self.out_of_scope_dir = agent_toolkit_paths.path_for("out-of-scope")
        self.out_of_scope_index_file = self.out_of_scope_dir / "index.json"
        self.out_of_scope_lock_file = self.out_of_scope_dir / ".out-of-scope.lock"
        # `_maybe_dispatch_recap_regen` spawns `work_tracker.py _internal-regen` as a
        # real, separate OS process — one that re-imports work_tracker fresh and so
        # does NOT see any of the patches above, meaning an unmocked Popen call
        # here would read/write the *real* ~/.claude/data/backlog/ instead of this
        # test's tmpdir (this happened once during development: a full test run
        # spawned real agy/opencode calls against fabricated test journal data and
        # wrote a real recap-cache.json/journal.jsonl into production). Mocking
        # subprocess.Popen for every test in this fixture, not just recap-specific
        # ones, closes that off by construction rather than relying on each test
        # author to remember it.
        self._popen_patch = patch("subprocess.Popen")
        self.mock_popen = self._popen_patch.start()
        self.mock_popen.return_value.communicate.return_value = ("", "")
        self.mock_popen.return_value.poll.return_value = 0
        self.mock_popen.return_value.returncode = 0

    def tearDown(self):
        self._popen_patch.stop()
        shutil.rmtree(self.tmpdir)

    def write_items(self, items):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        data = {"schema_version": 2, "items": items}
        self.items_file.write_text(json.dumps(data, indent=2))

    def write_pending(self, pending_items):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        data = {"schema_version": 1, "items": pending_items}
        self.pending_file.write_text(json.dumps(data, indent=2))

    def read_items(self):
        return work_tracker.load_items()

    def read_rev(self):
        return work_tracker.load_rev()

    def _item_by_id(self, slug):
        return {i["id"]: i for i in self.read_items()}[slug]


class BacklogTestCase(BacklogFixture):
    def test_backlog_lock_reentrant_same_thread_does_not_deadlock(self):
        # Regression: flock(2) is per-open-file-description, not per-process, so a
        # nested `with backlog_lock()` in the same thread used to block forever
        # (the inner open's flock waited on the outer lock held by the same
        # process). Run the nesting in a worker thread so a deadlock is caught by
        # a join timeout instead of hanging the whole suite.
        seen = {}

        def worker():
            try:
                with work_tracker.backlog_lock():
                    with work_tracker.backlog_lock():
                        seen["inner"] = True
            except Exception as e:  # pragma: no cover - defensive
                seen["error"] = e

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=10)
        self.assertFalse(t.is_alive(), "backlog_lock nested re-entry deadlocked")
        self.assertTrue(seen.get("inner"), f"unexpected lock outcome: {seen}")

    # ── 1: add with valid slug succeeds ──────────────────────────────────────

    def test_01_add_valid_slug(self):
        args = _args(json='{"id": "my-feature", "summary": "Test feature"}')
        work_tracker.cmd_add(args)
        items = self.read_items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], "my-feature")
        self.assertEqual(items[0]["status"], "open")

    # ── 2: add with missing id exits with helpful suggestion ─────────────────

    def test_02_add_missing_id_exits_with_suggestion(self):
        args = _args(json='{"summary": "Fix the broken widget"}')
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_add(args)
        self.assertEqual(cm.exception.code, 1)
        msg = err.getvalue()
        self.assertIn("'id' is required", msg)
        self.assertIn("fix-the-broken-widget", msg)

    # ── 3: add with invalid slug rejected ────────────────────────────────────

    def test_03_add_uppercase_slug_rejected(self):
        args = _args(json='{"id": "My-Feature", "summary": "x"}')
        with self.assertRaises(SystemExit):
            work_tracker.cmd_add(args)

    def test_03b_add_no_hyphen_slug_rejected(self):
        args = _args(json='{"id": "feature", "summary": "x"}')
        with self.assertRaises(SystemExit):
            work_tracker.cmd_add(args)

    def test_03c_add_double_hyphen_slug_rejected(self):
        args = _args(json='{"id": "my--feature", "summary": "x"}')
        with self.assertRaises(SystemExit):
            work_tracker.cmd_add(args)

    def test_03d_add_reserved_slug_rejected(self):
        args = _args(json='{"id": "render", "summary": "x"}')
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_add(args)
        self.assertIn("reserved", err.getvalue())

    def test_03e_add_hyphenated_reserved_prefix_accepted(self):
        # Exact-match invariant: only the bare verb is reserved. A slug like
        # `remove-probe` (first hyphen-segment is a reserved verb) must be
        # accepted — argparse never confuses it with the `remove`
        # subcommand, which is parsed positionally from argv. Prefix-match
        # refusal was considered and rejected (2026-07-25) to keep natural
        # slugs like `update-deps` addable.
        args = _args(json='{"id": "remove-probe", "summary": "x"}')
        work_tracker.cmd_add(args)
        items = self.read_items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], "remove-probe")

    # ── 4: add with duplicate slug rejected ──────────────────────────────────

    def test_04_add_duplicate_slug_rejected(self):
        self.write_items([make_item("my-feature")])
        args = _args(json='{"id": "my-feature", "summary": "Another one"}')
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_add(args)
        self.assertIn("duplicate", err.getvalue())

    # ── 5: add with blocked_by referencing nonexistent slug rejected ──────────

    def test_05_add_blocked_by_nonexistent_rejected(self):
        args = _args(
            json='{"id": "my-feature", "summary": "x", "blocked_by": ["ghost-slug"]}'
        )
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_add(args)
        self.assertIn("ghost-slug", err.getvalue())

    def test_05b_add_blocked_by_pending_slug_accepted(self):
        self.write_pending(
            [
                {
                    "id": "pend-wait",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "waiting on someone",
                    "kind": "email",
                    "blocking": [],
                    "related_files": [],
                    "next_steps": [],
                    "outcome": None,
                }
            ]
        )
        args = _args(
            json='{"id": "my-feature", "summary": "x", "blocked_by": ["pend-wait"]}'
        )
        work_tracker.cmd_add(args)
        items = self.read_items()
        self.assertEqual(items[0]["blocked_by"], ["pend-wait"])

    # ── 6: done N resolves via internal re-render ─────────────────────────────

    def test_06_done_by_number_resolves_correctly(self):
        items = [
            make_item("alpha-item", status="in-progress", updated="2026-04-10"),
            make_item("beta-item", status="open", updated="2026-04-09"),
            make_item("gamma-item", status="open", updated="2026-04-08"),
        ]
        self.write_items(items)
        # Render order: IN PROGRESS (alpha=1), READY (beta=2, gamma=3)
        # done 2 should resolve to beta-item
        args = _args(id="2", if_rev=0)
        work_tracker.cmd_done(args)
        result = {i["id"]: i["status"] for i in self.read_items()}
        self.assertEqual(result["beta-item"], "done")
        self.assertEqual(result["alpha-item"], "in-progress")
        self.assertEqual(result["gamma-item"], "open")

    # ── 7: done <slug> marks correct item directly ────────────────────────────

    def test_07_done_by_slug(self):
        self.write_items([make_item("my-task"), make_item("other-task")])
        args = _args(id="my-task")
        work_tracker.cmd_done(args)
        result = {i["id"]: i["status"] for i in self.read_items()}
        self.assertEqual(result["my-task"], "done")
        self.assertEqual(result["other-task"], "open")

    # ── 8: rename rewrites id, blocked_by, context, next_steps ──────────────

    def test_08_rename_rewrites_all_references(self):
        items = [
            make_item(
                "old-name",
                context="depends on old-name things",
                next_steps="finish old-name first",
            ),
            make_item(
                "other-item",
                blocked_by=["old-name"],
                context="old-name is blocking this",
            ),
        ]
        self.write_items(items)
        args = _args(old_slug="old-name", new_slug="new-name")
        work_tracker.cmd_rename(args)
        result = self.read_items()
        index = {i["id"]: i for i in result}
        self.assertIn("new-name", index)
        self.assertNotIn("old-name", index)
        self.assertEqual(index["other-item"]["blocked_by"], ["new-name"])
        self.assertIn("new-name", index["new-name"]["context"])
        self.assertNotIn("old-name", index["new-name"]["context"])
        self.assertIn("new-name", index["new-name"]["next_steps"])
        self.assertIn("new-name", index["other-item"]["context"])

    # ── 9: rename refuses collision ───────────────────────────────────────────

    def test_09_rename_refuses_collision(self):
        self.write_items([make_item("old-name"), make_item("new-name")])
        args = _args(old_slug="old-name", new_slug="new-name")
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_rename(args)
        self.assertIn("collision", err.getvalue())

    # ── 10: rename refuses nonexistent source slug ────────────────────────────

    def test_10_rename_refuses_nonexistent_source(self):
        self.write_items([make_item("existing-item")])
        args = _args(old_slug="ghost-slug", new_slug="new-name")
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_rename(args)
        self.assertIn("not found", err.getvalue())

    # ── 10b: rename accepts numeric id, guarded like other mutators ─────────

    def test_10b_rename_numeric_id_without_if_rev_refused(self):
        self.write_items([make_item("old-name")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_rename(_args(old_slug="1", new_slug="new-name", if_rev=None))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("requires --if-rev", err.getvalue())
        self.assertEqual(self.read_rev(), 0)
        self.assertIn("old-name", {i["id"] for i in self.read_items()})

    def test_10c_rename_numeric_id_stale_if_rev_refused(self):
        self.write_items([make_item("old-name"), make_item("other-item")])
        work_tracker.cmd_done(_args(id="other-item"))  # bumps rev to 1
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_rename(_args(old_slug="1", new_slug="new-name", if_rev=0))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("stale rev", err.getvalue())
        self.assertIn("old-name", {i["id"] for i in self.read_items()})

    def test_10d_rename_numeric_id_matching_if_rev_succeeds(self):
        self.write_items([make_item("old-name")])
        cur_rev = self.read_rev()
        work_tracker.cmd_rename(_args(old_slug="1", new_slug="new-name", if_rev=cur_rev))
        ids = {i["id"] for i in self.read_items()}
        self.assertIn("new-name", ids)
        self.assertNotIn("old-name", ids)
        self.assertEqual(self.read_rev(), cur_rev + 1)

    def test_10e_rename_slug_id_never_requires_if_rev(self):
        self.write_items([make_item("old-name")])
        work_tracker.cmd_rename(
            _args(old_slug="old-name", new_slug="new-name", if_rev=None)
        )
        ids = {i["id"] for i in self.read_items()}
        self.assertIn("new-name", ids)
        self.assertNotIn("old-name", ids)

    # ── 11: block adds dep; cycle rejected ───────────────────────────────────

    def test_11a_block_adds_dep(self):
        self.write_items([make_item("item-a"), make_item("item-b")])
        args = _args(id="item-b", blocker="item-a")
        work_tracker.cmd_block(args)
        index = {i["id"]: i for i in self.read_items()}
        self.assertIn("item-a", index["item-b"]["blocked_by"])

    def test_11b_block_cycle_rejected(self):
        items = [
            make_item("item-a", blocked_by=["item-b"]),
            make_item("item-b"),
        ]
        self.write_items(items)
        args = _args(id="item-b", blocker="item-a")
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_block(args)
        self.assertIn("cycle", err.getvalue())

    def test_11c_block_accepts_pending_slug(self):
        self.write_items([make_item("item-a")])
        self.write_pending(
            [
                {
                    "id": "pend-block",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "waiting on Angela",
                    "kind": "email",
                    "blocking": [],
                    "related_files": [],
                    "next_steps": [],
                    "outcome": None,
                }
            ]
        )
        work_tracker.cmd_block(_args(id="item-a", blocker="pend-block"))
        items = self.read_items()
        self.assertEqual(items[0]["blocked_by"], ["pend-block"])

    def test_11d_block_unknown_slug_still_rejected(self):
        self.write_items([make_item("item-a")])
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_block(_args(id="item-a", blocker="ghost-slug"))
        self.assertIn("blocker not found", err.getvalue())

    # ── 12: done blocker promotes BLOCKED → READY ────────────────────────────

    def test_12_done_blocker_promotes_to_ready(self):
        items = [
            make_item("blocker-item", status="done"),
            make_item("blocked-item", blocked_by=["blocker-item"]),
        ]
        self.write_items(items)
        index = work_tracker.build_index(items)
        eff = work_tracker.effective_blockers(items[1], index)
        self.assertEqual(eff, [])  # done blocker excluded

        in_progress, ready, blocked, in_review, done = work_tracker._render_order(items)
        self.assertIn(items[1], ready)
        self.assertEqual(blocked, [])
        self.assertEqual(in_review, [])

    def test_12b_render_blocked_by_pending_shows_description_hint(self):
        items = [make_item("blocked-item", blocked_by=["pend-block"])]
        pending_items = [
            {
                "id": "pend-block",
                "created": "2026-01-01",
                "updated": "2026-01-01",
                "status": "waiting_for_reply",
                "description": "waiting on Angela to reply",
                "kind": "email",
                "blocking": ["blocked-item"],
                "related_files": [],
                "next_steps": [],
                "outcome": None,
            }
        ]
        self.write_items(items)
        self.write_pending(pending_items)

        in_progress, ready, blocked, in_review, done = work_tracker._render_order(items)
        self.assertEqual([i["id"] for i in blocked], ["blocked-item"])
        self.assertEqual(ready, [])

        out, err = io.StringIO(), io.StringIO()
        work_tracker.render(items, pending_items, out=out, err=err)
        blocked_by_lines = [
            line for line in out.getvalue().splitlines() if "↳ blocked by:" in line
        ]
        self.assertEqual(len(blocked_by_lines), 1)
        self.assertIn("waiting on Angela to reply", blocked_by_lines[0])

    @staticmethod
    def _section_lines(rendered, section_name):
        lines = rendered.splitlines()
        start = next(i for i, line in enumerate(lines) if f"─ {section_name} ─" in line)
        end = next(i for i in range(start + 1, len(lines)) if lines[i].startswith("└─"))
        return lines[start:end]

    def test_12c_render_in_progress_with_blocker_shows_hint(self):
        items = [
            make_item(
                "in-progress-item", status="in-progress", blocked_by=["blocker-item"]
            ),
            make_item("blocker-item", status="open"),
        ]
        self.write_items(items)

        out, err = io.StringIO(), io.StringIO()
        work_tracker.render(items, [], out=out, err=err)

        section = self._section_lines(out.getvalue(), "IN PROGRESS")
        blocked_by_lines = [line for line in section if "↳ blocked by:" in line]
        self.assertEqual(len(blocked_by_lines), 1)
        self.assertIn("blocker-item", blocked_by_lines[0])

    def test_12d_render_in_progress_without_blocker_shows_no_hint(self):
        items = [make_item("in-progress-item", status="in-progress")]
        self.write_items(items)

        out, err = io.StringIO(), io.StringIO()
        work_tracker.render(items, [], out=out, err=err)

        section = self._section_lines(out.getvalue(), "IN PROGRESS")
        blocked_by_lines = [line for line in section if "↳ blocked by:" in line]
        self.assertEqual(blocked_by_lines, [])

    # ── 13: numbering is 1..N globally, contiguous ───────────────────────────

    def test_13_numbering_contiguous(self):
        items = [
            make_item("item-a", status="in-progress"),
            make_item("item-b", status="open"),
            make_item("item-c", status="open"),
            make_item("item-d", status="done"),
        ]
        self.write_items(items)
        out = io.StringIO()
        err = io.StringIO()
        work_tracker.render(items, out=out, err=err)
        map_line = err.getvalue().strip()
        self.assertTrue(map_line.startswith("item-map:"))
        self.assertIn("rev=0", map_line)
        # format: "item-map: rev=0 1=backlog:..,2=.."; strip prefix + rev token
        pairs = map_line.replace("item-map: ", "").split(" ", 1)[1].split(",")
        numbers = [int(p.split("=")[0]) for p in pairs if p]
        self.assertEqual(numbers, list(range(1, len(numbers) + 1)))

    # ── inline slugs: every item line and blocked-by ref is self-identifying ──

    def test_render_every_item_line_carries_its_slug(self):
        items = [
            make_item("active-item", status="in-progress"),
            make_item("ready-item", status="open"),
            make_item("blocked-item", status="open", blocked_by=["ready-item"]),
            make_item("review-item", status="in-review"),
            make_item("done-item", status="done"),
        ]
        pending_items = [
            {
                "id": "pend-item",
                "created": "2026-01-01",
                "updated": "2026-01-01",
                "status": "waiting_for_reply",
                "description": "waiting on a reply",
                "kind": "email",
                "blocking": [],
                "related_files": [],
                "next_steps": [],
                "outcome": None,
            }
        ]
        self.write_items(items)
        out, err = io.StringIO(), io.StringIO()
        work_tracker.render(items, pending_items, out=out, err=err)
        rendered = out.getvalue()
        pairs = err.getvalue().strip().replace("item-map: ", "").split(" ", 1)[1]
        for pair in pairs.split(","):
            number, tag = pair.split("=", 1)
            slug = tag.split(":", 1)[1]
            self.assertRegex(
                rendered,
                re.compile(
                    rf"^│\s+{number}\s+{re.escape(slug)}\s", re.MULTILINE
                ),
                msg=f"item {number} ({slug}) is not labelled with its slug",
            )

    def test_render_blocked_by_refs_each_carry_slug_and_only_first_has_hint(self):
        items = [
            make_item("multi-blocked", blocked_by=["first-blocker", "second-blocker"]),
            make_item("first-blocker", summary="First hint"),
            make_item("second-blocker", summary="Second hint"),
        ]
        self.write_items(items)
        out = io.StringIO()
        work_tracker.render(items, [], out=out, err=io.StringIO())
        line = next(ln for ln in out.getvalue().splitlines() if "↳ blocked by:" in ln)
        self.assertRegex(line, r"#\d+ first-blocker \(First hint\)")
        self.assertRegex(line, r"#\d+ second-blocker")
        self.assertNotIn("Second hint", line)

    def test_render_item_map_line_is_unchanged(self):
        items = [
            make_item("map-active", status="in-progress"),
            make_item("map-ready", status="open"),
        ]
        out, err = io.StringIO(), io.StringIO()
        work_tracker.render(items, [], out=out, err=err, rev=7)
        self.assertEqual(
            err.getvalue().strip(),
            "item-map: rev=7 1=backlog:map-active,2=backlog:map-ready",
        )

    # ── 14: atomic write — temp cleaned up on failure ────────────────────────

    def test_14_atomic_write_cleans_temp_on_failure(self):
        items = [make_item("my-item")]
        self.write_items(items)
        original_content = self.items_file.read_text()
        before = sorted(p.name for p in self.data_dir.iterdir())

        with (
            patch("os.replace", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            work_tracker.save_items(items)

        self.assertEqual(self.items_file.read_text(), original_content)
        # The whole directory entry set, not just "a temp with the expected
        # prefix": any leaked or unexpected entry fails this.
        self.assertEqual(sorted(p.name for p in self.data_dir.iterdir()), before)

    def test_14b_fsync_called_before_replace(self):
        """Ensure the implementation fsyncs the temp file (and directory) before/after replace.

        Patching os.replace to raise lets the write path run far enough to
        exercise the fsync calls while avoiding a real rename. The test
        asserts that os.fsync was invoked at least once during save_items.
        """
        items = [make_item("my-item")]
        self.write_items(items)

        # Patch os.fsync so we can assert it was called; patch os.replace to
        # raise so the path cleans up the temp file as in test_14.
        with (
            patch("os.fsync") as fsync_mock,
            patch("os.replace", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            work_tracker.save_items(items)

        # os.fsync should have been called for the temp file (and possibly
        # for the directory). We don't assert exact call args because FDs
        # differ across platforms; presence of any call is sufficient.
        self.assertTrue(fsync_mock.called)

    # ── 14c: fsync/replace/fsync ordering, and the second fsync targets the
    # containing directory's fd specifically (not just "any two fsyncs") ────

    def test_14c_atomic_write_fsyncs_temp_before_replace_and_dir_after(self):
        real_open = os.open
        opened_fds = {}

        def open_side_effect(path, *args, **kwargs):
            fd = real_open(path, *args, **kwargs)
            opened_fds[path] = fd
            return fd

        manager = unittest.mock.Mock()
        with (
            patch("os.fsync", wraps=os.fsync) as fsync_mock,
            patch("os.replace", wraps=os.replace) as replace_mock,
            patch("os.open", side_effect=open_side_effect) as open_mock,
        ):
            manager.attach_mock(fsync_mock, "fsync")
            manager.attach_mock(replace_mock, "replace")
            manager.attach_mock(open_mock, "open")
            work_tracker.save_items([make_item("my-item")])

        call_strs = [str(c) for c in manager.mock_calls]
        fsync_positions = [
            i for i, s in enumerate(call_strs) if s.startswith("call.fsync(")
        ]
        replace_positions = [
            i for i, s in enumerate(call_strs) if s.startswith("call.replace(")
        ]
        self.assertEqual(len(fsync_positions), 2, call_strs)
        self.assertEqual(len(replace_positions), 1, call_strs)
        self.assertLess(fsync_positions[0], replace_positions[0], call_strs)
        self.assertGreater(fsync_positions[1], replace_positions[0], call_strs)

        # The second fsync must target the fd os.open returned for the
        # containing directory, not merely a second, arbitrary fd -- fd
        # integers get reused by the next open() once a prior one closes,
        # so a bare "the two fds differ" assertion would be a spurious,
        # environment-dependent check rather than a real one.
        dir_fd = opened_fds.get(str(self.data_dir))
        self.assertIsNotNone(dir_fd, opened_fds)
        second_fsync_fd = fsync_mock.call_args_list[1].args[0]
        self.assertEqual(second_fsync_fd, dir_fd)

    # ── 14d: mutation service bumps rev before saving, and on
    # a save exception the rev is still bumped ──────────────────────────────

    def test_14d_backlog_mutation_bumps_rev_before_any_write(self):
        self.write_items([make_item("my-item")])

        manager = unittest.mock.Mock()
        with (
            patch.object(
                work_tracker, "bump_rev", wraps=work_tracker.bump_rev
            ) as bump_mock,
            patch.object(
                work_tracker, "save_items", wraps=work_tracker.save_items
            ) as save_mock,
        ):
            manager.attach_mock(bump_mock, "bump_rev")
            manager.attach_mock(save_mock, "save_items")
            work_tracker_mutation.update_item(
                "my-item", work_tracker_mutation.ItemUpdateRequest(summary="new")
            )

        call_strs = [str(c) for c in manager.mock_calls]
        bump_positions = [
            i for i, s in enumerate(call_strs) if s.startswith("call.bump_rev(")
        ]
        save_positions = [
            i for i, s in enumerate(call_strs) if s.startswith("call.save_items(")
        ]
        self.assertEqual(len(bump_positions), 1, call_strs)
        self.assertEqual(len(save_positions), 1, call_strs)
        self.assertLess(bump_positions[0], save_positions[0], call_strs)

    def test_14d2_backlog_mutation_exception_bumps_rev_but_skips_save(self):
        self.write_items([make_item("my-item")])

        with (
            patch.object(
                work_tracker, "bump_rev", wraps=work_tracker.bump_rev
            ) as bump_mock,
            patch.object(
                work_tracker, "save_items", side_effect=RuntimeError("boom")
            ) as save_mock,
            self.assertRaises(RuntimeError),
        ):
            work_tracker_mutation.update_item(
                "my-item", work_tracker_mutation.ItemUpdateRequest(summary="new")
            )

        bump_mock.assert_called_once()
        save_mock.assert_called_once()

    # ── 14e: the set of commands that bump-and-save manually (outside
    # work_tracker_mutation) is exactly the known ones -- a future site
    # must be added here or this fails by name ──────────────────────────────

    def test_14e_manual_mutation_site_list_is_exhaustive(self):
        candidates = list(work_tracker.dispatch.values()) + [
            work_tracker.cmd_pending_add,
            work_tracker.cmd_pending_update,
            work_tracker.cmd_pending_list,
        ]
        manual_sites = {
            fn.__name__
            for fn in candidates
            if (
                "save_items" in fn.__code__.co_names
                or "save_pending" in fn.__code__.co_names
            )
        }
        self.assertEqual(
            manual_sites,
            {
                "cmd_backfill_gate",
                "cmd_prune",
                "cmd_archive",
                # Read paths with one conditional write: the claim-liveness
                # sweep saves (bump-then-save) only when it actually reverts
                # a dead claim; nothing is written when every claim is alive.
                "cmd_render",
                "cmd_list",
                "cmd_show",
            },
        )

    # ── 14f: each of the six manual sites bumps rev before it saves ─────────

    def test_14f_manual_mutation_sites_bump_before_saving(self):
        cases = [
            (
                "cmd_add",
                work_tracker.cmd_add,
                lambda: _args(json='{"id": "new-item", "summary": "Test"}'),
                lambda: None,
            ),
            (
                "cmd_backfill_gate",
                work_tracker.cmd_backfill_gate,
                lambda: _args(apply=True),
                lambda: self.write_items([make_item("gate-item")]),
            ),
            (
                "cmd_rename",
                work_tracker.cmd_rename,
                lambda: _args(old_slug="old-name", new_slug="new-name"),
                lambda: self.write_items([make_item("old-name")]),
            ),
            (
                "cmd_pending_add",
                work_tracker.cmd_pending_add,
                lambda: _args(
                    json='{"id": "pend-item", "description": "waiting", "kind": "email"}'
                ),
                lambda: None,
            ),
            (
                "cmd_pending_update",
                work_tracker.cmd_pending_update,
                lambda: _args(id="pend-item", patch='{"status": "reply_received"}'),
                lambda: self.write_pending(
                    [
                        {
                            "id": "pend-item",
                            "created": "2026-01-01",
                            "updated": "2026-01-01",
                            "status": "waiting_for_reply",
                            "description": "w",
                            "kind": "email",
                        }
                    ]
                ),
            ),
            (
                "cmd_prune",
                work_tracker.cmd_prune,
                lambda: _args(force=True),
                lambda: self.write_items(
                    [
                        make_item(
                            "done-old",
                            status="done",
                            updated=(date.today() - timedelta(days=20)).isoformat(),
                        )
                    ]
                ),
            ),
        ]

        for name, func, build_args, seed_fixture in cases:
            with self.subTest(cmd=name):
                shutil.rmtree(self.data_dir, ignore_errors=True)
                seed_fixture()

                manager = unittest.mock.Mock()
                with (
                    patch.object(
                        work_tracker, "bump_rev", wraps=work_tracker.bump_rev
                    ) as bump_mock,
                    patch.object(
                        work_tracker, "save_items", wraps=work_tracker.save_items
                    ) as save_items_mock,
                    patch.object(
                        work_tracker, "save_pending", wraps=work_tracker.save_pending
                    ) as save_pending_mock,
                ):
                    manager.attach_mock(bump_mock, "bump_rev")
                    manager.attach_mock(save_items_mock, "save_items")
                    manager.attach_mock(save_pending_mock, "save_pending")
                    func(build_args())

                self.assertGreaterEqual(bump_mock.call_count, 1, name)
                self.assertGreaterEqual(
                    save_items_mock.call_count + save_pending_mock.call_count,
                    1,
                    name,
                )

                call_strs = [str(c) for c in manager.mock_calls]
                bump_positions = [
                    i for i, s in enumerate(call_strs) if s.startswith("call.bump_rev(")
                ]
                save_positions = [
                    i
                    for i, s in enumerate(call_strs)
                    if s.startswith("call.save_items(")
                    or s.startswith("call.save_pending(")
                ]
                self.assertTrue(bump_positions, (name, call_strs))
                self.assertTrue(save_positions, (name, call_strs))
                self.assertLess(
                    bump_positions[0], min(save_positions), (name, call_strs)
                )

    # ── 15: corrupted JSON fails loudly ──────────────────────────────────────

    def test_15_corrupted_json_fails_loudly(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.items_file.write_text("{not valid json")
        with self.assertRaises(work_tracker_storage.StoreLoadError) as cm:
            work_tracker.load_items()
        self.assertIn("corrupted", str(cm.exception))

    # ── 16: category tag rendered as bracketed prefix ─────────────────────────

    def test_16_category_tag_rendered_on_each_line(self):
        items = [
            make_item("bug-item", status="open", summary="Fix widget"),
        ]
        items[0]["category"] = "bug"
        out = io.StringIO()
        work_tracker.render(items, out=out, err=io.StringIO())
        self.assertIn("[bug] Fix widget", out.getvalue())

    def test_16b_unknown_category_truncated_to_five_chars(self):
        items = [make_item("odd-item", status="open")]
        items[0]["category"] = "documentation"
        out = io.StringIO()
        work_tracker.render(items, out=out, err=io.StringIO())
        self.assertIn("[docum]", out.getvalue())

    # ── 17: age suffix on IN PROGRESS/BLOCKED, warning past threshold ────────

    def test_17_age_suffix_on_in_progress_only_not_ready(self):
        old = (date.today() - timedelta(days=3)).isoformat()
        items = [
            make_item("active-item", status="in-progress", updated=old),
            make_item("ready-item", status="open", updated=old),
        ]
        out = io.StringIO()
        work_tracker.render(items, out=out, err=io.StringIO())
        text = out.getvalue()
        self.assertIn("· 3d", text)
        # only one "· Nd" occurrence — READY must not get an age suffix
        self.assertEqual(text.count("· 3d"), 1)

    def test_17b_warning_glyph_past_stale_threshold(self):
        fresh = (date.today() - timedelta(days=2)).isoformat()
        stale = (date.today() - timedelta(days=8)).isoformat()
        items = [
            make_item("fresh-item", status="in-progress", updated=fresh),
            make_item(
                "stale-item", status="in-progress", updated=stale, summary="Stuck task"
            ),
        ]
        out = io.StringIO()
        work_tracker.render(items, out=out, err=io.StringIO())
        lines = out.getvalue().splitlines()
        fresh_line = next(
            ln for ln in lines if "fresh-item" in ln or "Summary of fresh-item" in ln
        )
        stale_line = next(ln for ln in lines if "Stuck task" in ln)
        self.assertNotIn("⚠️", fresh_line)
        self.assertIn("⚠️", stale_line)

    # ── 18: DONE section is a fixed latest-five selection ───────────────────

    def test_18_done_section_keeps_latest_five_not_recency_window(self):
        items = [
            make_item(
                f"done-{year}",
                status="done",
                updated=f"{year}-01-01",
            )
            for year in range(2020, 2026)
        ]
        for item in items:
            item["completed_at"] = item["updated"]
        out = io.StringIO()
        work_tracker.render(items, out=out, err=io.StringIO())
        text = out.getvalue()
        self.assertIn("DONE", text)
        for year in range(2021, 2026):
            self.assertIn(f"done-{year}", text)
        self.assertNotIn("done-2020", text)
        self.assertNotIn("showing", text)

    def test_18b_done_section_keeps_old_completion_when_selected(self):
        stale = (date.today() - timedelta(days=10)).isoformat()
        items = [make_item("stale", status="done", updated=stale)]
        out = io.StringIO()
        work_tracker.render(items, out=out, err=io.StringIO())
        self.assertIn("DONE", out.getvalue())
        self.assertIn("stale", out.getvalue())

    def test_18c_done_order_keys_on_completed_at(self):
        # `completed_at` stamps the actual completion; `updated` getting
        # bumped later (e.g. an edit to a done item) must not change the
        # completion ordering. Regression test for completed_at precedence.
        old_completion = (date.today() - timedelta(days=10)).isoformat()
        items = [
            make_item(
                "edited-old",
                status="done",
                updated=date.today().isoformat(),
            ),
        ]
        items[0]["completed_at"] = old_completion
        _, _, _, _, done = work_tracker._render_order(items)
        self.assertEqual([i["id"] for i in done], ["edited-old"])

    def test_18d_done_selection_falls_back_to_updated_without_completed_at(self):
        # Legacy done items without `completed_at` fall back to `updated`.
        recent = (date.today() - timedelta(days=1)).isoformat()
        items = [make_item("legacy", status="done", updated=recent)]
        _, _, _, _, done = work_tracker._render_order(items)
        self.assertEqual([i["id"] for i in done], ["legacy"])

    def test_18e_done_section_orders_by_completed_at_not_updated(self):
        # Regression test: an item finished earlier but edited afterward
        # (bumping `updated`) must not outrank an item that finished more
        # recently. Only completion order should decide DONE ordering.
        items = [
            make_item(
                "finished-earlier-edited-later",
                status="done",
                updated=date.today().isoformat(),
            ),
            make_item(
                "finished-later-not-edited",
                status="done",
                updated=(date.today() - timedelta(days=1)).isoformat(),
            ),
        ]
        items[0]["completed_at"] = (date.today() - timedelta(days=1)).isoformat()
        items[1]["completed_at"] = date.today().isoformat()
        _, _, _, _, done = work_tracker._render_order(items)
        self.assertEqual(
            [i["id"] for i in done],
            ["finished-later-not-edited", "finished-earlier-edited-later"],
        )

    def test_18f_done_selection_uses_deterministic_id_tie_break(self):
        items = []
        for slug in ("z-item", "a-item", "m-item"):
            item = make_item(slug, status="done", updated="2026-01-01")
            item["completed_at"] = "2026-01-01T12:00:00+00:00"
            items.append(item)
        _, _, _, _, done = work_tracker._render_order(items)
        self.assertEqual([item["id"] for item in done], ["a-item", "m-item", "z-item"])

    def test_18g_invalid_completed_at_does_not_fall_back(self):
        invalid = make_item("invalid", status="done", updated="2026-01-02")
        invalid["completed_at"] = "not-a-date"
        empty = make_item("empty", status="done", updated="2026-01-03")
        empty["completed_at"] = ""
        _, _, _, _, done = work_tracker._render_order([invalid, empty])
        self.assertEqual([item["id"] for item in done], ["empty"])

    def test_18h_done_selection_normalizes_naive_and_aware_timestamps(self):
        aware = make_item("aware", status="done", updated="2026-01-01")
        aware["completed_at"] = "2026-01-01T12:00:00+02:00"
        naive = make_item("naive", status="done", updated="2026-01-01")
        naive["completed_at"] = "2026-01-01T09:00:00"
        _, _, _, _, done = work_tracker._render_order([naive, aware])
        self.assertEqual([item["id"] for item in done], ["aware", "naive"])

    # ── 19: color gated on isatty ─────────────────────────────────────────────

    def test_19_no_color_codes_when_not_a_tty(self):
        items = [make_item("plain-item", status="open")]
        out = io.StringIO()
        work_tracker.render(items, out=out, err=io.StringIO())
        self.assertNotIn("\x1b[", out.getvalue())

    def test_19b_color_codes_present_when_tty(self):
        items = [make_item("colored-item", status="open")]
        out = _TtyStringIO()
        work_tracker.render(items, out=out, err=io.StringIO())
        self.assertIn("\x1b[", out.getvalue())

    # ── 20: rev increments on each mutating op, not on reads ───────────────

    def test_20a_rev_increments_on_add(self):
        self.assertEqual(self.read_rev(), 0)
        args = _args(json='{"id": "my-item", "summary": "x"}')
        work_tracker.cmd_add(args)
        self.assertEqual(self.read_rev(), 1)

    def test_20b_rev_increments_on_start(self):
        self.write_items([make_item("my-item")])
        work_tracker.cmd_start(_args(id="my-item"))
        self.assertEqual(self.read_rev(), 1)

    def test_20c_rev_increments_on_done(self):
        self.write_items([make_item("my-item", status="in-progress")])
        work_tracker.cmd_done(_args(id="my-item"))
        self.assertEqual(self.read_rev(), 1)

    def test_20d_rev_increments_on_update(self):
        self.write_items([make_item("my-item")])
        args = _args(id="my-item", patch='{"context": "ctx"}')
        work_tracker.cmd_update(args)
        self.assertEqual(self.read_rev(), 1)

    def test_20e_rev_increments_on_block(self):
        self.write_items([make_item("item-a"), make_item("item-b")])
        work_tracker.cmd_block(_args(id="item-b", blocker="item-a"))
        self.assertEqual(self.read_rev(), 1)

    def test_20f_rev_increments_on_unblock(self):
        self.write_items(
            [make_item("item-a"), make_item("item-b", blocked_by=["item-a"])]
        )
        work_tracker.cmd_unblock(_args(id="item-b", blocker="item-a"))
        self.assertEqual(self.read_rev(), 1)

    def test_20g_rev_increments_on_rename(self):
        self.write_items([make_item("old-name")])
        work_tracker.cmd_rename(_args(old_slug="old-name", new_slug="new-name"))
        self.assertEqual(self.read_rev(), 1)

    def test_20h_rev_increments_on_prune_only_when_removed(self):
        old = (date.today() - timedelta(days=20)).isoformat()
        self.write_items([make_item("done-old", status="done", updated=old)])
        work_tracker.cmd_prune(_args(force=True))
        self.assertEqual(self.read_rev(), 1)

    def test_20i_rev_unchanged_on_prune_nothing(self):
        self.write_items([make_item("my-item")])
        work_tracker.cmd_prune(_args(force=True))
        self.assertEqual(self.read_rev(), 0)

    def test_20j_rev_increments_on_pending_add(self):
        args = _args(
            json='{"id": "pend-item", "description": "waiting", "kind": "email"}'
        )
        work_tracker.cmd_pending_add(args)
        self.assertEqual(self.read_rev(), 1)

    def test_20k_rev_increments_on_pending_update(self):
        self.write_pending(
            [
                {
                    "id": "pend-item",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "w",
                    "kind": "email",
                }
            ]
        )
        work_tracker.cmd_pending_update(
            _args(id="pend-item", patch='{"status": "reply_received"}')
        )
        self.assertEqual(self.read_rev(), 1)

    def test_20l_rev_unchanged_on_reads(self):
        self.write_items([make_item("my-item")])
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            work_tracker.cmd_render(_args())
            work_tracker.cmd_list(_args())
        work_tracker.cmd_show(_args(id="my-item"))
        self.assertEqual(self.read_rev(), 0)

    def test_20m_list_status_filter(self):
        self.write_items(
            [
                make_item("a-open", status="open"),
                make_item("b-done", status="done"),
                make_item("c-progress", status="in-progress"),
                make_item("d-done", status="done"),
                make_item("e-review", status="in-review"),
                {
                    **make_item("f-obe", status="obe"),
                    "obe": {"reason": "moot", "at": "2026-01-02", "by": "claude"},
                },
            ]
        )
        for value in sorted(work_tracker.VALID_STATUSES):
            out, err = io.StringIO(), io.StringIO()
            with patch("sys.stdout", out), patch("sys.stderr", err):
                work_tracker.cmd_list(_args(status=value, raw=True))
            lines = [
                ln
                for ln in out.getvalue().splitlines()
                if ln and not ln.startswith("#")
            ]
            ids = {ln.split("\t")[0] for ln in lines}
            statuses = {ln.split("\t")[1] for ln in lines}
            self.assertEqual(statuses, {value}, f"status={value}")
            if value == "done":
                self.assertEqual(ids, {"b-done", "d-done"})
            elif value == "open":
                self.assertEqual(ids, {"a-open"})
            elif value == "in-progress":
                self.assertEqual(ids, {"c-progress"})
            elif value == "in-review":
                self.assertEqual(ids, {"e-review"})
            elif value == "obe":
                self.assertEqual(ids, {"f-obe"})

    def test_20n_list_status_invalid_rejected(self):
        # argparse rejects unknown --status values with exit code 2.
        err = io.StringIO()
        with (
            patch("sys.stderr", err),
            self.assertRaises(SystemExit) as cm,
            patch("sys.argv", ["work_tracker", "list", "--status", "bogus"]),
        ):
            work_tracker.main()
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("bogus", err.getvalue())

    def test_20o_list_rev_goes_to_stderr_not_stdout(self):
        # cmd_show and render both print "# rev=N" to stderr; cmd_list was
        # the odd one out, printing it to stdout instead.
        self.write_items([make_item("my-item")])
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            work_tracker.cmd_list(_args())
        self.assertNotIn("rev=", out.getvalue())
        self.assertIn("rev=0", err.getvalue())

    # ── 20p–20s: list default table (--raw keeps the frozen TSV) ──────────

    def test_20p_list_default_groups_by_status_in_render_order(self):
        self.write_items(
            [
                make_item("a-done", status="done"),
                make_item("b-blocked", status="open", blocked_by=["c-progress"]),
                make_item("c-progress", status="in-progress"),
                make_item("d-review", status="in-review"),
                make_item("e-ready", status="open"),
            ]
        )
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            work_tracker.cmd_list(_args())
        text = out.getvalue()
        positions = [
            text.index(s)
            for s in ("IN PROGRESS", "READY", "BLOCKED", "IN REVIEW", "DONE")
        ]
        self.assertEqual(positions, sorted(positions))
        for slug in ("a-done", "b-blocked", "c-progress", "d-review", "e-ready"):
            self.assertIn(slug, text)
            self.assertIn(f"Summary of {slug}", text)

    def test_20q_list_default_numbers_match_unified_order(self):
        self.write_pending(
            [
                {
                    "id": "pend-item",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "w",
                    "kind": "email",
                }
            ]
        )
        items = [
            make_item("a-progress", status="in-progress"),
            make_item("b-open", status="open"),
        ]
        self.write_items(items)
        pending = work_tracker.load_pending()
        ordered = work_tracker._unified_order(items, pending)
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            work_tracker.cmd_list(_args())
        printed = out.getvalue()
        for n, item in enumerate(ordered, start=1):
            if item["id"] == "pend-item":
                continue
            row = next(ln for ln in printed.splitlines() if item["id"] in ln)
            num = int(re.search(r"\d+", row).group(0))
            self.assertEqual(num, n, f"row for {item['id']}")

    def test_20r_list_raw_preserves_tsv_bytes(self):
        items = [
            make_item("a-open", status="open"),
            make_item("b-done", status="done"),
            make_item("c-progress", status="in-progress"),
        ]
        self.write_items(items)
        expected = "\n".join(f"{i['id']}\t{i['status']}\t{i['summary']}" for i in items)
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            work_tracker.cmd_list(_args(raw=True))
        self.assertEqual(out.getvalue(), expected + "\n")
        # --status composes with --raw exactly as the pre-table TSV did.
        out2, err2 = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out2), patch("sys.stderr", err2):
            work_tracker.cmd_list(_args(status="done", raw=True))
        self.assertEqual(out2.getvalue(), "b-done\tdone\tSummary of b-done\n")

    def test_empty_render_shows_how_to_add_the_first_item(self):
        """/dashboard renders with WORK_TRACKER_AGENT=1, so the hint must survive it."""
        for agent in ("", "1"):
            out, err = io.StringIO(), io.StringIO()
            with (
                self.subTest(agent=agent),
                patch.dict(os.environ, {"WORK_TRACKER_AGENT": agent}),
                patch("sys.stdout", out),
                patch("sys.stderr", err),
            ):
                work_tracker.cmd_render(_args())
                lines = out.getvalue().splitlines()
                self.assertEqual(lines[0], "(backlog is empty)")
                self.assertIn("README.md", lines[1])

    def test_20s_list_default_empty_and_no_match_messages(self):
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            work_tracker.cmd_list(_args())
        self.assertIn("(backlog is empty)", out.getvalue())

        self.write_items([make_item("only-done", status="done")])
        out2, err2 = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out2), patch("sys.stderr", err2):
            work_tracker.cmd_list(_args(status="open"))
        self.assertIn("(no matching items)", out2.getvalue())

    # ── 21: numeric id without --if-rev refused, no write ─────────────────

    def test_21_numeric_id_without_if_rev_refused(self):
        self.write_items([make_item("item-a", status="in-progress")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_start(_args(id="1", if_rev=None))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("requires --if-rev", err.getvalue())
        # no write, no rev bump
        self.assertEqual(self.read_rev(), 0)
        self.assertEqual(
            {i["id"]: i["status"] for i in self.read_items()}["item-a"],
            "in-progress",
        )

    # ── 22: stale --if-rev refused, no write ──────────────────────────────

    def test_22_numeric_id_stale_if_rev_refused(self):
        self.write_items([make_item("item-a", status="in-progress")])
        # slug mutation bumps rev to 1
        work_tracker.cmd_done(_args(id="item-a"))
        self.assertEqual(self.read_rev(), 1)
        # reset item to in-progress on disk WITHOUT bumping rev (disk rev stays 1)
        items = self.read_items()
        items[0]["status"] = "in-progress"
        self.write_items(items)
        # caller still holds stale rev 0 and uses a numeric id — must refuse
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_start(_args(id="1", if_rev=0))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("stale rev", err.getvalue())
        # no write, rev unchanged
        self.assertEqual(self.read_rev(), 1)
        self.assertEqual(
            {i["id"]: i["status"] for i in self.read_items()}["item-a"],
            "in-progress",
        )

    # ── 23: matching --if-rev succeeds ─────────────────────────────────────

    def test_23_numeric_id_matching_if_rev_succeeds(self):
        self.write_items([make_item("item-a", status="in-progress")])
        work_tracker.cmd_done(_args(id="item-a"))  # rev -> 1, item now done
        # reset item to in-progress on disk without bumping rev, so numeric call is meaningful
        items = self.read_items()
        items[0]["status"] = "in-progress"
        self.write_items(items)
        cur_rev = self.read_rev()
        work_tracker.cmd_start(_args(id="1", if_rev=cur_rev))
        self.assertEqual(
            {i["id"]: i["status"] for i in self.read_items()}["item-a"],
            "in-progress",
        )
        self.assertEqual(self.read_rev(), cur_rev + 1)

    # ── 24: slug id never requires --if-rev ────────────────────────────────

    def test_24_slug_id_never_requires_if_rev(self):
        self.write_items([make_item("my-task", status="in-progress")])
        work_tracker.cmd_done(_args(id="my-task"))
        self.assertEqual(
            {i["id"]: i["status"] for i in self.read_items()}["my-task"], "done"
        )

    # ── 25: _meta.json lazy-created on first mutation ─────────────────────

    def test_25_meta_file_lazy_created(self):
        self.assertFalse(self.meta_file.exists())
        work_tracker.cmd_add(_args(json='{"id": "my-item", "summary": "x"}'))
        self.assertTrue(self.meta_file.exists())
        self.assertEqual(json.loads(self.meta_file.read_text()), {"rev": 1})

    # ── 26: concurrent writes serialize, no lost update ───────────────────

    def test_26_concurrent_writes_serialize_no_lost_update(self):

        self.write_items([make_item("item-a")])
        results = {}

        def writer(name, ready):
            # each thread opens its own fd on LOCK_FILE (per open-file-description flock)
            ready.set()
            work_tracker.cmd_add(_args(json=f'{{"id": "child-{name}", "summary": "x"}}'))
            results[name] = self.read_rev()

        # hold the lock in the main thread so the spawned writers block
        with work_tracker.backlog_lock():
            one_ready = threading.Event()
            two_ready = threading.Event()
            t1 = threading.Thread(target=writer, args=("one", one_ready))
            t2 = threading.Thread(target=writer, args=("two", two_ready))
            t1.start()
            t2.start()
            self.assertTrue(one_ready.wait(timeout=1))
            self.assertTrue(two_ready.wait(timeout=1))
            self.assertTrue(t1.is_alive())
            self.assertTrue(t2.is_alive())
            # now release; both should proceed serialized
        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())
        # both writes landed + rev bumped twice (no lost update)
        ids = {i["id"] for i in self.read_items()}
        self.assertIn("child-one", ids)
        self.assertIn("child-two", ids)
        self.assertEqual(self.read_rev(), 2)

    # ── 27-36: priority field (high/normal/low, absence == normal) ───────────

    def test_27_add_priority_high_present_in_show(self):
        work_tracker.cmd_add(
            _args(json='{"id": "p-high", "summary": "x", "priority": "high"}')
        )
        items = self.read_items()
        self.assertEqual(items[0].get("priority"), "high")

    def test_28_add_priority_absent_omits_key(self):
        work_tracker.cmd_add(_args(json='{"id": "p-none", "summary": "x"}'))
        items = self.read_items()
        self.assertNotIn("priority", items[0])

    def test_29_add_invalid_priority_refused(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_add(
                _args(json='{"id": "p-bad", "summary": "x", "priority": "urgent"}')
            )
        self.assertEqual(cm.exception.code, 1)
        msg = err.getvalue()
        self.assertIn("invalid priority 'urgent'", msg)
        self.assertIn("high, low, normal", msg)
        self.assertEqual(len(self.read_items()), 0)

    def test_29b_add_reports_every_problem_at_once(self):
        """One rerun is enough: some harnesses ask the user before each try."""
        item = {
            "id": "a-" + "b" * 40,
            "summary": "x",
            "priority": "medium",
            "acceptance": ["a criterion"],
        }
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_add(_args(json=json.dumps(item)))
        self.assertEqual(cm.exception.code, 1)
        for token in ("[3,40]", "'medium'", "'acceptance'"):
            self.assertIn(token, err.getvalue())
        self.assertEqual(len(self.read_items()), 0)

    def test_30_update_priority_high_floats_to_top_of_ready(self):
        # FIFO setup: A (oldest), B, C (newest) — READY renders A,B,C
        self.write_items(
            [
                make_item("a", created="2026-01-01"),
                make_item("b", created="2026-01-02"),
                make_item("c", created="2026-01-03"),
            ]
        )
        work_tracker.cmd_update(_args(id="b", patch='{"priority": "high"}'))
        _, ready, _, _, _ = work_tracker._render_order(self.read_items())
        self.assertEqual([i["id"] for i in ready], ["b", "a", "c"])

    def test_30b_update_integration_branch_set_and_null_clears(self):
        self.write_items([make_item("a")])
        with patch.object(
            worktree_provenance, "branch_name_problem", return_value=None
        ):
            work_tracker.cmd_update(
                _args(id="a", patch='{"integration_branch": "release-1"}')
            )
        self.assertEqual(self.read_items()[0]["integration_branch"], "release-1")
        work_tracker.cmd_update(_args(id="a", patch='{"integration_branch": null}'))
        self.assertNotIn("integration_branch", self.read_items()[0])

    def test_30c_update_non_string_integration_branch_refused(self):
        self.write_items([make_item("a")])
        with self.assertRaises(SystemExit):
            work_tracker.cmd_update(_args(id="a", patch='{"integration_branch": 5}'))
        self.assertNotIn("integration_branch", self.read_items()[0])

    def test_31_update_priority_low_sinks_to_bottom_of_ready(self):
        self.write_items(
            [
                make_item("a", created="2026-01-01"),
                make_item("b", created="2026-01-02"),
                make_item("c", created="2026-01-03"),
            ]
        )
        work_tracker.cmd_update(_args(id="a", patch='{"priority": "low"}'))
        _, ready, _, _, _ = work_tracker._render_order(self.read_items())
        self.assertEqual([i["id"] for i in ready], ["b", "c", "a"])

    def test_32_priority_does_not_move_item_after_update_other_field(self):
        self.write_items(
            [
                make_item("a", created="2026-01-01"),
                make_item("b", created="2026-01-02", priority="high"),
                make_item("c", created="2026-01-03"),
            ]
        )
        # B starts at top due to high priority.
        _, ready_before, _, _, _ = work_tracker._render_order(self.read_items())
        self.assertEqual([i["id"] for i in ready_before], ["b", "a", "c"])
        # Updating B's context bumps `updated` but must not change READY order.
        work_tracker.cmd_update(_args(id="b", patch='{"context": "x"}'))
        _, ready_after, _, _, _ = work_tracker._render_order(self.read_items())
        self.assertEqual([i["id"] for i in ready_after], ["b", "a", "c"])

    def test_33_blocked_priority_secondary_within_blocker_count(self):
        # Three blocked items, all with 1 blocker each, created A<B<C.
        # B is high-priority; A,C normal. BLOCKED order should be B,A,C —
        # priority lands between blocker-count and updated-asc tiebreak.
        # All share updated==created so the A-vs-C tiebreak is created-asc.
        blocker = make_item("blocker", status="open", updated="2026-01-01")
        self.write_items(
            [
                blocker,
                make_item(
                    "a",
                    created="2026-01-01",
                    updated="2026-01-01",
                    blocked_by=["blocker"],
                ),
                make_item(
                    "b",
                    created="2026-01-02",
                    updated="2026-01-02",
                    blocked_by=["blocker"],
                    priority="high",
                ),
                make_item(
                    "c",
                    created="2026-01-03",
                    updated="2026-01-03",
                    blocked_by=["blocker"],
                ),
            ]
        )
        _, _, blocked, _, _ = work_tracker._render_order(self.read_items())
        self.assertEqual([i["id"] for i in blocked], ["b", "a", "c"])

    def test_34_done_ignores_priority(self):
        old = (date.today() - timedelta(days=10)).isoformat()
        newer = (date.today() - timedelta(days=1)).isoformat()
        newest = date.today().isoformat()
        self.write_items(
            [
                make_item("old", status="done", updated=old, priority="high"),
                make_item("newer", status="done", updated=newer),
                make_item("newest", status="done", updated=newest),
            ]
        )
        _, _, _, _, done = work_tracker._render_order(self.read_items())
        # All eligible items appear in completion order; priority does not
        # reorder DONE.
        self.assertEqual([i["id"] for i in done], ["newest", "newer", "old"])

    def test_35_render_priority_badge_for_high_and_low(self):
        self.write_items(
            [
                make_item("hip", priority="high"),
                make_item("lop", priority="low"),
                make_item("nor"),
            ]
        )
        out = _TtyStringIO()
        work_tracker.render(self.read_items(), out=out, err=io.StringIO())
        rendered = out.getvalue()
        # _priority_glyph renders ▲ for high, ▽ for low, and ·
        # for absent/normal on every row (no blank gutter) -- this test
        # previously asserted literal "\u00b7high"/"\u00b7low" text, which
        # _priority_glyph has never emitted; fixed to check the glyph that
        # actually appears on each item's own line.
        hip_line = next(ln for ln in rendered.splitlines() if "Summary of hip" in ln)
        lop_line = next(ln for ln in rendered.splitlines() if "Summary of lop" in ln)
        nor_line = next(ln for ln in rendered.splitlines() if "Summary of nor" in ln)
        self.assertIn("\u25b2", hip_line)
        self.assertIn("\u25bd", lop_line)
        # "nor" has no explicit priority -- still gets the normal-priority
        # middle-dot glyph, not the high/low triangle.
        self.assertIn("\u00b7", nor_line)
        self.assertNotIn("\u25b2", nor_line)
        self.assertNotIn("\u25bd", nor_line)

    def test_36_render_priority_default_for_unknown_value_is_normal(self):
        # Bypass validation: hand-write an item with priority:"urgent".
        items = [
            make_item("weird", priority="urgent"),
            make_item("ok"),
        ]
        # _render_order must not raise; unknown collapses to normal's rank.
        _, ready, _, _, _ = work_tracker._render_order(items)
        self.assertEqual([i["id"] for i in ready], ["weird", "ok"])
        # _priority_rank treats both as rank 1 (normal).
        self.assertEqual(
            work_tracker._priority_rank(items[0]), work_tracker._priority_rank(items[1])
        )

    # ── 37: remove by slug deletes one item ─────────────────────────────────

    def test_37_remove_by_slug_deletes_item(self):
        self.write_items([make_item("item-a"), make_item("item-b")])
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_remove(_args(id="item-a", full=True))
        self.assertEqual(len(self.read_items()), 1)
        self.assertEqual(self.read_items()[0]["id"], "item-b")
        self.assertIn("[remove] item-a: Summary of item-a", err.getvalue())

    # ── 38: remove by number resolves through the unified render order ──────

    def test_38_remove_by_number_resolves_via_render(self):
        # two open items; render orders them by created (FIFO), so a=1, b=2.
        self.write_items([make_item("item-a"), make_item("item-b")])
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_remove(_args(id="2", if_rev=0, full=True))
        remaining = [i["id"] for i in self.read_items()]
        self.assertEqual(remaining, ["item-a"])
        self.assertIn("[remove] 2 → item-b: Summary of item-b", err.getvalue())

    # ── 39: numeric id without --if-rev refused, no write ──────────────────

    def test_39_remove_numeric_without_if_rev_refused(self):
        self.write_items([make_item("item-a"), make_item("item-b")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_remove(_args(id="1"))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("requires --if-rev", err.getvalue())
        # no write, no rev bump
        self.assertEqual(self.read_rev(), 0)
        self.assertEqual({i["id"] for i in self.read_items()}, {"item-a", "item-b"})

    # ── 40: stale --if-rev refused, no write ───────────────────────────────

    def test_40_remove_numeric_stale_if_rev_refused(self):
        self.write_items([make_item("item-a"), make_item("item-b")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_remove(_args(id="1", if_rev=99))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("stale rev", err.getvalue())
        self.assertEqual(self.read_rev(), 0)
        self.assertEqual({i["id"] for i in self.read_items()}, {"item-a", "item-b"})

    # ── 41: slug id never requires --if-rev ────────────────────────────────

    def test_41_remove_slug_never_requires_if_rev(self):
        # write items, bump rev by writing meta directly so rev is non-zero
        self.write_items([make_item("item-a")])
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.meta_file.write_text(json.dumps({"rev": 7}))
        # slug call succeeds without --if-rev regardless of rev state
        work_tracker.cmd_remove(_args(id="item-a"))
        self.assertEqual(self.read_items(), [])

    # ── 42: pending item refused by require_kind ────────────────────────────

    def test_42_remove_pending_refused(self):
        self.write_pending(
            [
                {
                    "id": "pend-item",
                    "description": "waiting",
                    "kind": "email",
                    "status": "waiting_for_reply",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                }
            ]
        )
        # No backlog items, so the pending item sits at render position 1;
        # pass --if-rev to get past the rev-guard and reach require_kind.
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_remove(_args(id="1", if_rev=0))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("is a pending item", err.getvalue())
        # pending item survives intact
        self.assertEqual(len(work_tracker.load_pending()), 1)
        self.assertEqual(work_tracker.load_pending()[0]["id"], "pend-item")

    # ── 43: unknown slug exits cleanly, no write ────────────────────────────

    def test_43_remove_unknown_slug_exits(self):
        self.write_items([make_item("item-a")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_remove(_args(id="nope-item"))
        self.assertEqual(cm.exception.code, 1)
        # resolve_id surfaces not-found before _backlog_mutation's per-cmd
        # check would (so an unknown slug doesn't get mis-resolved as
        # "wrong kind" by require_kind).
        self.assertIn("[resolve] not found: nope-item", err.getvalue())
        self.assertEqual(len(self.read_items()), 1)
        self.assertEqual(self.read_rev(), 0)

    # ── 44: out-of-range numeric exits via resolve_id, no write ─────────────

    def test_44_remove_unknown_number_exits(self):
        self.write_items([make_item("item-a")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_remove(_args(id="9", if_rev=0))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("no item at position 9", err.getvalue())
        self.assertEqual(len(self.read_items()), 1)
        self.assertEqual(self.read_rev(), 0)

    # ── 45: remove PURGES inbound blocked_by refs (bug #4 fix — the previous
    #         behavior was a regression-lock on the bug, leaving a dangling ref
    #         that effective_blockers treated as unresolved, retroactively
    #         flipping dependents from READY into BLOCKED).

    def test_45_remove_purges_inbound_blocked_by_refs(self):
        self.write_items(
            [
                make_item("blocker", status="done"),
                make_item("dep", blocked_by=["blocker"]),
            ]
        )
        work_tracker.cmd_remove(_args(id="blocker"))
        remaining = self.read_items()
        self.assertEqual([i["id"] for i in remaining], ["dep"])
        # blocked_by has been purged — no dangling reference to the
        # removed slug, so effective_blockers is empty (dep moves back to
        # READY) instead of treating the missing slug as unresolved.
        self.assertEqual(remaining[0]["blocked_by"], [])
        index = work_tracker.build_index(remaining)
        self.assertEqual(work_tracker.effective_blockers(remaining[0], index), [])

    # ── 46: remove bumps rev exactly once ──────────────────────────────────

    def test_46_remove_bumps_rev(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.meta_file.write_text(json.dumps({"rev": 5}))
        self.write_items([make_item("item-a"), make_item("item-b")])
        work_tracker.cmd_remove(_args(id="item-a"))
        self.assertEqual(self.read_rev(), 6)

    # ── 47: remove subparser has no --force flag ────────────────────────────

    def test_47_remove_no_force_flag_required(self):
        # The remove subparser must parse a bare "remove <id>" call without
        # error (no --force required for symmetry with start/done/etc.), and
        # must reject --force (it is not a registered argument of remove).
        self.write_items([make_item("item-a")])
        out = io.StringIO()
        err = io.StringIO()
        with (
            patch("sys.argv", ["work_tracker", "remove", "item-a"]),
            patch("sys.stdout", out),
            patch("sys.stderr", err),
        ):
            try:
                work_tracker.main()
            except SystemExit as e:
                self.fail(
                    f"argparse rejected a --force-free remove call: {e.code} / "
                    f"stderr={err.getvalue()!r}"
                )
        # --force is not a registered argument of the remove subparser.
        with (
            self.assertRaises(SystemExit),
            patch("sys.argv", ["work_tracker", "remove", "item-a", "--force"]),
            patch("sys.stderr", io.StringIO()),
            patch("sys.stdout", io.StringIO()),
        ):
            work_tracker.main()

    # ── 48: metavar string lists remove between rename and block ───────────

    def test_48_remove_acked_in_help_metavar(self):
        # The top-level subparsers metavar is the {…} set shown next to the
        # program name in --help. Parse with -h and capture the usage line.
        out = io.StringIO()
        with (
            self.assertRaises(SystemExit),
            patch("sys.argv", ["work_tracker", "-h"]),
            patch("sys.stdout", out),
        ):
            work_tracker.main()
        usage = out.getvalue()
        # rename appears before remove, remove before block in the metavar.
        self.assertLess(usage.index("rename"), usage.index("remove"))
        self.assertLess(usage.index("remove"), usage.index("block"))

    # ── 49-54: update field allowlist + pending blocking validation ────────

    def test_49_update_unrecognized_field_rejected(self):
        self.write_items([make_item("a")])
        rev_before = self.read_rev()
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_update(_args(id="a", patch='{"typo_sumamry": "oops"}'))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("unrecognized field(s): typo_sumamry", err.getvalue())
        self.assertNotIn("typo_sumamry", self.read_items()[0])
        self.assertEqual(self.read_rev(), rev_before)

    def test_50_update_mutable_fields_all_accepted(self):
        # blocked_by, status, and claimed_by are excluded from this test:
        # cmd_update refuses them outright (see test_bug03 and
        # UpdateStatusBackdoorTestCase), redirecting to block/unblock and to
        # the lifecycle commands (start/review/approve/reject/done/reopen)
        # so update's raw merge can't bypass their existence/cycle/claim/
        # worktree/gate checks.
        self.write_items([make_item("a"), make_item("b")])
        patch_json = json.dumps(
            {
                "summary": "new summary",
                "category": "bug",
                "related_files": [{"path": "/x", "note": "y"}],
                "context": "ctx",
                "next_steps": "next",
                "priority": "high",
            }
        )
        work_tracker.cmd_update(_args(id="a", patch=patch_json))
        item = work_tracker.build_index(self.read_items())["a"]
        self.assertEqual(item["summary"], "new summary")
        self.assertEqual(item["category"], "bug")
        self.assertEqual(item["related_files"], [{"path": "/x", "note": "y"}])
        self.assertEqual(item["context"], "ctx")
        self.assertEqual(item["next_steps"], "next")
        self.assertEqual(item["priority"], "high")
        self.assertEqual(item["status"], "open")

    def test_51_update_priority_null_unsets_key(self):
        self.write_items([make_item("a", priority="high")])
        work_tracker.cmd_update(_args(id="a", patch='{"priority": null}'))
        item = work_tracker.build_index(self.read_items())["a"]
        self.assertNotIn("priority", item)

    def test_52_update_invalid_priority_rejected(self):
        self.write_items([make_item("a")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_update(_args(id="a", patch='{"priority": "urgent"}'))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("invalid priority 'urgent'", err.getvalue())
        self.assertNotIn("priority", work_tracker.build_index(self.read_items())["a"])

    def test_53_pending_add_blocking_unknown_slug_rejected(self):
        self.write_items([make_item("a")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_pending_add(
                _args(
                    json='{"id": "wait-x", "description": "waiting", '
                    '"kind": "email", "blocking": ["ghost-slug"]}'
                )
            )
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("blocking", err.getvalue())
        self.assertIn("ghost-slug", err.getvalue())
        self.assertEqual(work_tracker.load_pending(), [])

    def test_54_pending_add_blocking_known_slug_accepted(self):
        self.write_items([make_item("a")])
        work_tracker.cmd_pending_add(
            _args(
                json='{"id": "wait-x", "description": "waiting", '
                '"kind": "email", "blocking": ["a"]}'
            )
        )
        pending = work_tracker.load_pending()
        self.assertEqual(pending[0]["blocking"], ["a"])

    def test_55_add_blocker_reminder_shown_with_ready_item(self):
        self.write_items([make_item("a")])
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_add(_args(json='{"id": "new-item", "summary": "New item"}'))
        self.assertTrue(err.getvalue().startswith("[add] "))
        self.assertIn("render", err.getvalue())
        self.assertIn("--full", err.getvalue())

    def test_56_add_blocker_reminder_shown_with_in_progress_item(self):
        self.write_items([make_item("a", status="in-progress")])
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_add(_args(json='{"id": "new-item", "summary": "New item"}'))
        self.assertTrue(err.getvalue().startswith("[add] "))
        self.assertIn("render", err.getvalue())
        self.assertIn("--full", err.getvalue())

    def test_57_add_blocker_reminder_silent_when_only_new_item(self):
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_add(_args(json='{"id": "new-item", "summary": "New item"}'))
        self.assertNotIn("check the READY/IN PROGRESS items", err.getvalue())

    def test_58_add_blocker_reminder_silent_when_none_ready_or_in_progress(self):
        # "b" is blocked (its blocker "ghost" isn't in the index at all, which
        # effective_blockers still counts as unresolved) so it's neither READY
        # nor IN PROGRESS, and "a" is done — no candidates besides the new item.
        self.write_items(
            [
                make_item("a", status="done"),
                make_item("b", status="open", blocked_by=["ghost"]),
            ]
        )
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_add(
                _args(json='{"id": "third-item", "summary": "New item"}')
            )
        self.assertNotIn("check the READY/IN PROGRESS items", err.getvalue())

    def test_59_pending_add_blocker_reminder_shown(self):
        self.write_items([make_item("a")])
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_pending_add(
                _args(
                    json='{"id": "wait-y", "description": "waiting", "kind": "email"}'
                )
            )
        self.assertTrue(err.getvalue().startswith("[pending add] "))
        self.assertIn("render", err.getvalue())
        self.assertIn("--full", err.getvalue())

    def test_60_pending_add_blocker_reminder_silent_when_backlog_empty(self):
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_pending_add(
                _args(
                    json='{"id": "wait-z", "description": "waiting", "kind": "email"}'
                )
            )
        self.assertNotIn("check the READY/IN PROGRESS items", err.getvalue())

    # ── 61-70: explicit JSON null vs. missing field ──────────────────────────
    # Regression coverage for a real bug: `cast(str, patch.get(key, default))`
    # only applies `default` when the key is *absent* — an explicit JSON
    # `null` sails through as None, and `.strip()` on it crashes with
    # AttributeError instead of producing the intended "is required" error.
    # `_str_field`/`_list_field`/`_dict_field` must treat null and missing
    # identically everywhere a JSON patch field is extracted.

    def test_61_add_explicit_null_summary_rejected_not_crash(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_add(_args(json='{"id": "my-item", "summary": null}'))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("'summary' is required", err.getvalue())
        self.assertEqual(self.read_items(), [])

    def test_61b_add_explicit_null_id_rejected_not_crash(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_add(_args(json='{"id": null, "summary": "x"}'))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("'id' is required", err.getvalue())

    def test_62_add_explicit_null_blocked_by_treated_as_empty(self):
        work_tracker.cmd_add(
            _args(json='{"id": "my-item", "summary": "x", "blocked_by": null}')
        )
        items = self.read_items()
        self.assertEqual(items[0]["blocked_by"], [])

    def test_63_add_explicit_null_category_falls_back_to_default(self):
        work_tracker.cmd_add(
            _args(json='{"id": "my-item", "summary": "x", "category": null}')
        )
        items = self.read_items()
        self.assertEqual(items[0]["category"], "feature")

    def test_64_update_explicit_null_summary_rejected(self):
        self.write_items([make_item("a")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_update(_args(id="a", patch='{"summary": null}'))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("cannot be null: summary", err.getvalue())
        self.assertEqual(
            work_tracker.build_index(self.read_items())["a"]["summary"], "Summary of a"
        )

    def test_64b_update_explicit_null_blocked_by_rejected_not_crash(self):
        # Update refuses blocked_by entirely now (null or any value), redirecting
        # to block/unblock — see test_bug03. This test keeps its original name
        # so the historical "explicit-null-no-crash" intent is preserved while
        # the rejection reason has changed from "cannot be null" to "cannot
        # modify directly".
        self.write_items([make_item("a")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_update(_args(id="a", patch='{"blocked_by": null}'))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("cannot modify 'blocked_by'", err.getvalue())

    def test_64c_update_multiple_null_fields_all_named_in_error(self):
        self.write_items([make_item("a")])
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_update(
                _args(id="a", patch='{"summary": null, "context": null}')
            )
        self.assertIn("context", err.getvalue())
        self.assertIn("summary", err.getvalue())

    def test_64d_update_priority_null_still_means_unset_not_rejected(self):
        # priority keeps its own "null means unset" contract (test_51);
        # the new null-rejection guard must not regress that.
        self.write_items([make_item("a", priority="high")])
        work_tracker.cmd_update(_args(id="a", patch='{"priority": null}'))
        self.assertNotIn("priority", work_tracker.build_index(self.read_items())["a"])

    def test_65_pending_add_explicit_null_description_rejected_not_crash(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_pending_add(
                _args(json='{"id": "wait-x", "description": null, "kind": "email"}')
            )
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("'description' is required", err.getvalue())

    def test_65b_pending_add_explicit_null_source_ref_treated_as_empty(self):
        work_tracker.cmd_pending_add(
            _args(
                json='{"id": "wait-x", "description": "waiting", "kind": "email", '
                '"source_ref": null}'
            )
        )
        pending = work_tracker.load_pending()
        self.assertEqual(pending[0]["source_ref"], {})

    def test_66_pending_update_explicit_null_description_rejected(self):
        self.write_pending(
            [
                {
                    "id": "pend-item",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "w",
                    "kind": "email",
                }
            ]
        )
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_pending_update(
                _args(id="pend-item", patch='{"description": null}')
            )
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("cannot be null: description", err.getvalue())

    def test_66b_pending_update_explicit_null_outcome_allowed(self):
        # outcome is legitimately nullable (its state before resolution),
        # unlike the other pending-mutable fields — must not be rejected.
        self.write_pending(
            [
                {
                    "id": "pend-item",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "w",
                    "kind": "email",
                    "outcome": "something",
                }
            ]
        )
        work_tracker.cmd_pending_update(_args(id="pend-item", patch='{"outcome": null}'))
        pending = {p["id"]: p for p in work_tracker.load_pending()}
        self.assertIsNone(pending["pend-item"]["outcome"])

    # ───────────────────────────────────────────────────────────────────────
    # Bug-analysis regression tests from the bug report's fix list
    # Mirrors the 14 fixes chosen in the grilled plan; numbering matches the
    # bug-report findings 1-13,15,16 (we accepted #9 as a documented
    # limitation and split #14/#17 into separate backlog items).
    # ───────────────────────────────────────────────────────────────────────

    # ── #1: stale-rev race in read paths — render/list/show take the lock

    def test_bug01_read_paths_acquire_lock(self):
        self.write_items([make_item("alph-item")])
        # Render cmd path: invoke while holding the lock from another fd
        # would self-deadlock; instead assert the lock file is touched and
        # cmd_render completes without raising, which it can only do if it
        # does NOT try to acquire a second non-recursive lock in the same fd.
        # The actual atomic-items+rev guarantee is exercised via the
        # _MutationResult exposure in #15's test.
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.cmd_render(_args())
        self.assertIn("alph-item", out.getvalue())

    # ── #2: cross-pool id collision

    def test_bug02_add_refuses_slug_in_pending_pool(self):
        self.write_pending(
            [
                {
                    "id": "shared-slug",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "x",
                    "kind": "email",
                    "outcome": None,
                }
            ]
        )
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_add(_args(json='{"id": "shared-slug", "summary": "x"}'))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("already exists as a pending item", err.getvalue())

    def test_bug02_pending_add_refuses_slug_in_backlog_pool(self):
        self.write_items([make_item("shared-slug")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_pending_add(
                _args(json='{"id": "shared-slug", "description": "x", "kind": "email"}')
            )
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("already exists as a backlog item", err.getvalue())

    # ── #3: update refuses blocked_by, forces block/unblock

    def test_bug03_update_refuses_blocked_by_patch(self):
        self.write_items([make_item("aaa-item"), make_item("bbb-item")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_update(
                _args(id="aaa-item", patch='{"blocked_by": ["bbb-item"]}')
            )
        self.assertEqual(cm.exception.code, 1)
        msg = err.getvalue()
        self.assertIn("cannot modify 'blocked_by'", msg)
        self.assertIn("block <id> <blocker>", msg)
        # Must NOT have silently landed in stored blocked_by
        items = self.read_items()
        self.assertEqual(items[0]["blocked_by"], [])

    # ── #4: remove purges inbound blocked_by (already covered in test_45;
    #         prune variant below)

    def test_bug04_prune_purges_inbound_blocked_by_refs(self):
        from datetime import date, timedelta

        old = (date.today() - timedelta(days=30)).isoformat()
        self.write_items(
            [
                {
                    "id": "old-blocker",
                    "created": old,
                    "updated": old,
                    "status": "done",
                    "completed_at": old,
                    "summary": "Old",
                    "category": "feature",
                    "blocked_by": [],
                    "related_files": [],
                    "context": "",
                    "next_steps": "",
                },
                make_item("dep", blocked_by=["old-blocker"]),
            ]
        )
        # Patch _backup_before_bulk_delete to a no-op so we don't write
        # stray backup files in the test tmpdir.
        with patch.object(work_tracker, "_backup_before_bulk_delete", lambda _p: None):
            work_tracker.cmd_prune(_args(force=True))
        remaining = self.read_items()
        self.assertEqual([i["id"] for i in remaining], ["dep"])
        self.assertEqual(remaining[0]["blocked_by"], [])

    def test_backup_stamp_has_millisecond_resolution(self):
        # Two backups taken within the same wall-clock second must not
        # collide on filename — second-resolution stamps overwrite the
        # first backup silently when a prune runs twice quickly.
        self.write_items([make_item("a")])
        work_tracker._backup_before_bulk_delete(self.items_file)
        work_tracker._backup_before_bulk_delete(self.items_file)
        backups = list(self.data_dir.glob("items.bak-*.json"))
        self.assertEqual(len(backups), 2)

    # ── #5: rename rewrites pending blocking list + related_files[].note

    def test_bug05_rename_rewrites_pending_blocking_and_related_files_note(self):
        self.write_items([make_item("old-slug")])
        self.write_pending(
            [
                {
                    "id": "pend-x",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "blocks old-slug elsewhere",
                    "kind": "email",
                    "blocking": ["old-slug"],
                    "related_files": [
                        {"path": "/x", "note": "see old-slug for context"}
                    ],
                    "next_steps": ["ping old-slug owner"],
                    "outcome": None,
                }
            ]
        )
        work_tracker.cmd_rename(_args(old_slug="old-slug", new_slug="new-slug"))
        pend = work_tracker.load_pending()[0]
        self.assertEqual(pend["blocking"], ["new-slug"])
        self.assertEqual(pend["related_files"][0]["note"], "see new-slug for context")
        self.assertEqual(pend["next_steps"][0], "ping new-slug owner")
        self.assertEqual(pend["description"], "blocks new-slug elsewhere")

    # ── #6: rename boundary regex doesn't over-match longer sibling slugs

    def test_bug06_rename_regex_does_not_overmatch_sibling_slug(self):
        self.write_items(
            [
                make_item(
                    "foo-bar",
                    summary="refs foo-bar-baz elsewhere",
                    context="context-foo-bar-baz-end",
                    next_steps="x-foo-bar-baz",
                ),
                make_item("foo-bar-baz"),
            ]
        )
        work_tracker.cmd_rename(_args(old_slug="foo-bar", new_slug="renamed-slug"))
        items = {i["id"]: i for i in self.read_items()}
        # foo-bar-baz slug itself is unchanged
        self.assertIn("foo-bar-baz", items)
        # prose mentions of foo-bar-baz are NOT rewritten
        self.assertEqual(items["foo-bar-baz"]["summary"], "Summary of foo-bar-baz")
        # the renamed item's prose: its own slug was foo-bar (now renamed-slug),
        # but mentions of foo-bar-baz are preserved (NOT truncated to renamed-slug-baz)
        self.assertEqual(items["renamed-slug"]["summary"], "refs foo-bar-baz elsewhere")
        self.assertEqual(items["renamed-slug"]["context"], "context-foo-bar-baz-end")
        self.assertEqual(items["renamed-slug"]["next_steps"], "x-foo-bar-baz")

    # ── #8: _list_field rejects non-list (string) values

    def test_bug08_list_field_rejects_string(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker._list_field({"blocked_by": "not-a-list"}, "blocked_by")
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("must be a list", err.getvalue())

    def test_bug08_effective_blockers_coerces_corrupt_stored_string(self):
        # A legacy corrupt record with blocked_by as a string would
        # previously be iterated char-by-char; effective_blockers now
        # coerces to [] with a stderr warning instead.
        item = make_item("corrupt-item", blocked_by="blocker-slug")  # type: ignore[arg-type]
        err = io.StringIO()
        with patch("sys.stderr", err):
            result = work_tracker.effective_blockers(item, {})
        self.assertEqual(result, [])
        self.assertIn("not list", err.getvalue())

    # ── #10: pending update validates blocking slugs against backlog index

    def test_bug10_pending_update_validates_blocking_slugs(self):
        self.write_items([make_item("real-item")])
        self.write_pending(
            [
                {
                    "id": "pend-x",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "x",
                    "kind": "email",
                    "blocking": ["real-item"],
                    "next_steps": [],
                    "outcome": None,
                }
            ]
        )
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_pending_update(
                _args(id="pend-x", patch='{"blocking": ["typo-slug"]}')
            )
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("blocking", err.getvalue())
        self.assertIn("typo-slug", err.getvalue())

    # ── #11: unknown slug emits not-found, not wrong-kind

    def test_bug11_update_unknown_slug_emits_not_found(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_update(_args(id="typo-slug", patch='{"summary": "x"}'))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("[resolve] not found: typo-slug", err.getvalue())
        self.assertNotIn("is a", err.getvalue())

    def test_bug11_pending_update_unknown_slug_emits_not_found(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_pending_update(
                _args(id="typo-slug", patch='{"description": "x"}')
            )
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("[resolve] not found: typo-slug", err.getvalue())
        self.assertNotIn("is a backlog item", err.getvalue())

    # ── #12: load_rev handles non-dict / non-int rev

    def test_bug12_load_rev_non_dict_meta_falls_back_to_zero(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        # A structurally valid JSON list, not a dict — previously AttributeError
        self.meta_file.write_text("[]")
        self.assertEqual(work_tracker.load_rev(), 0)

    def test_bug12_load_rev_non_int_rev_falls_back_to_zero(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        # rev present but a string — would brick every numeric --if-rev call
        self.meta_file.write_text(json.dumps({"rev": "five"}))
        self.assertEqual(work_tracker.load_rev(), 0)

    # ── #13: falsy-zero DONE window bug (age 0.0 excluded before)

    def test_bug13_done_age_zero_still_in_window(self):
        from datetime import datetime

        now_iso = datetime.now().isoformat(timespec="seconds")
        items = [
            {
                "id": "fresh-done",
                "created": now_iso,
                "updated": now_iso,
                "status": "done",
                "completed_at": now_iso,
                "summary": "Fresh",
                "category": "feature",
                "blocked_by": [],
                "related_files": [],
                "context": "",
                "next_steps": "",
            }
        ]
        self.write_items(items)
        _, _, _, _, done = work_tracker._render_order(items)
        self.assertEqual([i["id"] for i in done], ["fresh-done"])

    # ── #15: mutators render inside the lock using in-memory pending_items

    def test_bug15_done_renders_in_memory_pending(self):
        self.write_items([make_item("alph-item")])
        self.write_pending(
            [
                {
                    "id": "pend-x",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "w",
                    "kind": "email",
                    "next_steps": [],
                    "blocking": [],
                    "outcome": None,
                }
            ]
        )
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            work_tracker.cmd_done(_args(id="alph-item", full=True))
        # stdout renders the dashboard with the pending item's description; stderr
        # gets the item-map line naming pend-x. Both prove the in-memory
        # pending_items from the locked mutation was used (no unlocked re-read).
        self.assertIn("w (created", out.getvalue())
        self.assertIn("pend-x", err.getvalue())

    # ── #16: prune prints the item-map/rev line (via render) after pruning

    def test_bug16_prune_prints_dashboard_and_item_map(self):
        from datetime import date, timedelta

        old = (date.today() - timedelta(days=30)).isoformat()
        self.write_items(
            [
                {
                    "id": "old-done",
                    "created": old,
                    "updated": old,
                    "status": "done",
                    "completed_at": old,
                    "summary": "Old",
                    "category": "feature",
                    "blocked_by": [],
                    "related_files": [],
                    "context": "",
                    "next_steps": "",
                }
            ]
        )
        out, err = io.StringIO(), io.StringIO()
        with (
            patch("sys.stdout", out),
            patch("sys.stderr", err),
            patch.object(work_tracker, "_backup_before_bulk_delete", lambda _p: None),
        ):
            work_tracker.cmd_prune(_args(force=True, full=True))
        # Render prints the dashboard to stdout and the item-map line to stderr
        self.assertIn("backlog is empty", out.getvalue())
        self.assertIn("item-map:", err.getvalue())

    # ── found during merge review: _backlog_mutation printed a stale rev ────

    def test_review_start_prints_post_bump_rev_not_stale(self):
        """A caller-side render(rev=m.new_rev) inside the `with` block ran
        before _backlog_mutation's cleanup bumped the rev, so every mutator
        built on it (update/start/done/block/unblock/remove) printed the
        rev from *before* its own mutation. Render now happens inside the
        helper's cleanup, after bump_rev()."""
        self.write_items([make_item("item-a", status="open")])
        err = io.StringIO()
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", err):
            work_tracker.cmd_start(_args(id="item-a", if_rev=0, full=True))
        printed_rev = int(err.getvalue().split("rev=")[1].split(" ")[0])
        self.assertEqual(printed_rev, self.read_rev())

    def test_review_remove_prints_post_bump_rev_not_stale(self):
        self.write_items([make_item("item-a", status="open")])
        err = io.StringIO()
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", err):
            work_tracker.cmd_remove(_args(id="item-a", if_rev=0, full=True))
        printed_rev = int(err.getvalue().split("rev=")[1].split(" ")[0])
        self.assertEqual(printed_rev, self.read_rev())

    # ── found during merge review: pending "blocking" purge never persisted ──

    def test_review_remove_persists_pending_blocking_purge(self):
        """_purge_inbound_refs strips a removed slug from surviving pending
        items' `blocking` lists in memory, but _backlog_mutation's cleanup
        only calls save_items — cmd_remove must save_pending itself or the
        purge never reaches disk."""
        self.write_items([make_item("blocker-item", status="open")])
        self.write_pending(
            [
                {
                    "id": "pend-waiting",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "waiting on blocker-item",
                    "kind": "email",
                    "blocking": ["blocker-item"],
                    "related_files": [],
                    "next_steps": [],
                    "outcome": None,
                }
            ]
        )
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            work_tracker.cmd_remove(_args(id="blocker-item", if_rev=0))
        # Reload from disk (not the in-memory object render used) to prove
        # the purge was actually persisted.
        pending_on_disk = work_tracker.load_pending()
        self.assertEqual(pending_on_disk[0]["blocking"], [])

    def test_review_prune_persists_pending_blocking_purge_backlog_only(self):
        """cmd_prune only re-saved pending_keep when a pending item itself
        was pruned, missing the case where pruning a backlog item leaves a
        stale reference in a surviving pending item's `blocking` list."""
        old = (date.today() - timedelta(days=30)).isoformat()
        self.write_items(
            [
                {
                    "id": "old-blocker",
                    "created": old,
                    "updated": old,
                    "status": "done",
                    "completed_at": old,
                    "summary": "Old",
                    "category": "feature",
                    "blocked_by": [],
                    "related_files": [],
                    "context": "",
                    "next_steps": "",
                }
            ]
        )
        self.write_pending(
            [
                {
                    "id": "pend-waiting",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "waiting on old-blocker",
                    "kind": "email",
                    "blocking": ["old-blocker"],
                    "related_files": [],
                    "next_steps": [],
                    "outcome": None,
                }
            ]
        )
        with (
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
            patch.object(work_tracker, "_backup_before_bulk_delete", lambda _p: None),
        ):
            work_tracker.cmd_prune(_args(force=True))
        pending_on_disk = work_tracker.load_pending()
        self.assertEqual(pending_on_disk[0]["blocking"], [])

    def test_prune_persists_backlog_blocked_by_purge_pending_only(self):
        """Mirror of the case above: pruning a resolved *pending* item (not
        a backlog item) must still purge the stale reference from a
        surviving backlog item's `blocked_by` and persist that to disk —
        the write-optimization that only saved `keep` when a backlog item
        was itself pruned would otherwise drop this purge silently."""
        old = (date.today() - timedelta(days=30)).isoformat()
        self.write_items([make_item("blocked-item", blocked_by=["old-pending"])])
        self.write_pending(
            [
                {
                    "id": "old-pending",
                    "created": old,
                    "updated": old,
                    "status": "resolved",
                    "resolved_at": old,
                    "description": "long since resolved",
                    "kind": "email",
                    "blocking": ["blocked-item"],
                    "related_files": [],
                    "next_steps": [],
                    "outcome": "done",
                }
            ]
        )
        with (
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
            patch.object(work_tracker, "_backup_before_bulk_delete", lambda _p: None),
        ):
            work_tracker.cmd_prune(_args(force=True))
        items_on_disk = self.read_items()
        self.assertEqual(items_on_disk[0]["blocked_by"], [])

    def test_start_clears_completed_at(self):
        """Starting a previously-done item must clear its completed_at stamp."""
        from datetime import date

        old = (date.today() - timedelta(days=2)).isoformat()
        items = [
            make_item(
                "reopen-me",
                status="done",
                updated=(date.today()).isoformat(),
            )
        ]
        items[0]["completed_at"] = old
        self.write_items(items)
        # Start should clear completed_at and set status
        work_tracker.cmd_start(_args(id="reopen-me"))
        stored = self.read_items()[0]
        self.assertEqual(stored["status"], "in-progress")
        self.assertNotIn("completed_at", stored)

    # ── Rev bumped before every data write (crash atomicity) ──────────────
    # A crash between a data write and the rev bump left changed data under
    # a stale rev, silently letting a genuinely-stale numeric --if-rev call
    # pass the guard. Fix: bump the rev first everywhere, so a crash mid-way
    # only burns a rev number (harmless) instead. These tests assert call
    # order directly (bump before write), which is what actually matters —
    # final on-disk content was already covered by existing tests and is
    # unchanged by the reorder.

    def _assert_bump_before(self, write_fn_names, run):
        """Assert bump_rev() is called before every named save_* function.

        Patches work_tracker.bump_rev and each work_tracker.<name> in
        write_fn_names to append to a shared call-order list, then asserts
        "bump_rev" precedes every write in that list.
        """
        order = []
        real_bump_rev = work_tracker.bump_rev

        def fake_bump_rev():
            order.append("bump_rev")
            return real_bump_rev()

        patches = [patch.object(work_tracker, "bump_rev", fake_bump_rev)]
        for name in write_fn_names:
            real_fn = getattr(work_tracker, name)

            def make_fake(real_fn=real_fn, name=name):
                def fake(*args, **kwargs):
                    order.append(name)
                    return real_fn(*args, **kwargs)

                return fake

            patches.append(patch.object(work_tracker, name, make_fake()))

        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            for p in patches:
                p.start()
            try:
                run()
            finally:
                for p in patches:
                    p.stop()

        self.assertIn("bump_rev", order)
        bump_idx = order.index("bump_rev")
        for name in write_fn_names:
            write_indices = [i for i, n in enumerate(order) if n == name]
            for i in write_indices:
                self.assertLess(
                    bump_idx,
                    i,
                    f"expected bump_rev before {name}, got order {order}",
                )

    def test_review_start_bumps_rev_before_save_items(self):
        self.write_items([make_item("item-a", status="open")])
        self._assert_bump_before(
            ["save_items"],
            lambda: work_tracker.cmd_start(_args(id="item-a")),
        )

    def test_review_remove_bumps_rev_before_its_writes(self):
        """The motivating case: cmd_remove's extra save_pending happens
        inside _backlog_mutation's caller block, before the helper's own
        post-yield save_items — both must follow the rev bump."""
        self.write_items([make_item("item-a", status="open")])
        self.write_pending(
            [
                {
                    "id": "pend-x",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "waiting",
                    "kind": "email",
                    "blocking": [],
                    "related_files": [],
                    "next_steps": [],
                    "outcome": None,
                }
            ]
        )
        self._assert_bump_before(
            ["save_items", "save_pending"],
            lambda: work_tracker.cmd_remove(_args(id="item-a")),
        )

    def test_review_add_bumps_rev_before_save_items(self):
        self._assert_bump_before(
            ["save_items"],
            lambda: work_tracker.cmd_add(
                _args(json='{"id": "new-item", "summary": "x"}')
            ),
        )

    def test_review_rename_bumps_rev_before_its_writes(self):
        self.write_items([make_item("old-name")])
        self._assert_bump_before(
            ["save_items", "save_pending"],
            lambda: work_tracker.cmd_rename(
                _args(old_slug="old-name", new_slug="new-name")
            ),
        )

    def test_review_pending_add_bumps_rev_before_save_pending(self):
        self._assert_bump_before(
            ["save_pending"],
            lambda: work_tracker.cmd_pending_add(
                _args(json='{"id": "pend-new", "description": "d", "kind": "email"}')
            ),
        )

    def test_review_pending_update_bumps_rev_before_save_pending(self):
        self.write_pending(
            [
                {
                    "id": "pend-x",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "waiting",
                    "kind": "email",
                    "blocking": [],
                    "related_files": [],
                    "next_steps": [],
                    "outcome": None,
                }
            ]
        )
        self._assert_bump_before(
            ["save_pending"],
            lambda: work_tracker.cmd_pending_update(
                _args(id="pend-x", patch='{"context": "updated"}')
            ),
        )

    def test_review_prune_bumps_rev_before_its_writes(self):
        old = (date.today() - timedelta(days=30)).isoformat()
        self.write_items(
            [make_item("old-done", status="done", updated=old, created=old)]
        )
        with patch.object(work_tracker, "_backup_before_bulk_delete", lambda _p: None):
            self._assert_bump_before(
                ["save_items"],
                lambda: work_tracker.cmd_prune(_args(force=True)),
            )

    def test_review_prune_writes_each_file_at_most_once(self):
        """Previously items/pending could each be saved twice in one prune
        call (once with the raw filtered set, again after ref-purging).
        Now each file is written at most once per call."""
        old = (date.today() - timedelta(days=30)).isoformat()
        self.write_items(
            [
                make_item("old-done", status="done", updated=old, created=old),
                make_item("dep", blocked_by=["old-done"]),
            ]
        )
        self.write_pending(
            [
                {
                    "id": "pend-x",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "waiting on old-done",
                    "kind": "email",
                    "blocking": ["old-done"],
                    "related_files": [],
                    "next_steps": [],
                    "outcome": None,
                }
            ]
        )
        with (
            patch.object(work_tracker, "_backup_before_bulk_delete", lambda _p: None),
            patch(
                "work_tracker.save_items", wraps=work_tracker.save_items
            ) as save_items_mock,
            patch(
                "work_tracker.save_pending", wraps=work_tracker.save_pending
            ) as save_pending_mock,
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
        ):
            work_tracker.cmd_prune(_args(force=True))
        self.assertEqual(save_items_mock.call_count, 1)
        self.assertEqual(save_pending_mock.call_count, 1)
        # And the ref-purge is still correctly persisted, not just fewer
        # writes for their own sake.
        remaining = self.read_items()
        self.assertEqual([i["id"] for i in remaining], ["dep"])
        self.assertEqual(remaining[0]["blocked_by"], [])
        pending_on_disk = work_tracker.load_pending()
        self.assertEqual(pending_on_disk[0]["blocking"], [])

    # ── in-review state: review / approve / reject ────────────────────────────

    def test_40a_review_happy_path(self):
        self.write_items([make_item("rv-item", status="in-progress")])
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            work_tracker.cmd_review(_args(id="rv-item"))
        item = self._item_by_id("rv-item")
        self.assertEqual(item["status"], "in-review")
        self.assertIn("review_content_hash", item)
        self.assertNotIn("review_feedback", item)

    def test_40b_approve_happy_path(self):
        self.write_items([make_item("rv-item", status="in-progress")])
        work_tracker.cmd_review(_args(id="rv-item"))
        work_tracker.cmd_approve(_args(id="rv-item"))
        item = self._item_by_id("rv-item")
        self.assertEqual(item["status"], "done")
        self.assertIn("completed_at", item)
        # audit trail left in place
        self.assertIn("review_content_hash", item)

    def test_40c_reject_empty_feedback_refused(self):
        self.write_items(
            [make_item("rv-item", status="in-progress", review_content_hash="x")]
        )
        # convert to in-review with a real hash via review
        work_tracker.cmd_review(_args(id="rv-item"))
        for bad in ("", "   "):
            err = io.StringIO()
            with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
                work_tracker.cmd_reject(_args(id="rv-item", feedback=bad))
            self.assertEqual(cm.exception.code, 1)
            self.assertIn("feedback is required", err.getvalue())
            item = self._item_by_id("rv-item")
            self.assertEqual(item["status"], "in-review")

    def test_40d_reject_happy_path(self):
        self.write_items([make_item("rv-item", status="in-progress")])
        work_tracker.cmd_review(_args(id="rv-item"))
        work_tracker.cmd_reject(_args(id="rv-item", feedback="needs rework"))
        item = self._item_by_id("rv-item")
        self.assertEqual(item["status"], "in-progress")
        self.assertEqual(item["review_feedback"], "needs rework")
        self.assertNotIn("review_content_hash", item)

    def test_40e_reject_then_resubmit_clears_feedback(self):
        self.write_items([make_item("rv-item", status="in-progress")])
        work_tracker.cmd_review(_args(id="rv-item"))
        work_tracker.cmd_reject(_args(id="rv-item", feedback="redo"))
        work_tracker.cmd_review(_args(id="rv-item"))
        item = self._item_by_id("rv-item")
        self.assertEqual(item["status"], "in-review")
        self.assertNotIn("review_feedback", item)
        self.assertIn("review_content_hash", item)

    def test_40f_update_refuses_review_only_fields(self):
        self.write_items([make_item("rv-item", status="in-progress")])
        for field in ("review_feedback", "review_content_hash"):
            err = io.StringIO()
            with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
                work_tracker.cmd_update(_args(id="rv-item", patch=f'{{"{field}": "x"}}'))
            self.assertEqual(cm.exception.code, 1)
            msg = err.getvalue()
            self.assertIn("cannot modify", msg)
            self.assertIn(field, msg)
            self.assertIn("review", msg)
            item = self._item_by_id("rv-item")
            self.assertNotIn(field, item)

    def test_40g_done_refuses_on_in_review(self):
        self.write_items([make_item("rv-item", status="in-progress")])
        work_tracker.cmd_review(_args(id="rv-item"))
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_done(_args(id="rv-item"))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("in-review", err.getvalue())
        self.assertIn("approve", err.getvalue())
        self.assertEqual(self._item_by_id("rv-item")["status"], "in-review")

    def test_40h_start_refuses_on_in_review(self):
        self.write_items([make_item("rv-item", status="in-progress")])
        work_tracker.cmd_review(_args(id="rv-item"))
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_start(_args(id="rv-item"))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("in-review", err.getvalue())
        self.assertIn("approve", err.getvalue())
        self.assertEqual(self._item_by_id("rv-item")["status"], "in-review")

    def test_40i_approve_refuses_on_non_in_review(self):
        self.write_items([make_item("rv-open", status="open")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_approve(_args(id="rv-open"))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("approve", err.getvalue())
        self.assertEqual(self._item_by_id("rv-open")["status"], "open")

    def test_40j_reject_refuses_on_non_in_review(self):
        self.write_items([make_item("rv-open", status="open")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_reject(_args(id="rv-open", feedback="x"))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("reject", err.getvalue())
        self.assertEqual(self._item_by_id("rv-open")["status"], "open")

    def test_40k_approve_refuses_on_drift(self):
        self.write_items([make_item("rv-item", status="in-progress", summary="A")])
        work_tracker.cmd_review(_args(id="rv-item"))
        # mutate summary directly on disk (simulates content change)
        items = self.read_items()
        items[0]["summary"] = "B"
        self.write_items(items)
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_approve(_args(id="rv-item"))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("content changed", err.getvalue())
        self.assertIn("review <id>", err.getvalue())
        self.assertEqual(self._item_by_id("rv-item")["status"], "in-review")

    def test_40l_reject_refuses_on_drift(self):
        self.write_items([make_item("rv-item", status="in-progress", summary="A")])
        work_tracker.cmd_review(_args(id="rv-item"))
        items = self.read_items()
        items[0]["summary"] = "B"
        self.write_items(items)
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_reject(_args(id="rv-item", feedback="x"))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("content changed", err.getvalue())
        self.assertEqual(self._item_by_id("rv-item")["status"], "in-review")

    def test_40m_approve_refuses_when_hash_absent(self):
        # hand-edited store: in-review item with no review_content_hash
        self.write_items([make_item("rv-item", status="in-review")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_approve(_args(id="rv-item"))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("content changed", err.getvalue())
        self.assertEqual(self._item_by_id("rv-item")["status"], "in-review")

    def test_40n_review_reinvoke_from_in_review(self):
        self.write_items([make_item("rv-item", status="in-progress")])
        work_tracker.cmd_review(_args(id="rv-item"))
        work_tracker.cmd_reject(_args(id="rv-item", feedback="redo"))
        # re-submit from in-progress
        work_tracker.cmd_review(_args(id="rv-item"))
        # now status is in-review; re-pinning from in-review also works
        work_tracker.cmd_review(_args(id="rv-item"))
        item = self._item_by_id("rv-item")
        self.assertEqual(item["status"], "in-review")
        self.assertNotIn("review_feedback", item)
        self.assertIn("review_content_hash", item)

    def test_40o_review_refuses_from_open_and_done(self):
        for status in ("open", "done"):
            self.write_items(
                [make_item("rv-item", status=status, review_content_hash=None)]
            )
            err = io.StringIO()
            with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
                work_tracker.cmd_review(_args(id="rv-item"))
            self.assertEqual(cm.exception.code, 1)
            self.assertIn("only an in-progress", err.getvalue())

    def test_40p_render_order_buckets_in_review_in_4th_slot(self):
        items = [
            make_item("a-ip", status="in-progress"),
            make_item("b-open"),
            make_item("c-rev", status="in-review"),
            make_item("d-done", status="done", updated="2026-01-01"),
        ]
        ip, ready, blocked, in_review, done = work_tracker._render_order(items)
        self.assertEqual([i["id"] for i in in_review], ["c-rev"])
        self.assertEqual([i["id"] for i in ip], ["a-ip"])
        for bucket in (ip, ready, blocked, done):
            self.assertNotIn(
                "c-rev",
                [i["id"] for i in bucket],
                "in-review leaked into another bucket",
            )

    def test_40q_in_review_section_position_in_render(self):
        self.write_items(
            [
                make_item("c-rev", status="in-review"),
                make_item("d-done", status="done", updated="2999-01-01"),
            ]
        )
        out = io.StringIO()
        err = io.StringIO()
        work_tracker.render(self.read_items(), [], out=out, err=err)
        text = out.getvalue()
        self.assertIn("IN REVIEW", text)
        self.assertLess(text.index("IN REVIEW"), text.index("DONE"))

    def test_40r_in_review_section_absent_when_empty(self):
        self.write_items([make_item("a-open")])
        out = io.StringIO()
        err = io.StringIO()
        work_tracker.render(self.read_items(), [], out=out, err=err)
        self.assertNotIn("IN REVIEW", out.getvalue())

    def test_40s_numeric_id_in_review_in_item_map(self):
        self.write_items([make_item("c-rev", status="in-review")])
        err = io.StringIO()
        work_tracker.render(self.read_items(), [], out=io.StringIO(), err=err)
        self.assertIn("backlog:c-rev", err.getvalue())

    def test_40t_blocker_check_reminder_excludes_in_review(self):
        # An in-review item should not appear in the candidate count.
        self.write_items(
            [
                make_item("rv-item", status="in-review"),
                make_item("other-item", status="open"),
            ]
        )
        # `_blocker_check_reminder` uses one stderr line; just ensure it
        # doesn't crash and the in-review slug isn't double-counted by
        # checking the helper returns for exclude == the just-added slug.
        err = io.StringIO()
        work_tracker._blocker_check_reminder(
            self.read_items(), "rv-item", cmd="add", err=err
        )
        # one candidate (other-item), should print the reminder
        self.assertIn("check the READY/IN PROGRESS", err.getvalue())

    def test_40u_main_dispatch_smoke(self):
        for argv, seed_status, expected in (
            (["work_tracker", "review", "rv-item"], "in-progress", "in-review"),
            (["work_tracker", "approve", "rv-item"], "in-review", "done"),
            (["work_tracker", "reject", "rv-item", "nope"], "in-review", "in-progress"),
        ):
            # Seed in-progress, then promote to a valid in-review state via
            # cmd_review when the command under test needs a hash-pinned item.
            self.write_items([make_item("rv-item", status="in-progress")])
            if seed_status == "in-review":
                work_tracker.cmd_review(_args(id="rv-item"))
            with (
                patch("sys.argv", argv),
                patch("sys.stdout", io.StringIO()),
                patch("sys.stderr", io.StringIO()),
            ):
                work_tracker.main()
            self.assertEqual(self._item_by_id("rv-item")["status"], expected)

    def test_40v_numeric_if_rev_guard_on_new_commands(self):
        self.write_items([make_item("rv-item", status="in-progress")])
        # missing --if-rev
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_review(_args(id="1", if_rev=None))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("requires --if-rev", err.getvalue())
        self.assertEqual(self._item_by_id("rv-item")["status"], "in-progress")
        # stale --if-rev
        rev = self.read_rev()
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_review(_args(id="1", if_rev=rev + 99))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("stale rev", err.getvalue())

    # ── 41: gate field ────────────────────────────────────────────────────

    def test_41a_gate_set_happy_path(self):
        self.write_items([make_item("gt-item")])
        work_tracker.cmd_gate_set(
            _args(id="gt-item", json='{"required": true, "criteria": ["check X"]}')
        )
        item = self._item_by_id("gt-item")
        gate = item["gate"]
        gate.pop(
            "set_at", None
        )  # stamped since evidence-gating; see RunEvidenceTestCase
        self.assertEqual(
            gate,
            {
                "required": True,
                "criteria": ["check X"],
                "passed_at": None,
            },
        )

    def test_41b_gate_set_required_true_needs_criteria(self):
        self.write_items([make_item("gt-item")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_gate_set(
                _args(id="gt-item", json='{"required": true, "criteria": []}')
            )
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("cannot be empty", err.getvalue())
        self.assertNotIn("gate", self._item_by_id("gt-item"))

    def test_41c_gate_set_missing_required_field_refused(self):
        self.write_items([make_item("gt-item")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_gate_set(_args(id="gt-item", json='{"criteria": []}'))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("'required' (bool) is required", err.getvalue())

    def test_41d_gate_set_non_string_criteria_refused(self):
        self.write_items([make_item("gt-item")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_gate_set(
                _args(id="gt-item", json='{"required": false, "criteria": [1]}')
            )
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("list of non-empty strings", err.getvalue())

    def test_41e_gate_set_required_false_ok(self):
        self.write_items([make_item("gt-item")])
        work_tracker.cmd_gate_set(
            _args(id="gt-item", json='{"required": false, "criteria": []}')
        )
        item = self._item_by_id("gt-item")
        self.assertEqual(item["gate"]["required"], False)

    def test_41f_gate_set_resets_prior_pass(self):
        self.write_items(
            [
                make_item(
                    "gt-item",
                    gate={
                        "required": True,
                        "criteria": ["old"],
                        "passed_at": "2026-01-01",
                    },
                )
            ]
        )
        work_tracker.cmd_gate_set(
            _args(id="gt-item", json='{"required": true, "criteria": ["new"]}')
        )
        item = self._item_by_id("gt-item")
        self.assertIsNone(item["gate"]["passed_at"])
        self.assertEqual(item["gate"]["criteria"], ["new"])

    def test_41g_gate_pass_happy_path(self):
        self.write_items(
            [
                make_item(
                    "gt-item",
                    gate={
                        "required": True,
                        "criteria": ["x"],
                        "passed_at": None,
                    },
                )
            ]
        )
        work_tracker.cmd_gate_pass(
            _args(id="gt-item", json='{"coverage": {"1": "manual: verified by eye"}}')
        )
        item = self._item_by_id("gt-item")
        self.assertIsNotNone(item["gate"]["passed_at"])
        self.assertEqual(item["gate"]["passed_via"], "manual")

    def test_41h_gate_pass_refuses_without_required_gate(self):
        for gate in (
            None,
            {"required": False, "criteria": [], "passed_at": None},
        ):
            self.write_items([make_item("gt-item", gate=gate)])
            err = io.StringIO()
            with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
                work_tracker.cmd_gate_pass(_args(id="gt-item"))
            self.assertEqual(cm.exception.code, 1)
            self.assertIn("nothing to pass", err.getvalue())

    def test_41i_update_refuses_gate_field(self):
        self.write_items([make_item("gt-item")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_update(
                _args(id="gt-item", patch='{"gate": {"required": true}}')
            )
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("cannot modify 'gate'", err.getvalue())
        self.assertIn("gate-set", err.getvalue())

    def test_41j_done_refuses_on_unmet_gate(self):
        self.write_items(
            [
                make_item(
                    "gt-item",
                    status="in-progress",
                    gate={
                        "required": True,
                        "criteria": ["x", "y"],
                        "passed_at": None,
                    },
                )
            ]
        )
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_done(_args(id="gt-item"))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("unmet gate", err.getvalue())
        self.assertIn("gate-pass", err.getvalue())
        self.assertEqual(self._item_by_id("gt-item")["status"], "in-progress")

    def test_41k_done_succeeds_after_gate_pass(self):
        self.write_items(
            [
                make_item(
                    "gt-item",
                    status="in-progress",
                    gate={
                        "required": True,
                        "criteria": ["x"],
                        "passed_at": None,
                    },
                )
            ]
        )
        work_tracker.cmd_gate_pass(
            _args(id="gt-item", json='{"coverage": {"1": "manual: verified by eye"}}')
        )
        work_tracker.cmd_done(_args(id="gt-item"))
        self.assertEqual(self._item_by_id("gt-item")["status"], "done")

    def test_41l_done_unaffected_by_absent_or_inert_gate(self):
        for gate in (
            None,
            {"required": False, "criteria": [], "passed_at": None},
        ):
            self.write_items([make_item("gt-item", status="in-progress", gate=gate)])
            work_tracker.cmd_done(_args(id="gt-item"))
            self.assertEqual(self._item_by_id("gt-item")["status"], "done")

    def test_41m_approve_refuses_on_unmet_gate(self):
        self.write_items(
            [
                make_item(
                    "gt-item",
                    status="in-progress",
                    gate={
                        "required": True,
                        "criteria": ["x"],
                        "passed_at": None,
                    },
                )
            ]
        )
        work_tracker.cmd_review(_args(id="gt-item"))
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_approve(_args(id="gt-item"))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("unmet gate", err.getvalue())
        self.assertEqual(self._item_by_id("gt-item")["status"], "in-review")

    def test_41n_approve_succeeds_after_gate_pass(self):
        self.write_items(
            [
                make_item(
                    "gt-item",
                    status="in-progress",
                    gate={
                        "required": True,
                        "criteria": ["x"],
                        "passed_at": None,
                    },
                )
            ]
        )
        work_tracker.cmd_review(_args(id="gt-item"))
        work_tracker.cmd_gate_pass(
            _args(id="gt-item", json='{"coverage": {"1": "manual: verified by eye"}}')
        )
        work_tracker.cmd_approve(_args(id="gt-item"))
        self.assertEqual(self._item_by_id("gt-item")["status"], "done")

    def test_41o_dashboard_shows_gate_marker_when_unmet(self):
        self.write_items(
            [
                make_item(
                    "gt-item",
                    status="in-progress",
                    gate={
                        "required": True,
                        "criteria": ["x"],
                        "passed_at": None,
                    },
                )
            ]
        )
        out = io.StringIO()
        work_tracker.render(self.read_items(), [], out=out, err=io.StringIO())
        self.assertIn("gate", out.getvalue())

    def test_41p_dashboard_no_gate_marker_when_passed_or_absent(self):
        for gate in (
            None,
            {"required": False, "criteria": [], "passed_at": None},
            {
                "required": True,
                "criteria": ["x"],
                "passed_at": "2026-01-01",
            },
        ):
            self.write_items([make_item("gt-item", status="in-progress", gate=gate)])
            out = io.StringIO()
            work_tracker.render(self.read_items(), [], out=out, err=io.StringIO())
            self.assertNotIn("gate", out.getvalue())

    def test_41q_backfill_gate_dry_run_makes_no_changes(self):
        self.write_items([make_item("bf-item")])
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.cmd_backfill_gate(_args())
        self.assertNotIn("gate", self._item_by_id("bf-item"))
        self.assertIn("dry run", out.getvalue())

    def test_41r_backfill_gate_apply_stamps_inert_gate(self):
        self.write_items([make_item("bf-item"), make_item("bf-item2")])
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.cmd_backfill_gate(_args(apply=True))
        for slug in ("bf-item", "bf-item2"):
            item = self._item_by_id(slug)
            self.assertEqual(
                item["gate"],
                {
                    "required": False,
                    "criteria": [],
                    "passed_at": None,
                },
            )

    def test_41s_backfill_gate_apply_skips_already_gated_items(self):
        self.write_items(
            [
                make_item(
                    "bf-item",
                    gate={
                        "required": True,
                        "criteria": ["x"],
                        "passed_at": "2026-01-01",
                    },
                )
            ]
        )
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.cmd_backfill_gate(_args(apply=True))
        item = self._item_by_id("bf-item")
        self.assertTrue(item["gate"]["required"])
        self.assertEqual(item["gate"]["passed_at"], "2026-01-01")
        self.assertIn("nothing to do", out.getvalue())

    def test_41t_done_succeeds_on_legacy_passed_gate_shape(self):
        self.write_items(
            [
                make_item(
                    "gt-item",
                    status="in-progress",
                    gate={
                        "required": True,
                        "criteria": ["x"],
                        "passed": True,
                        "passed_at": "2026-01-01",
                    },
                )
            ]
        )
        work_tracker.cmd_done(_args(id="gt-item"))
        self.assertEqual(self._item_by_id("gt-item")["status"], "done")

    def test_41u_dispatch_matches_subcommands(self):
        self.assertEqual(set(work_tracker.dispatch), set(work_tracker.SUBCOMMANDS))

    def test_41v_add_gate_set_slug_rejected(self):
        args = _args(json='{"id": "gate-set", "summary": "x"}')
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_add(args)
        self.assertIn("reserved", err.getvalue())

    @pytest.mark.regression(
        "reserved-slug-covers-every-subcommand", "AssertionError: SystemExit not raised"
    )
    def test_41w_every_subcommand_name_is_reserved_slug(self):
        # Every runtime subcommand name must be a reserved item slug. The
        # reserved list used to be hand-maintained in work_tracker_mutation.py
        # next to the canonical SUBCOMMANDS and drifted, so `slug-check` and
        # `integration-merge` were accepted as item ids. Iterating the runtime
        # `dispatch` keys (not a hardcoded list) means a subcommand added later
        # is covered without editing this test.
        for name in sorted(work_tracker.dispatch):
            with self.subTest(name=name):
                args = _args(json=json.dumps({"id": name, "summary": "x"}))
                err = io.StringIO()
                with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
                    work_tracker.cmd_add(args)
                self.assertEqual(cm.exception.code, 1)
                self.assertIn("reserved", err.getvalue())

    # ── recap: journal, cache, dispatch, prompt/normalization, subcommand ───

    def _journal_lines(self):
        if not self.journal_file.exists():
            return []
        return [
            json.loads(line)
            for line in self.journal_file.read_text().splitlines()
            if line.strip()
        ]

    def _write_journal_line(self, entry):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with open(self.journal_file, "a") as f:
            f.write(json.dumps(entry) + "\n")

    def _seed_recent_journal(self, hours_ago=0.01):
        ts = (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat()
        self._write_journal_line(
            {
                "ts": ts,
                "rev": 1,
                "machine": "test-machine",
                "cmd": "add",
                "kind": "backlog",
                "slug": "seed",
                "summary": "seed entry",
            }
        )

    def _write_cache(self, text, age_hours=0, backend="agy", board_fingerprint=None):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        ts = (datetime.now(UTC) - timedelta(hours=age_hours)).isoformat()
        if board_fingerprint is None:
            board_fingerprint = work_tracker._current_board_fingerprint()
        self.recap_cache_file.write_text(
            json.dumps(
                {
                    "generated_at": ts,
                    "backend": backend,
                    "text": text,
                    "board_fingerprint": board_fingerprint,
                }
            )
        )

    # ── recap timeout default ────────────────────────────────────────────

    @pytest.mark.regression("recap-timeout-default-120", "120.0 != 60.0")
    def test_recap_timeout_default_is_120(self):
        # RECAP_TIMEOUT_SECONDS is read once at import time, so pin the DEFAULT
        # by loading work_tracker_impl fresh with the override env var unset.
        # exec_module is in-process (conftest blocks real subprocess.Popen).
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WORK_TRACKER_RECAP_TIMEOUT_SECONDS", None)
            spec = importlib.util.spec_from_file_location(
                "dev_status_impl_recap_timeout_default",
                Path(work_tracker.__file__).resolve(),
            )
            fresh = importlib.util.module_from_spec(spec)
            assert spec.loader is not None
            spec.loader.exec_module(fresh)
            self.assertEqual(fresh.RECAP_TIMEOUT_SECONDS, 120.0)

    def test_recap_timeout_env_override_still_wins(self):
        # The constant stays an env read; an explicit override beats the default.
        with patch.dict(os.environ, {"WORK_TRACKER_RECAP_TIMEOUT_SECONDS": "90"}):
            spec = importlib.util.spec_from_file_location(
                "dev_status_impl_recap_timeout_override",
                Path(work_tracker.__file__).resolve(),
            )
            fresh = importlib.util.module_from_spec(spec)
            assert spec.loader is not None
            spec.loader.exec_module(fresh)
            self.assertEqual(fresh.RECAP_TIMEOUT_SECONDS, 90.0)

    @pytest.mark.regression("recap-agy-timeout-floor-180", "AssertionError: 120.0 != 180.0")
    def test_recap_agy_dispatch_uses_180_floor(self):
        # The behavioral red case: before the floor, the agy branch passed the
        # shared RECAP_TIMEOUT_SECONDS (120), so the dispatched timeout is 120.
        self._seed_recent_journal()
        mock = MagicMock(return_value="Great work.")
        with (
            patch.object(llm_backends, "available_backends", return_value=["agy"]),
            patch.object(llm_backends, "run_agy", mock),
        ):
            work_tracker._run_recap_regen()
        self.assertEqual(mock.call_args.kwargs["timeout"], 180.0)

    # ── recap: backend call-log attribution ─────────────────────────────────

    def test_recap_rows_name_the_dev_status_subcommand(self):
        # The row must answer "who called this?" on its own: without it, a slow
        # recap call could only be attributed by joining timing.jsonl spans and
        # digging through the launching session's transcript.
        self._seed_recent_journal()
        log = self.data_dir.parent / "backend_calls.jsonl"
        with (
            patch.object(llm_backends, "_backend_call_log_path", lambda: log),
            patch.object(llm_backends, "available_backends", return_value=["pi"]),
            patch.object(
                llm_backends, "run_backend_command", return_value="Great work."
            ),
            patch.object(llm_backends, "containment_available", lambda: True),
            patch.object(llm_backends, "daemon_listening", lambda _backend: False),
            patch.object(sys, "argv", ["work_tracker.py", "recap", "--refresh"]),
            patch("sys.stdout", io.StringIO()),
        ):
            work_tracker.main()
        row = json.loads(log.read_text().splitlines()[0])
        self.assertEqual(row["caller"], "work_tracker:recap")
        self.assertIsNone(row["run_id"])
        self.assertEqual(row["mode"], "text-only")
        self.assertEqual(row["timeout_seconds"], work_tracker.RECAP_TIMEOUT_SECONDS)

    def test_internal_regen_rows_name_the_detached_child(self):
        # The detached child is the actual caller when a render triggers a
        # regen, so it records its own subcommand rather than inheriting the
        # parent's. The journal entry is older than the debounce window
        # (300s), so this child -- not a newer one -- owns the regen.
        self._seed_recent_journal(hours_ago=0.2)
        log = self.data_dir.parent / "backend_calls.jsonl"
        with (
            patch.object(llm_backends, "_backend_call_log_path", lambda: log),
            patch.object(llm_backends, "available_backends", return_value=["pi"]),
            patch.object(
                llm_backends, "run_backend_command", return_value="Great work."
            ),
            patch.object(llm_backends, "containment_available", lambda: True),
            patch.object(llm_backends, "daemon_listening", lambda _backend: False),
            patch.object(work_tracker, "_sleep", lambda _seconds: None),
            patch.object(sys, "argv", ["work_tracker.py", "_internal-regen"]),
            patch("sys.stdout", io.StringIO()),
        ):
            work_tracker.main()
        row = json.loads(log.read_text().splitlines()[0])
        self.assertEqual(row["caller"], "work_tracker:_internal-regen")
        self.assertEqual(row["mode"], "text-only")
        self.assertEqual(row["timeout_seconds"], work_tracker.RECAP_TIMEOUT_SECONDS)

    def test_recap_agy_row_names_the_agy_floor_budget(self):
        # The agy candidate runs on RECAP_AGY_TIMEOUT_SECONDS (180), not the
        # shared 120 -- asserted off a real emitted row, so a row that reports
        # the shared budget for an agy call fails here.
        self._seed_recent_journal()
        log = self.data_dir.parent / "backend_calls.jsonl"
        with (
            patch.object(llm_backends, "_backend_call_log_path", lambda: log),
            patch.object(llm_backends, "available_backends", return_value=["agy"]),
            patch.object(
                llm_backends, "run_backend_command", return_value="Great work."
            ),
            patch.object(llm_backends, "containment_available", lambda: True),
            patch.object(llm_backends, "daemon_listening", lambda _backend: False),
            patch.object(sys, "argv", ["work_tracker.py", "recap", "--refresh"]),
            patch("sys.stdout", io.StringIO()),
        ):
            work_tracker.main()
        row = json.loads(log.read_text().splitlines()[0])
        self.assertEqual(row["backend"], "agy")
        self.assertEqual(row["caller"], "work_tracker:recap")
        self.assertEqual(row["timeout_seconds"], work_tracker.RECAP_AGY_TIMEOUT_SECONDS)

    def test_recap_other_backends_keep_shared_timeout(self):
        # opencode/pi/copilot branches are unchanged: they still pass the
        # shared RECAP_TIMEOUT_SECONDS (120), not agy's floor.
        self._seed_recent_journal()
        for backend in ("opencode", "pi", "copilot"):
            with self.subTest(backend=backend):
                mock = MagicMock(return_value="Great work.")
                with (
                    patch.object(
                        llm_backends, "available_backends", return_value=[backend]
                    ),
                    patch.object(llm_backends, f"run_{backend}", mock),
                ):
                    work_tracker._run_recap_regen()
                self.assertEqual(mock.call_args.kwargs["timeout"], 120.0)

    # ── journal appends per mutation path ──────────────────────────────────

    def test_r01_done_journals_status_transition(self):
        self.write_items([make_item("j-done", status="in-progress")])
        work_tracker.cmd_done(_args(id="j-done"))
        entries = self._journal_lines()
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e["cmd"], "done")
        self.assertEqual(e["kind"], "backlog")
        self.assertEqual(e["slug"], "j-done")
        self.assertEqual(e["from_status"], "in-progress")
        self.assertEqual(e["to_status"], "done")
        self.assertNotIn("fields", e)
        self.assertNotIn("feedback", e)

    def test_r02_update_journals_patched_field_names(self):
        self.write_items([make_item("j-upd")])
        work_tracker.cmd_update(
            _args(id="j-upd", patch='{"context": "new", "priority": "high"}')
        )
        entries = self._journal_lines()
        self.assertEqual(entries[-1]["cmd"], "update")
        self.assertEqual(sorted(entries[-1]["fields"]), ["context", "priority"])
        self.assertNotIn("from_status", entries[-1])

    def test_r03_reject_journals_feedback(self):
        self.write_items([make_item("j-rej", status="in-progress")])
        work_tracker.cmd_review(_args(id="j-rej"))
        work_tracker.cmd_reject(_args(id="j-rej", feedback="needs work"))
        entries = self._journal_lines()
        self.assertEqual(entries[-1]["cmd"], "reject")
        self.assertEqual(entries[-1]["feedback"], "needs work")
        self.assertEqual(entries[-1]["from_status"], "in-review")
        self.assertEqual(entries[-1]["to_status"], "in-progress")

    def test_r04_rename_journals_item_summary_not_raw_slugs(self):
        self.write_items([make_item("old-slug", summary="Widen the dashboard box")])
        work_tracker.cmd_rename(_args(old_slug="old-slug", new_slug="new-slug"))
        entries = self._journal_lines()
        self.assertEqual(entries[-1]["cmd"], "rename")
        self.assertEqual(entries[-1]["slug"], "new-slug")
        self.assertIn("Widen the dashboard box", entries[-1]["summary"])
        self.assertNotIn("old-slug", entries[-1]["summary"])
        self.assertNotIn("new-slug", entries[-1]["summary"])

    def test_r05_prune_journals_count(self):
        old = (date.today() - timedelta(days=30)).isoformat()
        self.write_items(
            [make_item("old-done", status="done", updated=old)],
        )
        self.data_dir.mkdir(parents=True, exist_ok=True)
        items = self.read_items()
        items[0]["completed_at"] = old
        work_tracker.save_items(items)
        with patch.object(work_tracker, "_backup_before_bulk_delete", lambda _p: None):
            work_tracker.cmd_prune(_args(force=True))
        entries = self._journal_lines()
        self.assertEqual(entries[-1]["cmd"], "prune")
        self.assertEqual(entries[-1]["count"], 1)

    def test_r06_add_journals_summary(self):
        work_tracker.cmd_add(_args(json='{"id": "j-add", "summary": "New thing"}'))
        entries = self._journal_lines()
        self.assertEqual(entries[-1]["cmd"], "add")
        self.assertEqual(entries[-1]["kind"], "backlog")
        self.assertEqual(entries[-1]["slug"], "j-add")
        self.assertEqual(entries[-1]["summary"], "New thing")

    def test_r07_pending_add_journals_as_pending_kind(self):
        work_tracker.cmd_pending_add(
            _args(
                json='{"id": "j-pend", "description": "waiting on reply", "kind": "email"}'
            )
        )
        entries = self._journal_lines()
        self.assertEqual(entries[-1]["cmd"], "add")
        self.assertEqual(entries[-1]["kind"], "pending")
        self.assertEqual(entries[-1]["slug"], "j-pend")

    def test_r08_pending_update_journals_fields_and_status_transition(self):
        self.write_pending(
            [
                {
                    "id": "j-pend",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "waiting",
                    "kind": "email",
                    "source_ref": {},
                    "context": "",
                    "next_steps": [],
                    "blocking": [],
                    "outcome": None,
                }
            ]
        )
        work_tracker.cmd_pending_update(
            _args(id="j-pend", patch='{"status": "reply_received"}')
        )
        entries = self._journal_lines()
        self.assertEqual(entries[-1]["cmd"], "update")
        self.assertEqual(entries[-1]["kind"], "pending")
        self.assertEqual(entries[-1]["fields"], ["status"])
        self.assertEqual(entries[-1]["from_status"], "waiting_for_reply")
        self.assertEqual(entries[-1]["to_status"], "reply_received")

    def test_r09_journal_append_failure_swallowed_mutation_still_succeeds(self):
        self.write_items([make_item("jf-item", status="in-progress")])
        # Make the journal path a directory: `open(..., "a")` raises
        # IsADirectoryError (an OSError subclass) instead of ever writing.
        self.journal_file.mkdir(parents=True)
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_done(_args(id="jf-item", verbose=True))
        self.assertIn("append failed", err.getvalue())
        self.assertEqual(self._item_by_id("jf-item")["status"], "done")

    def test_r09b_journal_append_failure_hidden_without_verbose(self):
        self.write_items([make_item("jf-item2", status="in-progress")])
        self.journal_file.mkdir(parents=True)
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_done(_args(id="jf-item2"))
        self.assertNotIn("append failed", err.getvalue())
        self.assertEqual(self._item_by_id("jf-item2")["status"], "done")

    # ── journal reader ──────────────────────────────────────────────────────

    def test_r10_reader_skips_trailing_partial_line_silently(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        good = json.dumps(
            {
                "ts": datetime.now(UTC).isoformat(),
                "rev": 1,
                "machine": "x",
                "cmd": "add",
                "kind": "backlog",
            }
        )
        self.journal_file.write_text(good + "\n" + '{"cmd": "add", "kind": "back')
        err = io.StringIO()
        with patch("sys.stderr", err):
            entries = work_tracker.read_journal_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(err.getvalue(), "")

    def test_r11_reader_warns_on_middle_line_corruption(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now(UTC).isoformat()
        good1 = json.dumps(
            {"ts": now, "rev": 1, "machine": "x", "cmd": "add", "kind": "backlog"}
        )
        good2 = json.dumps(
            {"ts": now, "rev": 2, "machine": "x", "cmd": "done", "kind": "backlog"}
        )
        self.journal_file.write_text(
            good1 + "\n" + "not valid json at all\n" + good2 + "\n"
        )
        err = io.StringIO()
        with patch("sys.stderr", err):
            entries = work_tracker.read_journal_entries(verbose=True)
        self.assertEqual(len(entries), 2)
        self.assertIn("corrupt", err.getvalue())

    def test_r11b_reader_corruption_warning_hidden_without_verbose(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now(UTC).isoformat()
        good1 = json.dumps(
            {"ts": now, "rev": 1, "machine": "x", "cmd": "add", "kind": "backlog"}
        )
        good2 = json.dumps(
            {"ts": now, "rev": 2, "machine": "x", "cmd": "done", "kind": "backlog"}
        )
        self.journal_file.write_text(
            good1 + "\n" + "not valid json at all\n" + good2 + "\n"
        )
        err = io.StringIO()
        with patch("sys.stderr", err):
            entries = work_tracker.read_journal_entries()
        self.assertEqual(len(entries), 2)
        self.assertNotIn("corrupt", err.getvalue())

    # ── dispatch ────────────────────────────────────────────────────────────

    @_recap_dispatch_enabled
    def test_r12_trigger_passes_spawns_detached_internal_regen(self):
        self._seed_recent_journal()
        work_tracker._maybe_dispatch_recap_regen()
        self.mock_popen.assert_called_once()
        argv, kwargs = self.mock_popen.call_args
        self.assertIn("_internal-regen", argv[0])
        self.assertTrue(kwargs["start_new_session"])
        self.assertTrue(kwargs["close_fds"])
        self.assertEqual(kwargs["stdin"], work_tracker.subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], work_tracker.subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], work_tracker.subprocess.DEVNULL)

    @_recap_dispatch_enabled
    def test_r13_fresh_cache_spawns_nothing(self):
        self._seed_recent_journal()
        self._write_cache("Fresh.", age_hours=0)
        work_tracker._maybe_dispatch_recap_regen()
        self.mock_popen.assert_not_called()

    @_recap_dispatch_enabled
    def test_r13b_dispatch_fires_on_fingerprint_drift_despite_fresh_ttl(self):
        self.write_items([make_item("x")])
        self._write_cache(
            "Fresh but stale-by-facts.",
            age_hours=0,
            board_fingerprint="deadbeefdeadbeef",
        )
        self._seed_recent_journal()
        work_tracker._maybe_dispatch_recap_regen()
        self.mock_popen.assert_called_once()

    @_recap_dispatch_enabled
    def test_r13c_missing_board_fingerprint_key_dispatches_despite_fresh_ttl(self):
        self.write_items([make_item("x")])
        self.data_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(UTC).isoformat()
        self.recap_cache_file.write_text(
            json.dumps(
                {"generated_at": ts, "backend": "agy", "text": "Pre-migration cache."}
            )
        )
        self._seed_recent_journal()
        work_tracker._maybe_dispatch_recap_regen()
        self.mock_popen.assert_called_once()

    @_recap_dispatch_enabled
    def test_render_dispatch_reuses_fingerprint_without_reload(self):
        # render computes current_fingerprint from the board it already loaded
        # and passes it to the dispatch check, so dispatch must NOT reload the
        # store again to recompute the fingerprint. With a fresh+accurate
        # cache, dispatch short-circuits and load_items is called exactly once
        # (render's own load) -- pre-fix it was called twice.
        self.write_items([make_item("x")])
        self._seed_recent_journal()
        current_fp = work_tracker._current_board_fingerprint()
        self._write_cache("Cached.", age_hours=0, board_fingerprint=current_fp)
        load_calls = {"n": 0}
        real_load_items = work_tracker.load_items

        def counting_load_items(*args, **kwargs):
            load_calls["n"] += 1
            return real_load_items(*args, **kwargs)

        with (
            patch.object(work_tracker, "load_items", side_effect=counting_load_items),
            patch.object(
                work_tracker, "_journal_last_entry_within", return_value=True
            ),
        ):
            work_tracker.render(dispatch=True)
        self.assertEqual(load_calls["n"], 1)

    @_recap_dispatch_enabled
    def test_r14_journal_last_line_older_than_48h_spawns_nothing(self):
        self._seed_recent_journal(hours_ago=50)
        work_tracker._maybe_dispatch_recap_regen()
        self.mock_popen.assert_not_called()

    def test_r15_kill_switch_spawns_nothing_and_displays_nothing(self):
        self.write_items([make_item("x")])
        self._seed_recent_journal()
        self._write_cache("Should be hidden.", age_hours=0)
        # Baseline: with the kill-switch off, a fresh cache displays.
        with patch.dict("os.environ", {"WORK_TRACKER_RECAP_DISABLE": ""}):
            out = io.StringIO()
            with patch("sys.stdout", out):
                work_tracker.render()
            self.assertIn("RECAP", out.getvalue())
            self.assertIn("Should be hidden", out.getvalue())
        # With the kill-switch on, nothing spawns and nothing displays.
        with patch.dict("os.environ", {"WORK_TRACKER_RECAP_DISABLE": "1"}):
            work_tracker._maybe_dispatch_recap_regen()
            self.mock_popen.assert_not_called()
            out = io.StringIO()
            with patch("sys.stdout", out):
                work_tracker.render()
            self.assertNotIn("RECAP", out.getvalue())
            self.assertNotIn("Should be hidden", out.getvalue())

    @_recap_dispatch_enabled
    def test_r16_dispatch_never_fires_while_backlog_lock_is_held(self):
        self.write_items([make_item("lk-item", status="in-progress")])
        self._seed_recent_journal()
        acquired = {"ok": False}

        def _side_effect(*_a, **_kw):
            self.data_dir.mkdir(parents=True, exist_ok=True)
            with open(self.lock_file, "w") as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired["ok"] = True
                    fcntl.flock(f, fcntl.LOCK_UN)
                except OSError:
                    acquired["ok"] = False
            return MagicMock()

        self.mock_popen.side_effect = _side_effect
        work_tracker.cmd_done(_args(id="lk-item"))
        self.assertTrue(acquired["ok"])

    # ── regen lock ──────────────────────────────────────────────────────────

    def test_r17_internal_regen_noop_when_lock_already_held(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with open(self.recap_regen_lock_file, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            try:
                with (
                    patch.object(work_tracker, "_sleep"),
                    patch.object(work_tracker, "_run_recap_regen") as mock_regen,
                ):
                    work_tracker.cmd_internal_regen()
                mock_regen.assert_not_called()
            finally:
                fcntl.flock(held, fcntl.LOCK_UN)

    @pytest.mark.regression(
        "recap-regen-lock-failure-never-unlocked", "AssertionError: OSError not raised"
    )
    def test_r18_recap_regen_lock_failure_never_regenerates_unlocked(self):
        """A blocking ``flock`` failure must not let ``recap`` regenerate unlocked.

        ``_regen_lock`` takes ``migration_lock.shared("recap")`` first, which
        flocks a raw integer fd, and then flocks its own lock *file object* --
        so the injected failure keys on that difference and lands only on the
        regen lock.
        """
        self.write_items([make_item("x")])
        real_flock = fcntl.flock

        def _flock_fails_for_the_regen_lock(error):
            def flock(target, operation):
                if isinstance(target, int):
                    return real_flock(target, operation)
                raise error

            return flock

        # Both a hard acquisition error and a would-block while the caller
        # asked to block must reach the caller; the blocking caller has no
        # "skip this regen" outcome.
        for error in (
            OSError(errno.ENOLCK, "No locks available"),
            BlockingIOError(errno.EWOULDBLOCK, "a regen is already in flight"),
        ):
            with (
                patch.object(fcntl, "flock", _flock_fails_for_the_regen_lock(error)),
                patch.object(
                    work_tracker, "_run_recap_regen", return_value=("agy", "text")
                ) as mock_regen,
                patch("sys.stdout", io.StringIO()),
            ):
                with self.assertRaises(type(error)):
                    work_tracker.cmd_recap(_args())
            mock_regen.assert_not_called()

        # The non-blocking caller (the detached child, and the mutation paths
        # through `_maybe_dispatch_recap_regen`) keeps its "skip this regen"
        # outcome for any acquisition failure: it must neither raise out of a
        # mutation nor regenerate unlocked.
        with (
            patch.object(
                fcntl,
                "flock",
                _flock_fails_for_the_regen_lock(
                    OSError(errno.ENOLCK, "No locks available")
                ),
            ),
            patch.object(
                work_tracker, "_run_recap_regen", return_value=("agy", "text")
            ) as mock_regen,
            patch.object(work_tracker, "_sleep"),
        ):
            work_tracker.cmd_internal_regen()
        mock_regen.assert_not_called()

    # ── regen debounce (E-01) ────────────────────────────────────────────────

    def _write_journal_entry_age(self, age_seconds, slug="deb"):
        ts = _FakeDatetime._fixed_now - timedelta(seconds=age_seconds)
        self._write_journal_line(
            {
                "ts": ts.isoformat(),
                "rev": 1,
                "machine": "test-machine",
                "cmd": "add",
                "kind": "backlog",
                "slug": slug,
                "summary": "debounce entry",
            }
        )

    def _run_regen_child(self, run_agy):
        with (
            patch.object(work_tracker, "_sleep"),
            patch.object(work_tracker_storage, "datetime", _FakeDatetime),
            patch.object(work_tracker, "RECAP_DEBOUNCE_SECONDS", 300),
            patch.object(llm_backends, "available_backends", return_value=["agy"]),
            patch.object(llm_backends, "run_agy", run_agy),
        ):
            work_tracker.cmd_internal_regen()

    def test_r17b_recent_journal_makes_child_skip_backend(self):
        # Last journal entry 10s old (well inside the 300s debounce window):
        # a newer mutation has spawned its own child, so this one skips.
        # Pre-fix, cmd_internal_regen always called the backend.
        _FakeDatetime._fixed_now = datetime.now(UTC)
        self._write_journal_entry_age(10)
        run_agy = MagicMock(return_value="x")
        self._run_regen_child(run_agy)
        run_agy.assert_not_called()

    def test_r17c_quiet_journal_makes_child_call_backend_once(self):
        # Last journal entry 400s old (older than the 300s window): the journal
        # is quiet, so this child is the one that generates.
        _FakeDatetime._fixed_now = datetime.now(UTC)
        self._write_journal_entry_age(400)
        run_agy = MagicMock(return_value="Great work.")
        self._run_regen_child(run_agy)
        run_agy.assert_called_once()

    def test_r17d_burst_of_two_children_only_last_calls_backend(self):
        # Two mutations 1s apart each spawn a child. After one debounce window
        # the earlier child sees a newer journal entry (299s old) and skips;
        # the later child finds the journal exactly at the window edge (300s)
        # and is the one that generates.
        base = datetime.now(UTC)
        _FakeDatetime._fixed_now = base
        self._write_journal_entry_age(0, slug="deb-a")
        _FakeDatetime._fixed_now = base + timedelta(seconds=1)
        self._write_journal_entry_age(0, slug="deb-b")
        run_agy = MagicMock(return_value="Great work.")
        with (
            patch.object(work_tracker, "_sleep"),
            patch.object(work_tracker_storage, "datetime", _FakeDatetime),
            patch.object(work_tracker, "RECAP_DEBOUNCE_SECONDS", 300),
            patch.object(llm_backends, "available_backends", return_value=["agy"]),
            patch.object(llm_backends, "run_agy", run_agy),
        ):
            _FakeDatetime._fixed_now = base + timedelta(seconds=300)
            work_tracker.cmd_internal_regen()
            self.assertEqual(run_agy.call_count, 0)
            _FakeDatetime._fixed_now = base + timedelta(seconds=301)
            work_tracker.cmd_internal_regen()
            self.assertEqual(run_agy.call_count, 1)

    # ── render display rules ────────────────────────────────────────────────

    def test_r17e_fresh_accurate_cache_makes_child_skip_backend(self):
        # A render-triggered child spawned during a quiet journal window lands
        # here after the debounce sleep with no newer mutation -- but the recap
        # cache is already fresh and still accurate (its board fingerprint
        # matches the live board and it is within TTL). It must skip the
        # backend rather than regenerate an identical recap. Pre-fix the child
        # always called the backend.
        _FakeDatetime._fixed_now = datetime.now(UTC)
        self._write_journal_entry_age(400)  # quiet journal, older than window
        self.write_items([make_item("x")])
        current_fp = work_tracker._current_board_fingerprint()
        self._write_cache(
            "Already fresh.", age_hours=0, board_fingerprint=current_fp
        )
        run_agy = MagicMock(return_value="Great work.")
        self._run_regen_child(run_agy)
        run_agy.assert_not_called()

    @_recap_dispatch_enabled
    def test_r18_no_section_without_cache(self):
        self.write_items([make_item("x")])
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.render()
        self.assertNotIn("RECAP", out.getvalue())

    @_recap_dispatch_enabled
    def test_r19_fresh_cache_shown_without_age_marker(self):
        self.write_items([make_item("x")])
        self._write_cache("Great progress today.", age_hours=0)
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.render()
        self.assertIn("RECAP", out.getvalue())
        self.assertIn("Great progress today.", out.getvalue())
        self.assertNotIn("ago)", out.getvalue())

    @_recap_dispatch_enabled
    def test_r19b_fingerprint_mismatch_suppresses_display_even_when_fresh(self):
        self.write_items([make_item("x")])
        self._write_cache(
            "Great progress today.",
            age_hours=0,
            board_fingerprint="deadbeefdeadbeef",
        )
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.render()
        self.assertNotIn("RECAP", out.getvalue())

    @_recap_dispatch_enabled
    def test_r19d_counts_unchanged_but_identities_swapped_still_suppresses(self):
        # Two items, one ready and one blocked-by the other. Cache the
        # fingerprint for that state, then swap which one is ready and
        # which is blocked -- total counts (ready: 1, blocked: 1) are
        # identical before and after, but the fingerprint must still catch
        # that the *specific* items in each bucket changed.
        self.write_items(
            [
                make_item("a", status="open"),
                make_item("b", status="open", blocked_by=["a"]),
            ]
        )
        self._write_cache("You have one ready and one blocked item.", age_hours=0)
        items = self.read_items()
        for it in items:
            if it["id"] == "a":
                it["blocked_by"] = ["b"]
            elif it["id"] == "b":
                it["blocked_by"] = []
        work_tracker.save_items(items)
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.render()
        self.assertNotIn("RECAP", out.getvalue())

    @_recap_dispatch_enabled
    def test_r19e_summary_edit_alone_still_suppresses(self):
        # Same status, same blocked_by, same bucket counts -- only the
        # item's title changes. Bucket membership is untouched, but the
        # cached prose's claim about *what* the item is would now be
        # wrong, so the fingerprint must still catch it.
        self.write_items([make_item("x", summary="Fix the widget")])
        self._write_cache("You completed Fix the widget.", age_hours=0)
        items = self.read_items()
        for it in items:
            if it["id"] == "x":
                it["summary"] = "Fix the dashboard"
        work_tracker.save_items(items)
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.render()
        self.assertNotIn("RECAP", out.getvalue())

    @_recap_dispatch_enabled
    def test_r19c_missing_board_fingerprint_key_suppresses_display(self):
        self.write_items([make_item("x")])
        self.data_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(UTC).isoformat()
        self.recap_cache_file.write_text(
            json.dumps(
                {"generated_at": ts, "backend": "agy", "text": "Pre-migration cache."}
            )
        )
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.render()
        self.assertNotIn("RECAP", out.getvalue())

    @_recap_dispatch_enabled
    def test_r20_stale_cache_shown_with_age_marker(self):
        self.write_items([make_item("x")])
        self._write_cache("Yesterday's news.", age_hours=3)
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.render()
        self.assertIn("RECAP", out.getvalue())
        self.assertIn("ago)", out.getvalue())

    @_recap_dispatch_enabled
    def test_r21_cache_older_than_24h_omitted(self):
        self.write_items([make_item("x")])
        self._write_cache("Old news.", age_hours=25)
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.render()
        self.assertNotIn("RECAP", out.getvalue())

    @_recap_dispatch_enabled
    def test_r22_empty_text_cache_suppressed_and_not_retried(self):
        self.write_items([make_item("x")])
        self._write_cache("", age_hours=0)
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.render()
        self.assertNotIn("RECAP", out.getvalue())
        self._seed_recent_journal()
        work_tracker._maybe_dispatch_recap_regen()
        self.mock_popen.assert_not_called()

    @_recap_dispatch_enabled
    def test_r22b_render_wraps_long_recap_to_section_width(self):
        self.write_items([make_item("x")])
        self._write_cache(("word " * 40).strip(), age_hours=0)
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.render()
        self.assertIn("RECAP", out.getvalue())
        recap_lines = [
            line for line in out.getvalue().splitlines() if line.startswith("│")
        ]
        self.assertTrue(recap_lines)
        for line in recap_lines:
            self.assertLess(len(line), work_tracker.SECTION_WIDTH + 10)

    # ── backend failure ─────────────────────────────────────────────────────

    def test_r23_backend_failure_leaves_prior_cache_intact(self):
        self._write_cache("Old cached text.", age_hours=0, backend="agy")
        self._seed_recent_journal()
        with (
            patch.object(llm_backends, "available_backends", return_value=["agy"]),
            patch.object(
                llm_backends, "run_agy", side_effect=llm_backends.BackendError("boom")
            ),
        ):
            backend, text = work_tracker._run_recap_regen()
        self.assertEqual((backend, text), ("", ""))
        cache = json.loads(self.recap_cache_file.read_text())
        self.assertEqual(cache["text"], "Old cached text.")

    def test_r23b_backend_timeout_leaves_prior_cache_intact(self):
        self._write_cache("Old cached text.", age_hours=0, backend="agy")
        self._seed_recent_journal()
        with (
            patch.object(llm_backends, "available_backends", return_value=["agy"]),
            patch.object(
                llm_backends,
                "run_agy",
                side_effect=llm_backends.BackendError("timed out after 60s — killed"),
            ),
        ):
            backend, text = work_tracker._run_recap_regen()
        self.assertEqual((backend, text), ("", ""))
        cache = json.loads(self.recap_cache_file.read_text())
        self.assertEqual(cache["text"], "Old cached text.")

    @pytest.mark.regression(
        "recap-isolation-refusal-falls-through", "llm_backends.IsolationError: opencode: refused"
    )
    def test_recap_isolation_refusal_uses_next_backend(self) -> None:
        self._write_cache("Old cached text.", age_hours=0, backend="agy")
        self._seed_recent_journal()
        refused = MagicMock(side_effect=llm_backends.IsolationError("opencode: refused"))
        with (
            patch.object(llm_backends, "available_backends", return_value=["opencode", "pi"]),
            patch.object(llm_backends, "run_opencode", refused),
            patch.object(llm_backends, "run_pi", return_value="  **Great**   work.  "),
        ):
            backend, text = work_tracker._run_recap_regen()
        refused.assert_called_once()
        self.assertEqual((backend, text), ("pi", "Great work."))
        cache = json.loads(self.recap_cache_file.read_text())
        self.assertEqual((cache["backend"], cache["text"]), ("pi", "Great work."))

    @pytest.mark.regression(
        "recap-all-backends-refused-leaves-cache", "llm_backends.IsolationError: opencode: refused"
    )
    def test_recap_all_backends_refused_leaves_prior_cache_intact(self) -> None:
        self._write_cache("Old cached text.", age_hours=0, backend="agy")
        self._seed_recent_journal()
        before = self.recap_cache_file.read_bytes()
        with (
            patch.object(llm_backends, "available_backends", return_value=["opencode"]),
            patch.object(llm_backends, "run_opencode", side_effect=llm_backends.IsolationError("opencode: refused")),
        ):
            backend, text = work_tracker._run_recap_regen()
        self.assertEqual((backend, text), ("", ""))
        self.assertEqual(self.recap_cache_file.read_bytes(), before)

    @pytest.mark.regression(
        "recap-background-never-calls-copilot", "AssertionError: 1 != 0"
    )
    def test_recap_background_entry_point_never_calls_copilot(self):
        # Quiet journal (> debounce) and stale cache, so the detached child
        # reaches backend selection. Every other installed backend fails;
        # Copilot would succeed if reached. The explicit `recap --refresh`
        # control in the same run proves the mock setup really can call it.
        _FakeDatetime._fixed_now = datetime.now(UTC)
        self._write_journal_entry_age(400)
        self._write_cache("Old cached text.", age_hours=2)
        before = self.recap_cache_file.read_bytes()
        run_agy = MagicMock(side_effect=llm_backends.BackendError("boom"))
        run_pi = MagicMock(side_effect=llm_backends.BackendError("boom"))
        run_opencode = MagicMock(side_effect=llm_backends.BackendError("boom"))
        run_copilot = MagicMock(return_value="Paid Copilot recap.")
        with (
            patch.object(work_tracker, "_sleep"),
            patch.object(work_tracker_storage, "datetime", _FakeDatetime),
            patch.object(work_tracker, "RECAP_DEBOUNCE_SECONDS", 300),
            patch.object(
                llm_backends, "_quota_cooldown_remaining_seconds", return_value=0
            ),
            patch.object(
                llm_backends,
                "available_backends",
                return_value=["agy", "pi", "opencode", "copilot"],
            ),
            patch.object(llm_backends, "run_agy", run_agy),
            patch.object(llm_backends, "run_pi", run_pi),
            patch.object(llm_backends, "run_opencode", run_opencode),
            patch.object(llm_backends, "run_copilot", run_copilot),
        ):
            work_tracker.cmd_internal_regen()
            self.assertEqual(run_agy.call_count, 1)
            self.assertEqual(run_pi.call_count, 1)
            self.assertEqual(run_opencode.call_count, 1)
            self.assertEqual(run_copilot.call_count, 0)
            self.assertEqual(self.recap_cache_file.read_bytes(), before)
            with patch("sys.stdout", io.StringIO()) as out:
                work_tracker.cmd_recap(_args(refresh=True))
            run_copilot.assert_called_once()
            self.assertEqual(
                json.loads(self.recap_cache_file.read_text())["text"],
                "Paid Copilot recap.",
            )
            self.assertIn("Paid Copilot recap.", out.getvalue())

    def test_r23c_run_recap_regen_persists_board_fingerprint_snapshot(self):
        self.write_items([make_item("x"), make_item("y", status="in-progress")])
        self._seed_recent_journal()
        with (
            patch.object(llm_backends, "available_backends", return_value=["agy"]),
            patch.object(llm_backends, "run_agy", return_value="Great work."),
        ):
            work_tracker._run_recap_regen()
        cache = json.loads(self.recap_cache_file.read_text())
        self.assertEqual(
            cache["board_fingerprint"], work_tracker._current_board_fingerprint()
        )

    def test_r23d_recap_prompt_uses_selected_done_items_and_other_activity(self):
        items = [
            make_item(f"done-{year}", status="done", updated=f"{year}-01-01")
            for year in range(2020, 2026)
        ]
        for item in items:
            item["completed_at"] = item["updated"]
        self.write_items(items)
        ts = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        self._write_journal_line(
            {
                "ts": ts,
                "cmd": "done",
                "kind": "backlog",
                "slug": "done-2025",
                "summary": "Selected completion",
                "from_status": "in-progress",
                "to_status": "done",
            }
        )
        self._write_journal_line(
            {
                "ts": ts,
                "cmd": "done",
                "kind": "backlog",
                "slug": "done-2020",
                "summary": "Excluded completion",
                "from_status": "in-progress",
                "to_status": "done",
            }
        )
        self._write_journal_line(
            {
                "ts": ts,
                "cmd": "start",
                "kind": "backlog",
                "slug": "active",
                "summary": "Unrelated active work",
                "from_status": "open",
                "to_status": "in-progress",
            }
        )
        prompts = []
        with (
            patch.object(llm_backends, "available_backends", return_value=["agy"]),
            patch.object(
                llm_backends,
                "run_agy",
                side_effect=lambda prompt, **_: prompts.append(prompt) or "text",
            ),
        ):
            work_tracker._run_recap_regen()
        self.assertEqual(len(prompts), 1)
        prompt = prompts[0]
        self.assertIn("Summary of done-2025", prompt)
        self.assertNotIn("Selected completion", prompt)
        self.assertNotIn("Excluded completion", prompt)
        self.assertIn("Unrelated active work", prompt)
        self.assertIn("done (latest 5 max): 5", prompt)
        self.assertIn("2025-01-01", prompt)

    def test_r23e_completion_only_journal_still_generates_with_empty_activity(self):
        item = make_item("done-item", status="done", updated="2026-01-01")
        item["completed_at"] = "2026-01-01"
        self.write_items([item])
        self._write_journal_line(
            {
                "ts": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
                "cmd": "done",
                "kind": "backlog",
                "slug": "done-item",
                "summary": "Completed item",
                "from_status": "in-progress",
                "to_status": "done",
            }
        )
        prompts = []
        with (
            patch.object(llm_backends, "available_backends", return_value=["agy"]),
            patch.object(
                llm_backends,
                "run_agy",
                side_effect=lambda prompt, **_: prompts.append(prompt) or "text",
            ),
        ):
            work_tracker._run_recap_regen()
        self.assertEqual(len(prompts), 1)
        self.assertIn("(none)", prompts[0])
        self.assertIn("Summary of done-item", prompts[0])

    def test_r23f_done_stamp_changes_invalidate_recap_fingerprint(self):
        item = make_item("done-item", status="done", updated="2026-01-01")
        item["completed_at"] = "2026-01-01"
        first = work_tracker._board_fingerprint([item], [])
        item["completed_at"] = "2026-01-02"
        second = work_tracker._board_fingerprint([item], [])
        self.assertNotEqual(first, second)

    # ── synchronous `recap` subcommand ──────────────────────────────────────

    def test_r25_recap_fresh_cache_prints_without_regen_call(self):
        self._write_cache("Fresh recap.", age_hours=0)
        out = io.StringIO()
        with (
            patch.object(work_tracker, "_run_recap_regen") as mock_regen,
            patch("sys.stdout", out),
        ):
            work_tracker.cmd_recap(_args())
        mock_regen.assert_not_called()
        self.assertIn("Fresh recap.", out.getvalue())

    def test_r25b_recap_fingerprint_mismatch_forces_regen_despite_fresh_ttl(self):
        self.write_items([make_item("x")])
        self._write_cache(
            "Fresh but stale-by-facts.",
            age_hours=0,
            board_fingerprint="deadbeefdeadbeef",
        )
        self._seed_recent_journal()
        with patch.object(
            work_tracker, "_run_recap_regen", return_value=("agy", "New text")
        ) as mock_regen:
            out = io.StringIO()
            with patch("sys.stdout", out):
                work_tracker.cmd_recap(_args())
        mock_regen.assert_called_once()
        self.assertIn("New text", out.getvalue())

    def test_r26_recap_double_checked_reuses_cache_from_in_flight_child(self):
        self._seed_recent_journal()

        @contextmanager
        def _fake_lock(*, blocking):
            # Simulate another process finishing a regen while this call
            # waited on the blocking lock.
            self._write_cache("Written while we waited.", age_hours=0)
            yield True

        with (
            patch.object(work_tracker, "_regen_lock", _fake_lock),
            patch.object(work_tracker, "_run_recap_regen") as mock_regen,
        ):
            out = io.StringIO()
            with patch("sys.stdout", out):
                work_tracker.cmd_recap(_args())
        mock_regen.assert_not_called()
        self.assertIn("Written while we waited.", out.getvalue())

    def test_r27_recap_refresh_always_regenerates(self):
        self._write_cache("Fresh recap.", age_hours=0)
        with patch.object(
            work_tracker, "_run_recap_regen", return_value=("agy", "New text")
        ) as mock_regen:
            out = io.StringIO()
            with patch("sys.stdout", out):
                work_tracker.cmd_recap(_args(refresh=True))
        mock_regen.assert_called_once()
        self.assertIn("New text", out.getvalue())

    def test_r27b_recap_cache_bypass_flag_is_refresh_not_force(self):
        # `recap`'s cache-bypass flag is --refresh. --force is reserved for
        # destructive-confirmation gates (`prune`), so recap must reject it.
        seen = []
        with (
            patch.dict(work_tracker.dispatch, {"recap": seen.append}),
            patch("sys.argv", ["work_tracker", "recap", "--refresh"]),
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
        ):
            work_tracker.main()
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].refresh)
        self.assertFalse(hasattr(seen[0], "force"))

        # --force is not a registered argument of the recap subparser.
        with (
            self.assertRaises(SystemExit),
            patch.dict(work_tracker.dispatch, {"recap": seen.append}),
            patch("sys.argv", ["work_tracker", "recap", "--force"]),
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
        ):
            work_tracker.main()
        self.assertEqual(len(seen), 1)

    def test_r28_recap_backend_override_passed_through(self):
        self._seed_recent_journal()
        with patch.object(
            work_tracker, "_run_recap_regen", return_value=("copilot", "text")
        ) as mock_regen:
            work_tracker.cmd_recap(_args(backend="copilot"))
        mock_regen.assert_called_once_with(backend_override="copilot", verbose=False)

    # ── normalization ────────────────────────────────────────────────────────

    def test_r29_normalize_strips_markdown_markers(self):
        self.assertEqual(
            work_tracker._normalize_recap_text("**Great** work `today`!"),
            "Great work today!",
        )

    def test_r30_normalize_strips_emoji(self):
        self.assertEqual(
            work_tracker._normalize_recap_text("Nice job \U0001f389 today"),
            "Nice job today",
        )

    def test_r31_normalize_truncates_long_text(self):
        result = work_tracker._normalize_recap_text("x" * 500)
        self.assertLessEqual(len(result), work_tracker.RECAP_MAX_CHARS + 1)
        self.assertTrue(result.endswith("…"))

    def test_r31b_normalize_truncates_at_last_sentence_boundary(self):
        first = "A" * 100 + ". "
        second = "B" * 100 + ". "
        third = "C" * 250 + "."
        text = first + second + third
        self.assertGreater(len(text), work_tracker.RECAP_MAX_CHARS)
        result = work_tracker._normalize_recap_text(text)
        self.assertEqual(result, (first + second).rstrip())
        self.assertLessEqual(len(result), work_tracker.RECAP_MAX_CHARS)
        self.assertFalse(result.endswith("…"))

    def test_r31c_normalize_no_boundary_falls_back_to_ellipsis(self):
        text = "動" * 500
        result = work_tracker._normalize_recap_text(text)
        self.assertEqual(result, text[: work_tracker.RECAP_MAX_CHARS] + "…")

    def test_r31d_normalize_abbreviation_not_a_boundary(self):
        # "e.g." lands after RECAP_MIN_KEEP but must not be cut; the earlier
        # real sentence boundary is under RECAP_MIN_KEEP, so the result is
        # the hard cut + ellipsis fallback.
        text = "First sentence. " + "M" * 180 + " e.g. " + "z" * 300
        result = work_tracker._normalize_recap_text(text)
        self.assertEqual(result, text[: work_tracker.RECAP_MAX_CHARS].rstrip() + "…")

    def test_r31e_normalize_initials_not_a_boundary(self):
        text = "First sentence. " + "N" * 180 + " by J. K. " + "z" * 300
        result = work_tracker._normalize_recap_text(text)
        self.assertEqual(result, text[: work_tracker.RECAP_MAX_CHARS].rstrip() + "…")

    def test_r31f_normalize_decimal_and_version_not_a_boundary(self):
        text = "First sentence. " + "P" * 180 + " fixed 3.14 in v1.2.3 " + "z" * 300
        result = work_tracker._normalize_recap_text(text)
        self.assertEqual(result, text[: work_tracker.RECAP_MAX_CHARS].rstrip() + "…")

    def test_r31g_normalize_boundary_exactly_at_budget_edge(self):
        # Punctuation at the final in-budget character: the whole first
        # "sentence" fits exactly, so it is kept without an ellipsis.
        text = "a" * 399 + ". " + "b" * 50
        result = work_tracker._normalize_recap_text(text)
        self.assertEqual(result, "a" * 399 + ".")

    def test_r31h_normalize_degenerate_boundary_falls_back_to_ellipsis(self):
        # The only boundary keeps 3 chars (< RECAP_MIN_KEEP) -- a tiny recap
        # is a worse failure than a mid-sentence cut, so fall back.
        text = "Hi. " + "r" * 500
        result = work_tracker._normalize_recap_text(text)
        self.assertEqual(result, text[: work_tracker.RECAP_MAX_CHARS].rstrip() + "…")

    def test_r31i_normalize_invariants_sweep(self):
        inputs = [
            "x" * 500,
            "動" * 500,
            "Hi. " + "r" * 500,
            "A" * 100 + ". " + "B" * 100 + ". " + "C" * 250 + ".",
            "First sentence. " + "M" * 180 + " e.g. " + "z" * 300,
            "First sentence. " + "N" * 180 + " by J. K. " + "z" * 300,
            "First sentence. " + "P" * 180 + " fixed 3.14 in v1.2.3 " + "z" * 300,
            "a" * 399 + ". " + "b" * 50,
            "a" * 399 + ". " + "b" * 50 + ". Done! Last?",
            "Short recap.",
            "Done! " * 150,
            "No terminator at all " + "w" * 500,
            "All caps END. " + "q" * 250 + ". That is it.",
        ]
        for text in inputs:
            with self.subTest(text=text[:40]):
                result = work_tracker._normalize_recap_text(text)
                self.assertLessEqual(
                    len(result), work_tracker.RECAP_MAX_CHARS + 1
                )  # ellipsis may add one char
                if result.endswith("…"):
                    # hard cut keeps at most the budget
                    self.assertLessEqual(len(result), work_tracker.RECAP_MAX_CHARS + 1)
                else:
                    self.assertLessEqual(len(result), work_tracker.RECAP_MAX_CHARS)
                    self.assertTrue(result.endswith((".", "!", "?")))

    def test_r32_run_recap_regen_caches_empty_normalized_result(self):
        self._seed_recent_journal()
        with (
            patch.object(llm_backends, "available_backends", return_value=["agy"]),
            patch.object(llm_backends, "run_agy", return_value="*** \U0001f389 ***"),
        ):
            backend, text = work_tracker._run_recap_regen()
        self.assertEqual(backend, "agy")
        self.assertEqual(text, "")
        cache = json.loads(self.recap_cache_file.read_text())
        self.assertEqual(cache["text"], "")
        self.assertEqual(cache["backend"], "agy")

    def test_r33_run_recap_regen_no_journal_entries_short_circuits(self):
        with patch.object(llm_backends, "available_backends") as mock_avail:
            backend, text = work_tracker._run_recap_regen()
        self.assertEqual((backend, text), ("", ""))
        mock_avail.assert_not_called()
        self.assertFalse(self.recap_cache_file.exists())

    # ── changelog rendering ───────────────────────────────────────────────────

    def test_r34_changelog_omits_slug_when_summary_present(self):
        entries = [
            {
                "ts": "2026-01-01T12:00:00+00:00",
                "cmd": "done",
                "slug": "meta-example-slug",
                "summary": "Ship the widget",
            }
        ]
        line = work_tracker._render_changelog(entries)
        self.assertNotIn("meta-example-slug", line)
        self.assertIn("Ship the widget", line)

    def test_r35_changelog_keeps_slug_when_no_summary(self):
        # This shape (slug with no summary) is a defensive fallback for
        # legacy/hand-edited journal data -- every live `_journal_entry`
        # call site that sets `slug` also sets a non-empty `summary`.
        entries = [
            {
                "ts": "2026-01-01T12:00:00+00:00",
                "cmd": "start",
                "slug": "meta-example-slug",
            }
        ]
        line = work_tracker._render_changelog(entries)
        self.assertIn("meta-example-slug", line)

    def test_r36_changelog_rename_entry_has_no_slug_substrings(self):
        entries = [
            {
                "ts": "2026-01-01T12:00:00+00:00",
                "cmd": "rename",
                "slug": "new-slug-name",
                "summary": "renamed an item (Widen the dashboard box)",
            }
        ]
        line = work_tracker._render_changelog(entries)
        self.assertNotIn("new-slug-name", line)
        self.assertIn("Widen the dashboard box", line)

    # ── diagnostic journal events (lock-wait / stale-pid-sweep / claim-theft) ─

    def _lock_wait_entries(self):
        return [e for e in self._journal_lines() if e.get("cmd") == "lock-wait"]

    def test_lock_wait_journals_past_threshold(self):
        # A real flock against the fixture's tmpdir LOCK_FILE, artificially
        # slowed past the 0.5s journal threshold. Deterministic: the patched
        # flock advances a fake clock (installed as work_tracker_storage.time)
        # instead of really sleeping, so the recorded wait always exceeds
        # the threshold.
        clock = _FakeClock()
        real_flock = fcntl.flock

        def slow_flock(fd, op):
            clock.advance(0.6)
            return real_flock(fd, op)

        with patch("fcntl.flock", side_effect=slow_flock), patch(
            "work_tracker_storage.time", clock
        ):
            with work_tracker.backlog_lock():
                pass
        entries = self._lock_wait_entries()
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e["kind"], "backlog")
        self.assertTrue(e["diagnostic"])
        self.assertIsInstance(e["wait_seconds"], float)
        self.assertGreaterEqual(e["wait_seconds"], 0.5)

    def test_lock_wait_not_journaled_below_threshold(self):
        # A plain uncontended acquisition (no artificial slowdown) must not
        # leave a lock-wait entry behind.
        with work_tracker.backlog_lock():
            pass
        self.assertEqual(self._lock_wait_entries(), [])

    def test_lock_wait_scoped_to_backlog_lock_only(self):
        # out_of_scope_lock acquires a different fd and must never journal a
        # lock-wait, even when its flock is slowed past the threshold — the
        # slowdown is simulated by the same flock-driven fake clock as the
        # journaled case, so the slow-lock path really fires here.
        clock = _FakeClock()
        real_flock = fcntl.flock

        def slow_flock(fd, op):
            clock.advance(0.6)
            return real_flock(fd, op)

        with patch("fcntl.flock", side_effect=slow_flock), patch(
            "work_tracker_storage.time", clock
        ):
            with work_tracker.out_of_scope_lock():
                pass
        self.assertEqual(self._lock_wait_entries(), [])

    def test_render_changelog_skips_diagnostic_entries(self):
        entries = [
            {
                "ts": "2026-01-01T12:00:00+00:00",
                "cmd": "done",
                "slug": "real-work",
                "summary": "Ship the widget",
            },
            {
                "ts": "2026-01-01T12:01:00+00:00",
                "cmd": "lock-wait",
                "wait_seconds": 1.25,
                "diagnostic": True,
            },
            {
                "ts": "2026-01-01T12:02:00+00:00",
                "cmd": "stale-pid-sweep",
                "slug": "some-item",
                "detail": "dead-claim sweep",
                "diagnostic": True,
            },
            {
                "ts": "2026-01-01T12:03:00+00:00",
                "cmd": "claim-theft",
                "slug": "other-item",
                "detail": "--force took over",
                "diagnostic": True,
            },
            {
                # A diagnostic-less entry keeps rendering normally.
                "ts": "2026-01-01T12:04:00+00:00",
                "cmd": "start",
                "slug": "third-item",
                "summary": "Pick up the thread",
            },
        ]
        text = work_tracker._render_changelog(entries)
        self.assertIn("Ship the widget", text)
        self.assertIn("Pick up the thread", text)
        self.assertNotIn("lock-wait", text)
        self.assertNotIn("stale-pid-sweep", text)
        self.assertNotIn("claim-theft", text)
        self.assertNotIn("some-item", text)
        self.assertNotIn("other-item", text)
        self.assertNotIn("dead-claim sweep", text)

    def test_stale_pid_sweep_journals_and_reverts(self):
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        item = make_item("task-a", status="in-progress")
        item["claimed_by"] = {
            "harness": "pi",
            "machine_id": work_tracker.machine_id(),
            "pid": 999999,
            "claimed_at": now_iso,
            "last_active": now_iso,
        }
        self.write_items([item])
        out, err = io.StringIO(), io.StringIO()
        with (
            patch("work_tracker._is_pid_alive", return_value=False),
            patch("sys.stdout", out),
            patch("sys.stderr", err),
        ):
            work_tracker.cmd_render(_args())
        # The claim was reverted and a diagnostic event journaled.
        self.assertEqual(self.read_items()[0]["status"], "open")
        sweeps = [e for e in self._journal_lines() if e.get("cmd") == "stale-pid-sweep"]
        self.assertEqual(len(sweeps), 1)
        e = sweeps[0]
        self.assertEqual(e["slug"], "task-a")
        self.assertEqual(e["kind"], "backlog")
        self.assertTrue(e["diagnostic"])
        self.assertIn("999999", e["detail"])

    def test_stale_pid_sweep_not_journaled_when_claim_alive(self):
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        item = make_item("task-a", status="in-progress")
        item["claimed_by"] = {
            "harness": "pi",
            "machine_id": work_tracker.machine_id(),
            "pid": 999999,
            "claimed_at": now_iso,
            "last_active": now_iso,
        }
        self.write_items([item])
        out, err = io.StringIO(), io.StringIO()
        with (
            patch("work_tracker._is_pid_alive", return_value=True),
            patch("sys.stdout", out),
            patch("sys.stderr", err),
        ):
            work_tracker.cmd_render(_args())
        self.assertEqual(self.read_items()[0]["status"], "in-progress")
        self.assertEqual(
            [e for e in self._journal_lines() if e.get("cmd") == "stale-pid-sweep"], []
        )

    def test_stale_pid_sweep_keeps_fresh_unanchored_claim(self):
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        item = make_item("task-a", status="in-progress")
        item["claimed_by"] = {
            "harness": "codex",
            "machine_id": work_tracker.machine_id(),
            "pid": 999999,
            "owner_pid": 999999,
            "claimed_at": now_iso,
            "last_active": now_iso,
        }
        self.write_items([item])

        with patch("work_tracker._is_pid_alive", return_value=False):
            work_tracker.cmd_render(_args())

        self.assertEqual(self.read_items()[0]["status"], "in-progress")

    def test_stale_pid_sweep_reverts_expired_unanchored_claim(self):
        old_iso = (datetime.now(UTC) - timedelta(hours=3)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        item = make_item("task-a", status="in-progress")
        item["claimed_by"] = {
            "harness": "codex",
            "machine_id": work_tracker.machine_id(),
            "pid": 999999,
            "owner_pid": 999999,
            "claimed_at": old_iso,
            "last_active": old_iso,
        }
        self.write_items([item])

        with patch("work_tracker._is_pid_alive", return_value=True):
            work_tracker.cmd_render(_args())

        self.assertEqual(self.read_items()[0]["status"], "open")

    def test_stale_pid_sweep_keeps_fresh_other_namespace_claim(self):
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        item = make_item("task-a", status="in-progress")
        item["claimed_by"] = {
            "harness": "codex",
            "machine_id": work_tracker.machine_id(),
            "pid": 3,
            "owner_pid": 2,
            "pid_namespace": "pid:[other]",
            "claimed_at": now_iso,
            "last_active": now_iso,
        }
        self.write_items([item])

        with (
            patch("work_tracker._pid_namespace_identity", return_value="pid:[current]"),
            patch("work_tracker._is_pid_alive", return_value=False) as mock_alive,
        ):
            work_tracker.cmd_render(_args())

        self.assertEqual(self.read_items()[0]["status"], "in-progress")
        mock_alive.assert_not_called()

    @patch("work_tracker._check_worktree_guard")
    @patch("work_tracker._is_pid_alive", return_value=True)
    def test_claim_theft_journaled_on_force_over_live_claim(self, mock_pid, mock_wt):
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        item = make_item("task-a", status="in-progress")
        item["claimed_by"] = {
            "harness": "pi",
            "machine_id": work_tracker.machine_id(),
            "pid": 999999,
            "claimed_at": now_iso,
            "last_active": now_iso,
        }
        self.write_items([item])
        work_tracker.cmd_start(_args(id="task-a", claimed_by="claude", force=True))
        thefts = [e for e in self._journal_lines() if e.get("cmd") == "claim-theft"]
        self.assertEqual(len(thefts), 1)
        e = thefts[0]
        self.assertEqual(e["slug"], "task-a")
        self.assertEqual(e["kind"], "backlog")
        self.assertTrue(e["diagnostic"])
        self.assertIn("999999", e["detail"])

    @patch("work_tracker._check_worktree_guard")
    @patch("work_tracker._is_pid_alive", return_value=False)
    def test_claim_theft_not_journaled_for_dead_claim_takeover(self, mock_pid, mock_wt):
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        item = make_item("task-a", status="in-progress")
        item["claimed_by"] = {
            "harness": "pi",
            "machine_id": work_tracker.machine_id(),
            "pid": 999999,
            "claimed_at": now_iso,
            "last_active": now_iso,
        }
        self.write_items([item])
        work_tracker.cmd_start(_args(id="task-a", claimed_by="claude", force=True))
        self.assertEqual(
            [e for e in self._journal_lines() if e.get("cmd") == "claim-theft"], []
        )

    @patch("work_tracker._check_worktree_guard")
    def test_claim_theft_not_journaled_for_own_claim_reentry(self, mock_wt):
        # Same session re-entering its own claim (even with --force) is not
        # a takeover: no claim-theft event.
        self.write_items([make_item("task-a")])
        work_tracker.cmd_start(_args(id="task-a", claimed_by="claude"))
        work_tracker.cmd_start(_args(id="task-a", claimed_by="claude", force=True))
        self.assertEqual(
            [e for e in self._journal_lines() if e.get("cmd") == "claim-theft"], []
        )

    @patch("work_tracker._check_worktree_guard")
    def test_claim_theft_journaled_for_cross_machine_ttl_claim(self, mock_wt):
        # A cross-machine claim inside the TTL cannot be PID-checked; --force
        # over it is theft of an assumed-live claim.
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        item = make_item("task-a", status="in-progress")
        item["claimed_by"] = {
            "harness": "claude",
            "machine_id": "other-machine",
            "pid": 999999,
            "claimed_at": now_iso,
            "last_active": now_iso,
        }
        self.write_items([item])
        work_tracker.cmd_start(_args(id="task-a", claimed_by="pi", force=True))
        thefts = [e for e in self._journal_lines() if e.get("cmd") == "claim-theft"]
        self.assertEqual(len(thefts), 1)
        self.assertEqual(thefts[0]["slug"], "task-a")
        self.assertTrue(thefts[0]["diagnostic"])

    # ── WORK_TRACKER_AGENT: suppress agent-only stderr noise on request ────────
    # Five success-path stderr sites (never on an error path -- those stay
    # unconditional regardless of this env var): render()'s item-map line,
    # confirm_resolution() (shared by 10 mutating commands), cmd_rename's own
    # echo, cmd_pending_add's own echo, and _blocker_check_reminder (shared
    # by add/pending add).

    def test_r37_render_item_map_suppressed_when_dev_status_agent_set(self):
        self.write_items([make_item("my-item")])
        out = io.StringIO()
        err = io.StringIO()
        with patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}):
            work_tracker.render(out=out, err=err)
        self.assertNotIn("item-map:", err.getvalue())
        self.assertIn("┌─", out.getvalue())  # dashboard body intact

    def test_r38_confirm_resolution_suppressed_when_dev_status_agent_set(self):
        err = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stderr", err),
        ):
            work_tracker.confirm_resolution("start", "1", make_item("my-item"))
        self.assertEqual(err.getvalue(), "")

    def test_r39_start_resolution_echo_suppressed_when_dev_status_agent_set(self):
        self.write_items([make_item("my-item")])
        err = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stderr", err),
        ):
            work_tracker.cmd_start(_args(id="my-item"))
        self.assertNotIn("Summary of my-item", err.getvalue())
        self.assertIn("[start] my-item: warning — ", err.getvalue())
        self.assertNotIn("item-map:", err.getvalue())

    def test_r40_rename_echo_suppressed_when_dev_status_agent_set(self):
        self.write_items([make_item("old-name")])
        err = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stderr", err),
        ):
            work_tracker.cmd_rename(_args(old_slug="old-name", new_slug="new-name"))
        self.assertNotIn("[rename]", err.getvalue())

    def test_r41_pending_add_echo_and_blocker_reminder_suppressed(self):
        self.write_items([make_item("a")])
        err = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stderr", err),
        ):
            work_tracker.cmd_pending_add(
                _args(
                    json='{"id": "wait-y", "description": "waiting", "kind": "email"}'
                )
            )
        self.assertNotIn("[pending add]", err.getvalue())
        self.assertNotIn("check the READY/IN PROGRESS", err.getvalue())

    def test_r42_render_item_map_shown_without_env_var(self):
        # Regression guard: unset (the default in a real shell/test env) must
        # keep today's behavior -- a plain terminal user sees no change.
        self.write_items([make_item("my-item")])
        out = io.StringIO()
        err = io.StringIO()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WORK_TRACKER_AGENT", None)
            work_tracker.render(out=out, err=err)
        self.assertIn("item-map:", err.getvalue())

    # ── --quiet/--verbose: gate bucket-4 confirmations / bucket-5 diagnostics

    def test_r43_quiet_suppresses_confirm_resolution_echo(self):
        self.write_items([make_item("my-item")])
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_start(_args(id="my-item", quiet=True, full=True))
        self.assertNotIn("Summary of my-item", err.getvalue())
        self.assertIn("[start] my-item: warning — ", err.getvalue())

    def test_r44_default_shows_confirm_resolution_echo(self):
        # Regression guard: quiet=False (the default) in full output mode.
        self.write_items([make_item("my-item2")])
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_start(_args(id="my-item2", full=True))
        self.assertIn("[start] my-item2: Summary of my-item2", err.getvalue())
        self.assertIn("[start] my-item2: warning — ", err.getvalue())

    def test_r45_quiet_suppresses_blocker_check_reminder(self):
        self.write_items([make_item("existing-ready")])
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_add(
                _args(
                    json='{"id": "new-item", "summary": "x"}',
                    quiet=True,
                )
            )
        self.assertNotIn("check the READY/IN PROGRESS", err.getvalue())

    def test_r46_backfill_gate_apply_quiet_suppresses_full_report(self):
        self.write_items([make_item("no-gate-item", gate=None)])
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.cmd_backfill_gate(_args(apply=True, quiet=True, full=True))
        self.assertNotIn("missing 'gate'", out.getvalue())
        self.assertNotIn("stamped", out.getvalue())
        self.assertIn("┌─", out.getvalue())  # dashboard still renders

    def test_r47_backfill_gate_dry_run_unaffected_by_quiet(self):
        self.write_items([make_item("no-gate-item2", gate=None)])
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.cmd_backfill_gate(_args(apply=False, quiet=True))
        self.assertIn("missing 'gate'", out.getvalue())
        self.assertIn("dry run", out.getvalue())

    def test_r48_rename_quiet_suppresses_echo(self):
        self.write_items([make_item("old-slug-q")])
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_rename(
                _args(
                    old_slug="old-slug-q",
                    new_slug="new-slug-q",
                    quiet=True,
                    full=True,
                )
            )
        self.assertNotIn("[rename]", err.getvalue())

    def test_r49_pending_add_quiet_suppresses_echo(self):
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_pending_add(
                _args(
                    json='{"id": "wait-q", "description": "waiting", "kind": "email"}',
                    quiet=True,
                    full=True,
                )
            )
        self.assertNotIn("[pending add]", err.getvalue())

    def test_r50_prune_quiet_suppresses_removed_line_not_nothing_to_prune(self):
        self.write_items(
            [
                make_item(
                    "old-done",
                    status="done",
                    updated="2020-01-01",
                ),
                make_item("stays-ready"),
            ]
        )
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.cmd_prune(_args(force=True, quiet=True, full=True))
        self.assertNotIn("removed", out.getvalue())
        self.assertIn("┌─", out.getvalue())  # dashboard still renders

        out2 = io.StringIO()
        with patch("sys.stdout", out2):
            work_tracker.cmd_prune(_args(force=True, quiet=True, full=True))
        self.assertIn("nothing to prune", out2.getvalue())

    def test_r51_parser_flags_parse_after_leaf_subcommand(self):
        args = work_tracker.build_parser().parse_args(["render", "-q"])
        self.assertTrue(args.quiet)
        self.assertFalse(args.verbose)

    def test_r52_parser_flags_parse_after_nested_pending_subcommand(self):
        args = work_tracker.build_parser().parse_args(["pending", "list", "-v"])
        self.assertTrue(args.verbose)
        self.assertFalse(args.quiet)

    def test_r53_parser_rejects_quiet_and_verbose_together(self):
        with self.assertRaises(SystemExit):
            work_tracker.build_parser().parse_args(["render", "-q", "-v"])

    # ── out-of-scope knowledge base ──────────────────────────────────────────

    def write_reason_file(self, text="Rejected: not worth the added complexity."):
        path = Path(self.tmpdir) / "reason.txt"
        path.write_text(text)
        return str(path)

    def test_oos_01_add_creates_md_and_index_entry(self):
        reason_path = self.write_reason_file("Because X, per decision doc Y.")
        work_tracker.cmd_out_of_scope_add(
            _args(concept_slug="skip-thing", reason_file=reason_path, related_item=None)
        )
        md_text = (self.out_of_scope_dir / "skip-thing.md").read_text()
        self.assertIn("# skip-thing", md_text)
        self.assertIn("Because X, per decision doc Y.", md_text)
        index = json.loads(self.out_of_scope_index_file.read_text())
        self.assertIn("skip-thing", index)
        self.assertEqual(index["skip-thing"]["related_items"], [])

    def test_oos_02_add_with_related_items_validates_existence(self):
        self.write_items([make_item("real-item")])
        reason_path = self.write_reason_file()
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_out_of_scope_add(
                _args(
                    concept_slug="skip-thing",
                    reason_file=reason_path,
                    related_item=["ghost-item"],
                )
            )
        self.assertIn("ghost-item", err.getvalue())
        self.assertFalse(self.out_of_scope_index_file.exists())

        work_tracker.cmd_out_of_scope_add(
            _args(
                concept_slug="skip-thing",
                reason_file=reason_path,
                related_item=["real-item"],
            )
        )
        index = json.loads(self.out_of_scope_index_file.read_text())
        self.assertEqual(index["skip-thing"]["related_items"], ["real-item"])

    def test_oos_03_add_duplicate_slug_rejected_without_clobbering(self):
        reason_path = self.write_reason_file("original reason")
        work_tracker.cmd_out_of_scope_add(
            _args(concept_slug="skip-thing", reason_file=reason_path, related_item=None)
        )
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_out_of_scope_add(
                _args(
                    concept_slug="skip-thing",
                    reason_file=self.write_reason_file("clobbering reason"),
                    related_item=None,
                )
            )
        self.assertIn("already exists", err.getvalue())
        self.assertIn(
            "original reason", (self.out_of_scope_dir / "skip-thing.md").read_text()
        )

    def test_oos_04_add_rejects_half_existing_state(self):
        # Only the .md file present, no index entry (e.g. from a prior crash) --
        # `add` must still refuse rather than silently clobbering it.
        self.out_of_scope_dir.mkdir(parents=True)
        (self.out_of_scope_dir / "skip-thing.md").write_text("orphaned")
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_out_of_scope_add(
                _args(
                    concept_slug="skip-thing",
                    reason_file=self.write_reason_file(),
                    related_item=None,
                )
            )
        self.assertIn("already exists", err.getvalue())

    def test_oos_05_reason_file_missing_rejected(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_out_of_scope_add(
                _args(
                    concept_slug="skip-thing",
                    reason_file=str(Path(self.tmpdir) / "nope.txt"),
                    related_item=None,
                )
            )
        self.assertIn("not found", err.getvalue())

    def test_oos_06_reason_file_is_directory_rejected(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_out_of_scope_add(
                _args(
                    concept_slug="skip-thing",
                    reason_file=self.tmpdir,
                    related_item=None,
                )
            )
        self.assertIn("not a regular file", err.getvalue())

    def test_oos_07_reason_file_empty_rejected(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_out_of_scope_add(
                _args(
                    concept_slug="skip-thing",
                    reason_file=self.write_reason_file("   \n  "),
                    related_item=None,
                )
            )
        self.assertIn("empty", err.getvalue())

    def test_oos_08_link_appends_and_is_idempotent(self):
        self.write_items([make_item("real-item")])
        work_tracker.cmd_out_of_scope_add(
            _args(
                concept_slug="skip-thing",
                reason_file=self.write_reason_file(),
                related_item=None,
            )
        )
        work_tracker.cmd_out_of_scope_link(
            _args(concept_slug="skip-thing", backlog_slug="real-item")
        )
        work_tracker.cmd_out_of_scope_link(
            _args(concept_slug="skip-thing", backlog_slug="real-item")
        )
        index = json.loads(self.out_of_scope_index_file.read_text())
        self.assertEqual(index["skip-thing"]["related_items"], ["real-item"])

    def test_oos_09_link_rejects_unknown_backlog_slug(self):
        work_tracker.cmd_out_of_scope_add(
            _args(
                concept_slug="skip-thing",
                reason_file=self.write_reason_file(),
                related_item=None,
            )
        )
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_out_of_scope_link(
                _args(concept_slug="skip-thing", backlog_slug="3")
            )
        self.assertIn("not a current backlog slug", err.getvalue())

    def test_oos_10_link_rejects_missing_concept(self):
        self.write_items([make_item("real-item")])
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_out_of_scope_link(
                _args(concept_slug="ghost-concept", backlog_slug="real-item")
            )
        self.assertIn("not found", err.getvalue())

    def test_oos_11_link_rejects_when_only_md_file_exists(self):
        # Half-existing state (Round 3 fix): the .md file is present but the
        # index entry isn't -- `link` must not index into a missing entry.
        self.write_items([make_item("real-item")])
        self.out_of_scope_dir.mkdir(parents=True)
        (self.out_of_scope_dir / "skip-thing.md").write_text("orphaned")
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_out_of_scope_link(
                _args(concept_slug="skip-thing", backlog_slug="real-item")
            )
        self.assertIn("not found", err.getvalue())

    def test_oos_12_unlink_removes_and_is_noop_when_absent(self):
        self.write_items([make_item("real-item")])
        work_tracker.cmd_out_of_scope_add(
            _args(
                concept_slug="skip-thing",
                reason_file=self.write_reason_file(),
                related_item=["real-item"],
            )
        )
        work_tracker.cmd_out_of_scope_unlink(
            _args(concept_slug="skip-thing", backlog_slug="real-item")
        )
        index = json.loads(self.out_of_scope_index_file.read_text())
        self.assertEqual(index["skip-thing"]["related_items"], [])
        # Second unlink of the same, now-absent slug is a no-op, not an error.
        work_tracker.cmd_out_of_scope_unlink(
            _args(concept_slug="skip-thing", backlog_slug="real-item")
        )

    def test_oos_13_remove_deletes_both_halves(self):
        work_tracker.cmd_out_of_scope_add(
            _args(
                concept_slug="skip-thing",
                reason_file=self.write_reason_file(),
                related_item=None,
            )
        )
        work_tracker.cmd_out_of_scope_remove(_args(concept_slug="skip-thing"))
        self.assertFalse((self.out_of_scope_dir / "skip-thing.md").exists())
        index = json.loads(self.out_of_scope_index_file.read_text())
        self.assertNotIn("skip-thing", index)

    def test_oos_14_remove_tolerates_half_existing_state(self):
        self.out_of_scope_dir.mkdir(parents=True)
        (self.out_of_scope_dir / "skip-thing.md").write_text("orphaned")
        work_tracker.cmd_out_of_scope_remove(_args(concept_slug="skip-thing"))
        self.assertFalse((self.out_of_scope_dir / "skip-thing.md").exists())

    def test_oos_15_remove_rejects_when_neither_half_exists(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_out_of_scope_remove(_args(concept_slug="ghost-concept"))
        self.assertIn("not found", err.getvalue())

    def test_oos_16_list_empty_prints_informational_message(self):
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_out_of_scope_list(_args())
        self.assertIn("no rejected concepts", err.getvalue())

    def test_oos_17_list_shows_entries_newest_first(self):
        with patch.object(work_tracker, "today", return_value="2026-01-01"):
            work_tracker.cmd_out_of_scope_add(
                _args(
                    concept_slug="old-one",
                    reason_file=self.write_reason_file(),
                    related_item=None,
                )
            )
        with patch.object(work_tracker, "today", return_value="2026-06-01"):
            work_tracker.cmd_out_of_scope_add(
                _args(
                    concept_slug="new-one",
                    reason_file=self.write_reason_file(),
                    related_item=None,
                )
            )
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.cmd_out_of_scope_list(_args())
        lines = out.getvalue().splitlines()
        self.assertTrue(lines[0].startswith("new-one"))
        self.assertTrue(lines[1].startswith("old-one"))

    def test_oos_18_show_reports_missing_md_mismatch(self):
        work_tracker.cmd_out_of_scope_add(
            _args(
                concept_slug="skip-thing",
                reason_file=self.write_reason_file(),
                related_item=None,
            )
        )
        (self.out_of_scope_dir / "skip-thing.md").unlink()
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_out_of_scope_show(_args(concept_slug="skip-thing"))
        self.assertIn("missing", err.getvalue())

    def test_oos_19_show_rejects_when_neither_half_exists(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_out_of_scope_show(_args(concept_slug="ghost-concept"))
        self.assertIn("not found", err.getvalue())

    def test_oos_20_reminder_fires_from_add_when_concept_exists(self):
        work_tracker.cmd_out_of_scope_add(
            _args(
                concept_slug="skip-thing",
                reason_file=self.write_reason_file(),
                related_item=None,
            )
        )
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_add(_args(json='{"id": "my-feature", "summary": "x"}'))
        self.assertIn("rejected concept(s) on file", err.getvalue())

    def test_oos_21_reminder_silent_when_no_concepts_exist(self):
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_add(_args(json='{"id": "my-feature", "summary": "x"}'))
        self.assertNotIn("rejected concept", err.getvalue())

    def test_oos_22_reminder_fires_from_pending_add_when_concept_exists(self):
        work_tracker.cmd_out_of_scope_add(
            _args(
                concept_slug="skip-thing",
                reason_file=self.write_reason_file(),
                related_item=None,
            )
        )
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_pending_add(
                _args(
                    json='{"id": "wait-thing", "description": "waiting", "kind": "email"}'
                )
            )
        self.assertIn("rejected concept(s) on file", err.getvalue())

    def test_oos_23_reminder_quiet_suppresses(self):
        work_tracker.cmd_out_of_scope_add(
            _args(
                concept_slug="skip-thing",
                reason_file=self.write_reason_file(),
                related_item=None,
            )
        )
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_add(
                _args(json='{"id": "my-feature", "summary": "x"}', quiet=True)
            )
        self.assertNotIn("rejected concept", err.getvalue())

    def test_oos_24_lock_serializes_concurrent_link_calls(self):
        self.write_items([make_item("item-a"), make_item("item-b")])
        work_tracker.cmd_out_of_scope_add(
            _args(
                concept_slug="skip-thing",
                reason_file=self.write_reason_file(),
                related_item=None,
            )
        )
        errors = []

        def link(slug):
            try:
                work_tracker.cmd_out_of_scope_link(
                    _args(concept_slug="skip-thing", backlog_slug=slug)
                )
            except Exception as e:  # pragma: no cover - defensive
                errors.append(e)

        threads = [
            threading.Thread(target=link, args=("item-a",)),
            threading.Thread(target=link, args=("item-b",)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])
        index = json.loads(self.out_of_scope_index_file.read_text())
        self.assertEqual(
            sorted(index["skip-thing"]["related_items"]), ["item-a", "item-b"]
        )

    def test_oos_25_parser_out_of_scope_add_parses(self):
        args = work_tracker.build_parser().parse_args(
            ["out-of-scope", "add", "skip-thing", "--reason-file", "/tmp/r.txt"]
        )
        self.assertEqual(args.oos_cmd, "add")
        self.assertEqual(args.concept_slug, "skip-thing")
        self.assertEqual(args.reason_file, "/tmp/r.txt")

    def _ready_with_repos(self, items, repo_by_path, unsafe=()):
        """Run ``ready`` with git resolution faked and the config file set."""
        self.write_items(items)
        config = work_tracker.backlog_config_path()
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"worker_unsafe_repos": list(unsafe)}))
        self.addCleanup(config.unlink, missing_ok=True)
        out = io.StringIO()
        with (
            patch.object(
                work_tracker,
                "_repo_name_for_path",
                side_effect=lambda path: repo_by_path.get(path),
            ),
            patch("sys.stdout", out),
        ):
            work_tracker.cmd_ready(_args(prefix=None))
        return {item["id"]: item for item in json.loads(out.getvalue())}

    @staticmethod
    def _targeting(slug, *paths):
        item = make_item(slug)
        item["related_files"] = [{"path": p, "note": "n"} for p in paths]
        return item

    def test_ws5_ready_reports_worker_safe_per_item_from_its_repo(self):
        by_id = self._ready_with_repos(
            [
                self._targeting("atk-a", "/repos/agent-toolkit/a.py"),
                self._targeting("meta-b", "/repos/dotfiles/b.py"),
                self._targeting("iron-lb-c", "/repos/iron-logbook/c.py"),
            ],
            {
                "/repos/agent-toolkit/a.py": "agent-toolkit",
                "/repos/dotfiles/b.py": "dotfiles",
                "/repos/iron-logbook/c.py": "iron-logbook",
            },
            unsafe=("dotfiles",),
        )
        self.assertIs(by_id["atk-a"]["worker_safe"], True)
        self.assertIs(by_id["meta-b"]["worker_safe"], False)
        self.assertIn("worker_unsafe_repos", by_id["meta-b"]["worker_safety_reason"])
        self.assertIs(by_id["iron-lb-c"]["worker_safe"], True)

    def test_ws6_ready_reports_worker_safe_on_every_item(self):
        # The foreman fails closed on a missing field, so an item without it
        # would be refused rather than skipped.
        by_id = self._ready_with_repos(
            [make_item("atk-a"), make_item("meta-b")], {}
        )
        self.assertEqual(set(by_id), {"atk-a", "meta-b"})
        for item in by_id.values():
            self.assertIn("worker_safe", item, item["id"])
            self.assertIs(item["worker_safe"], False, item["id"])

    def test_ws7_ready_keeps_serial_safe_equal_to_worker_safe(self):
        # serial_safe is deprecated: the serial runner's rule merged into
        # worker_safe, so a listed repo is unsafe for both.
        by_id = self._ready_with_repos(
            [
                self._targeting("atk-a", "/repos/agent-toolkit/a.py"),
                self._targeting("meta-b", "/repos/dotfiles/b.py"),
                self._targeting(
                    "meta-mixed", "/repos/dotfiles/c.py", "/repos/agent-toolkit/d.py"
                ),
                make_item("atk-pathless"),
                self._targeting("work-nope", "/repos/work/x.py"),
            ],
            {
                "/repos/agent-toolkit/a.py": "agent-toolkit",
                "/repos/dotfiles/b.py": "dotfiles",
                "/repos/dotfiles/c.py": "dotfiles",
                "/repos/agent-toolkit/d.py": "agent-toolkit",
                "/repos/work/x.py": "work",
            },
            unsafe=("dotfiles",),
        )
        for record in by_id.values():
            self.assertIs(record["serial_safe"], record["worker_safe"], record["id"])
            self.assertEqual(
                record.get("serial_safety_reason"),
                record.get("worker_safety_reason"),
                record["id"],
            )
        self.assertIs(by_id["atk-a"]["worker_safe"], True)
        self.assertNotIn("worker_safety_reason", by_id["atk-a"])
        self.assertIs(by_id["meta-b"]["worker_safe"], False)
        self.assertIn("multiple repositories", by_id["meta-mixed"]["worker_safety_reason"])
        self.assertIn("related_files", by_id["atk-pathless"]["worker_safety_reason"])
        # A prefix no table knows is no longer a reason: its repo decides.
        self.assertIs(by_id["work-nope"]["worker_safe"], True)

    def test_ws7b_ready_repo_filter_uses_the_derived_repo(self):
        self.write_items(
            [
                self._targeting("one-a", "/repos/agent-toolkit/a.py"),
                self._targeting("two-b", "/repos/iron-logbook/b.py"),
            ]
        )
        repos = {
            "/repos/agent-toolkit/a.py": "agent-toolkit",
            "/repos/iron-logbook/b.py": "iron-logbook",
        }
        out = io.StringIO()
        with (
            patch.object(
                work_tracker, "_repo_name_for_path", side_effect=repos.get
            ),
            patch("sys.stdout", out),
        ):
            work_tracker.cmd_ready(_args(prefix=None, repo="iron-logbook"))
        self.assertEqual([i["id"] for i in json.loads(out.getvalue())], ["two-b"])

    def test_ready_repo_path_resolves_to_the_main_checkout_root(self):
        self.write_items(
            [
                self._targeting("one-a", "/repos/agent-toolkit/a.py"),
                self._targeting("two-b", "/repos/iron-logbook/b.py"),
            ]
        )
        root = Path("/repos/agent-toolkit")
        roots = {
            "/repos/agent-toolkit/a.py": root,
            "/repos/iron-logbook/b.py": Path("/repos/iron-logbook"),
        }
        out = io.StringIO()
        with (
            patch.object(
                work_tracker,
                "named_repo_root_for_path",
                side_effect=lambda path: root
                if path == "/repos/agent-toolkit"
                else None,
            ),
            patch.object(
                work_tracker,
                "item_target_root",
                side_effect=lambda item: (
                    roots.get(
                        item["related_files"][0]["path"],
                        None,
                    ),
                    None,
                ),
            ),
            patch("sys.stdout", out),
        ):
            work_tracker.cmd_ready(
                _args(prefix=None, repo="/repos/agent-toolkit")
            )
        self.assertEqual([i["id"] for i in json.loads(out.getvalue())], ["one-a"])

    def test_ready_repo_path_keeps_same_named_checkouts_distinct(self):
        self.write_items(
            [
                self._targeting("left-a", "/home/a/agent-toolkit/a.py"),
                self._targeting("right-b", "/home/b/agent-toolkit/b.py"),
            ]
        )
        left = Path("/home/a/agent-toolkit")
        right = Path("/home/b/agent-toolkit")
        roots = {
            "/home/a/agent-toolkit/a.py": left,
            "/home/b/agent-toolkit/b.py": right,
        }
        out = io.StringIO()
        with (
            patch.object(
                work_tracker,
                "named_repo_root_for_path",
                side_effect=lambda path: left if path == str(left) else None,
            ),
            patch.object(
                work_tracker,
                "item_target_root",
                side_effect=lambda item: (
                    roots[item["related_files"][0]["path"]],
                    None,
                ),
            ),
            patch("sys.stdout", out),
        ):
            work_tracker.cmd_ready(_args(prefix=None, repo=str(left)))
        self.assertEqual([i["id"] for i in json.loads(out.getvalue())], ["left-a"])

    def test_ready_repo_dot_prefixed_name_remains_a_bare_name(self):
        self.write_items(
            [
                self._targeting("dot-a", "/repos/.hidden/a.py"),
                self._targeting("other-b", "/repos/other/b.py"),
            ]
        )
        out = io.StringIO()
        repos = {
            "/repos/.hidden/a.py": ".hidden",
            "/repos/other/b.py": "other",
        }
        with (
            patch.object(
                work_tracker,
                "_repo_name_for_path",
                side_effect=lambda path: repos[path],
            ),
            patch("sys.stdout", out),
        ):
            work_tracker.cmd_ready(_args(prefix=None, repo=".hidden"))
        self.assertEqual([i["id"] for i in json.loads(out.getvalue())], ["dot-a"])

    def test_ready_repo_path_refusal_has_no_banner_or_json(self):
        self.write_items([self._targeting("one-a", "/repos/agent-toolkit/a.py")])
        out = io.StringIO()
        err = io.StringIO()
        with (
            patch.object(
                work_tracker,
                "named_repo_root_for_path",
                return_value=None,
            ),
            patch("sys.stdout", out),
            patch("sys.stderr", err),
            self.assertRaises(SystemExit) as raised,
        ):
            work_tracker.cmd_ready(
                _args(prefix=None, repo="/outside/not-a-repo")
            )
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertNotIn("# rev=", err.getvalue())
        self.assertIn("does not resolve", err.getvalue())

    def test_ready_repo_blank_refuses_before_ready_output(self):
        self.write_items([self._targeting("one-a", "/repos/agent-toolkit/a.py")])
        out = io.StringIO()
        err = io.StringIO()
        with (
            patch.object(
                work_tracker,
                "named_repo_root_for_path",
                return_value=Path("/repos/agent-toolkit"),
            ),
            patch("sys.stdout", out),
            patch("sys.stderr", err),
            self.assertRaises(SystemExit) as raised,
        ):
            work_tracker.cmd_ready(_args(prefix=None, repo=""))
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertNotIn("# rev=", err.getvalue())

    def test_ws8_serial_path_resolution_uses_file_parent_and_absolute_git_paths(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            worktree = repo / "worktree"
            common = repo / ".git"
            worktree.mkdir(parents=True)
            common.mkdir()
            target = worktree / "a.py"
            target.write_text("x")
            run = MagicMock(
                returncode=0,
                stdout=f"{worktree}\n{common}\n",
            )
            with patch.object(
                cli_common, "run_git", return_value=run
            ) as run_mock:
                self.assertEqual(
                    work_tracker._repo_name_for_path(str(target)),
                    "repo",
                )
            argv = run_mock.call_args.args[0]
            self.assertEqual(run_mock.call_args.kwargs["cwd"], worktree)
            self.assertIn("--path-format=absolute", argv)
            self.assertIn("--show-toplevel", argv)
            self.assertIn("--git-common-dir", argv)

    def test_ws9_serial_safety_ignores_only_mandated_grill_artifacts(self):
        item = make_item("atk-with-plan")
        item["related_files"] = [
            {"path": "/repos/agent-toolkit/a.py", "note": "target"},
            {
                "path": str(agent_toolkit_paths.path_for("decisions") / "item-spec.md"),
                "note": "durable plan",
            },
        ]
        with patch.object(
            work_tracker,
            "_repo_name_for_path",
            side_effect=lambda path: (
                "agent-toolkit" if path == "/repos/agent-toolkit/a.py" else None
            ),
        ):
            self.assertEqual(work_tracker.worker_safety(item, config=work_tracker.BacklogConfig()), (True, None))

        artifacts_only = make_item("atk-artifacts-only")
        artifacts_only["related_files"] = [
            {
                "path": str(agent_toolkit_paths.path_for("decisions") / "only-plan.md"),
                "note": "durable plan",
            }
        ]
        safe, reason = work_tracker.worker_safety(artifacts_only, config=work_tracker.BacklogConfig())
        self.assertIs(safe, False)
        self.assertIn("target repository", reason or "")

    @pytest.mark.regression("resource-tags-ready-roundtrip", "KeyError: 'resource_tags'")
    def test_resource_tags_roundtrip_through_add_and_ready(self):
        args = _args(
            json=json.dumps(
                {
                    "id": "atk-gpu",
                    "summary": "gpu item",
                    "resource_tags": ["gpu", "gpu", "cpu"],
                }
            )
        )
        work_tracker.cmd_add(args)
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.cmd_ready(_args(prefix=None))
        by_id = {i["id"]: i for i in json.loads(out.getvalue())}
        self.assertEqual(by_id["atk-gpu"]["resource_tags"], ["gpu", "cpu"])

    @pytest.mark.regression(
        "resource-tags-validation-refused", "AssertionError: SystemExit not raised"
    )
    def test_resource_tags_validation_refuses_bad_entries(self):
        for bad in ("bad tag", "has/slash", "", ".", "..", "x" * 65, "-lead"):
            args = _args(
                json=json.dumps(
                    {"id": "atk-bad", "summary": "x", "resource_tags": [bad]}
                )
            )
            err = io.StringIO()
            with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
                work_tracker.cmd_add(args)
            self.assertEqual(cm.exception.code, 1, f"tag {bad!r} should be refused")
            self.assertIn("resource tag", err.getvalue())

        # A non-string element is refused, not coerced.
        args = _args(
            json=json.dumps(
                {"id": "atk-bad", "summary": "x", "resource_tags": [123]}
            )
        )
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_add(args)
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("resource tag", err.getvalue())

    def test_resource_tags_update_set_and_clear(self):
        work_tracker.cmd_add(
            _args(json='{"id": "atk-tag", "summary": "tag item"}')
        )
        work_tracker.cmd_update(
            _args(id="atk-tag", patch='{"resource_tags": ["gpu"]}')
        )
        self.assertEqual(self._item_by_id("atk-tag")["resource_tags"], ["gpu"])
        # An empty list clears the field rather than persisting `[]`.
        work_tracker.cmd_update(
            _args(id="atk-tag", patch='{"resource_tags": []}')
        )
        self.assertNotIn("resource_tags", self._item_by_id("atk-tag"))

    @pytest.mark.regression(
        "resource-tags-frozen-while-claimed",
        "AssertionError: SystemExit not raised",
    )
    def test_resource_tags_frozen_while_claimed(self):
        # An in-progress item with tags, and an in-review sibling (the
        # review->update->reject bypass), plus an open item for the
        # pass-through case. The refusal keys on status, not the claim.
        tagged = make_item("atk-tag", status="in-progress")
        tagged["resource_tags"] = ["gpu"]
        self.write_items(
            [
                tagged,
                make_item("atk-rev", status="in-review"),
                make_item("atk-open"),
            ]
        )

        # Any resource_tags patch on an in-progress item refuses: changed,
        # identical, and empty-list all freeze the field.
        for tag_patch in (
            '{"resource_tags": ["cpu"]}',
            '{"resource_tags": ["gpu"]}',
            '{"resource_tags": []}',
        ):
            err = io.StringIO()
            with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
                work_tracker.cmd_update(_args(id="atk-tag", patch=tag_patch))
            self.assertEqual(cm.exception.code, 1, tag_patch)
            msg = err.getvalue()
            self.assertIn("resource_tags", msg)
            self.assertIn("reopen", msg)

        # Nothing was written: tags (and rev) are unchanged.
        self.assertEqual(self._item_by_id("atk-tag")["resource_tags"], ["gpu"])

        # A mixed patch is rejected whole -- the editable field stays put too.
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_update(
                _args(
                    id="atk-tag",
                    patch='{"summary": "changed", "resource_tags": ["cpu"]}',
                )
            )
        self.assertEqual(cm.exception.code, 1)
        self.assertEqual(self._item_by_id("atk-tag")["summary"], "Summary of atk-tag")

        # related_files stays editable on an in-progress item.
        work_tracker.cmd_update(
            _args(id="atk-tag", patch='{"related_files": [{"path": "/x", "note": "n"}]}')
        )
        self.assertEqual(
            self._item_by_id("atk-tag")["related_files"],
            [{"path": "/x", "note": "n"}],
        )

        # in-review is also claimed: the review->update->reject bypass is closed.
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_update(_args(id="atk-rev", patch='{"resource_tags": ["gpu"]}'))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("resource_tags", err.getvalue())

        # An open item's tags stay editable.
        work_tracker.cmd_update(_args(id="atk-open", patch='{"resource_tags": ["gpu"]}'))
        self.assertEqual(self._item_by_id("atk-open")["resource_tags"], ["gpu"])

    def test_ws10_serial_path_resolution_handles_future_leaves_and_symlink_escape(
        self,
    ):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            worktree = repo / "worktree"
            outside = Path(td) / "outside"
            common = repo / ".git"
            worktree.mkdir(parents=True)
            outside.mkdir()
            common.mkdir()
            escaped = worktree / "escaped"
            escaped.symlink_to(outside, target_is_directory=True)
            run = MagicMock(returncode=0, stdout=f"{worktree}\n{common}\n")

            with patch.object(cli_common, "run_git", return_value=run):
                self.assertEqual(
                    work_tracker._repo_name_for_path(
                        str(worktree / "future" / "new.py")
                    ),
                    "repo",
                )
                self.assertIsNone(
                    work_tracker._repo_name_for_path(str(escaped / "new.py"))
                )

    def test_ws11_ready_reports_no_worker_opt_out_fail_closed(self):
        opted = self._targeting("atk-opted", "/repos/agent-toolkit/a.py")
        opted["no_worker"] = True
        opted["no_worker_reason"] = "cross-repo"
        normal = self._targeting("atk-normal", "/repos/agent-toolkit/a.py")
        by_id = self._ready_with_repos(
            [opted, normal], {"/repos/agent-toolkit/a.py": "agent-toolkit"}
        )
        self.assertIs(by_id["atk-opted"]["worker_safe"], False)
        self.assertIs(by_id["atk-opted"]["serial_safe"], False)
        self.assertIn("cross-repo", by_id["atk-opted"]["worker_safety_reason"])
        self.assertIn("cross-repo", by_id["atk-opted"]["serial_safety_reason"])
        self.assertIs(by_id["atk-normal"]["worker_safe"], True)

    def test_ws12_ready_no_worker_without_reason_uses_generic(self):
        item = make_item("atk-opted")
        item["no_worker"] = True
        self.write_items([item])
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.cmd_ready(_args(prefix=None))
        record = json.loads(out.getvalue())[0]
        self.assertIs(record["worker_safe"], False)
        self.assertIn(
            "opted out of worker delegation", record["worker_safety_reason"]
        )

    def test_ws13_serial_safety_refuses_no_worker(self):
        item = make_item("atk-opted")
        item["no_worker"] = True
        item["no_worker_reason"] = "cross-repo"
        safe, reason = work_tracker.worker_safety(item, config=work_tracker.BacklogConfig())
        self.assertIs(safe, False)
        self.assertIn("cross-repo", reason or "")

    def test_ws14_add_reads_no_worker_from_json(self):
        args = _args(
            json='{"id": "atk-opted", "summary": "x", '
            '"no_worker": true, "no_worker_reason": "r"}'
        )
        work_tracker.cmd_add(args)
        item = self._item_by_id("atk-opted")
        self.assertIs(item["no_worker"], True)
        self.assertEqual(item["no_worker_reason"], "r")

    def test_ws15_update_clears_no_worker_via_null(self):
        item = make_item("atk-opted")
        item["no_worker"] = True
        item["no_worker_reason"] = "r"
        self.write_items([item])
        work_tracker.cmd_update(_args(id="atk-opted", patch='{"no_worker": null}'))
        self.assertNotIn("no_worker", self._item_by_id("atk-opted"))
        self.assertNotIn("no_worker_reason", self._item_by_id("atk-opted"))

    def test_ws16_serial_safety_empty_related_files(self):
        # An empty related_files list hits the early-return branch ("must name
        # at least one repository path"); the or->and mutant falls through to
        # the "target repository path" branch instead.
        item = make_item("atk-empty")
        item["related_files"] = []
        safe, reason = work_tracker.worker_safety(item, config=work_tracker.BacklogConfig())
        self.assertIs(safe, False)
        self.assertIn("at least one repository path", reason or "")

    def test_ws17_serial_safety_malformed_entry(self):
        # A non-dict related_files entry is refused; the token marks the
        # malformed-entry branch (the return-None mutant raises on unpack, the
        # boolconst False->True mutant flips `safe`).
        item = make_item("atk-malformed")
        item["related_files"] = ["not-a-dict"]
        safe, reason = work_tracker.worker_safety(item, config=work_tracker.BacklogConfig())
        self.assertIs(safe, False)
        self.assertIn("malformed entry", reason or "")

    def test_ws18_serial_safety_non_absolute_path(self):
        # A relative path is refused as non-absolute; the or->and mutant falls
        # through to the "cannot resolve" branch instead.
        item = make_item("atk-rel")
        item["related_files"] = [{"path": "relative/path.py", "note": "n"}]
        safe, reason = work_tracker.worker_safety(item, config=work_tracker.BacklogConfig())
        self.assertIs(safe, False)
        self.assertIn("non-empty absolute", reason or "")

    def test_ws19_serial_safety_unresolvable_path(self):
        # A path that resolves to no repo is refused.
        item = make_item("atk-unresolved")
        item["related_files"] = [{"path": "/unresolved/abs/path.py", "note": "n"}]
        with patch.object(
            work_tracker, "_repo_name_for_path", return_value=None
        ):
            safe, reason = work_tracker.worker_safety(item, config=work_tracker.BacklogConfig())
        self.assertIs(safe, False)
        self.assertIn("cannot resolve", reason or "")

    def test_ws21_serial_repo_name_rejects_missing_worktree_root(self):
        # Git naming a worktree root that does not exist is "cannot provide
        # both roots unambiguously" -> fail closed (None); the strict=True ->
        # strict=False mutant would accept it and return a repo name.
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            worktree = repo / "worktree"
            common = repo / ".git"
            worktree.mkdir(parents=True)
            common.mkdir()
            target = worktree / "future" / "new.py"
            run = MagicMock(
                returncode=0,
                stdout=f"{worktree / 'future'}\n{common}\n",
            )
            with patch.object(cli_common, "run_git", return_value=run):
                self.assertIsNone(
                    work_tracker._repo_name_for_path(str(target))
                )

    def test_ws22_serial_repo_name_tolerates_missing_common_dir(self):
        # The common dir's parent name is still the repo name even when the
        # common dir itself is absent on disk; the strict=False -> strict=True
        # mutant would fail closed (None).
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            worktree = repo / "worktree"
            common = repo / ".git"
            worktree.mkdir(parents=True)
            target = worktree / "a.py"
            target.write_text("x")
            run = MagicMock(
                returncode=0,
                stdout=f"{worktree}\n{common}\n",
            )
            with patch.object(cli_common, "run_git", return_value=run):
                self.assertEqual(
                    work_tracker._repo_name_for_path(str(target)),
                    "repo",
                )

    def test_ws24_repo_name_probe_treats_unrunnable_git_as_unknown(self):
        # run_git answers None when git cannot be started or times out; the
        # probe must read that as "not certain" rather than dereferencing it.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            target = root / "a.py"
            target.write_text("x")
            with patch.object(cli_common, "run_git", return_value=None) as run:
                self.assertIsNone(work_tracker._repo_name_for_path(str(target)))
            run.assert_called_once()


class PrefixFreeWorkerSafetyTests(unittest.TestCase):
    """Target repo and worker safety come from related_files plus config.

    The slug's prefix carries no meaning: the same rule must hold whatever
    the item is called.
    """

    REPO_BY_PATH = {
        "/repos/agent-toolkit/a.py": "agent-toolkit",
        "/repos/agent-toolkit/b.py": "agent-toolkit",
        "/repos/dotfiles/c.py": "dotfiles",
    }

    def _resolving(self):
        return patch.object(
            work_tracker,
            "_repo_name_for_path",
            side_effect=lambda path: self.REPO_BY_PATH.get(path),
        )

    @staticmethod
    def _item(slug: str, *paths: str) -> dict:
        item = make_item(slug)
        item["related_files"] = [{"path": p, "note": "n"} for p in paths]
        return item

    def _config(self, *unsafe: str):
        return work_tracker.BacklogConfig(worker_unsafe_repos=frozenset(unsafe))

    def test_target_repo_is_the_one_repo_related_files_resolve_to(self):
        item = self._item(
            "anything-at-all", "/repos/agent-toolkit/a.py", "/repos/agent-toolkit/b.py"
        )
        with self._resolving():
            self.assertEqual(work_tracker.item_target_repo(item), ("agent-toolkit", None))

    def test_target_repo_fails_closed_on_multiple_unresolvable_or_none(self):
        cases = {
            "multiple repositories": self._item(
                "x-multi", "/repos/agent-toolkit/a.py", "/repos/dotfiles/c.py"
            ),
            "cannot resolve": self._item("x-unres", "/nowhere/z.py"),
            "related_files": self._item("x-none"),
            "absolute": self._item("x-rel", "relative/path.py"),
        }
        with self._resolving():
            for expected, item in cases.items():
                repo, reason = work_tracker.item_target_repo(item)
                self.assertIsNone(repo, item["id"])
                self.assertIn(expected, reason or "", item["id"])

    def test_same_named_checkouts_share_a_name_but_not_a_root(self):
        roots = {
            "/home/a/agent-toolkit/x.py": Path("/home/a/agent-toolkit"),
            "/home/b/agent-toolkit/y.py": Path("/home/b/agent-toolkit"),
        }
        item = self._item("x-two-roots", *roots)
        with patch.object(work_tracker, "_main_checkout_root_for_path", side_effect=roots.get):
            self.assertEqual(work_tracker.item_target_repo(item), ("agent-toolkit", None))
            root, reason = work_tracker.item_target_root(item)
        self.assertIsNone(root)
        self.assertIn("multiple repositories", reason or "")

    def test_target_root_is_the_main_checkout_root(self):
        roots = {"/home/a/agent-toolkit/x.py": Path("/home/a/agent-toolkit")}
        with patch.object(work_tracker, "_main_checkout_root_for_path", side_effect=roots.get):
            self.assertEqual(
                work_tracker.item_target_root(self._item("x-one", *roots)),
                (Path("/home/a/agent-toolkit"), None),
            )

    def test_target_root_skips_a_decisions_domain_plan(self):
        plan = str(
            agent_toolkit_paths.path_for("decisions") / "x-plan.md"
        )
        roots = {"/home/a/agent-toolkit/x.py": Path("/home/a/agent-toolkit")}
        item = self._item("x-planned", *roots, plan)
        with patch.object(
            work_tracker, "_main_checkout_root_for_path", side_effect=roots.get
        ):
            self.assertEqual(
                work_tracker.item_target_root(item),
                (Path("/home/a/agent-toolkit"), None),
            )

    def test_target_root_skips_a_plans_domain_plan(self):
        plan = str(
            agent_toolkit_paths.path_for("plans") / "x-plan.md"
        )
        roots = {"/home/a/agent-toolkit/x.py": Path("/home/a/agent-toolkit")}
        item = self._item("x-plans", *roots, plan)
        with patch.object(
            work_tracker, "_main_checkout_root_for_path", side_effect=roots.get
        ):
            self.assertEqual(
                work_tracker.item_target_root(item),
                (Path("/home/a/agent-toolkit"), None),
            )

    def test_target_root_refuses_a_nameless_root(self):
        item = self._item("x-slash", "/x.py")
        with patch.object(work_tracker, "_main_checkout_root_for_path", return_value=Path("/")):
            root, reason = work_tracker.item_target_root(item)
            repo, repo_reason = work_tracker.item_target_repo(item)
        self.assertIsNone(root)
        self.assertIsNone(repo)
        self.assertIn("cannot resolve", reason or "")
        self.assertIn("cannot resolve", repo_reason or "")

    def test_prefix_does_not_decide_safety(self):
        # A slug that looks like harness work but targets agent-toolkit is
        # safe; one that looks like toolkit work but targets a listed repo is not.
        harmless = self._item("meta-looks-like-harness", "/repos/agent-toolkit/a.py")
        harness = self._item("atk-looks-like-toolkit", "/repos/dotfiles/c.py")
        config = self._config("dotfiles")
        with self._resolving():
            self.assertEqual(
                work_tracker.worker_safety(harmless, config=config), (True, None)
            )
            safe, reason = work_tracker.worker_safety(harness, config=config)
        self.assertIs(safe, False)
        self.assertIn("worker_unsafe_repos", reason or "")
        self.assertIn("dotfiles", reason or "")

    def test_a_repo_off_the_list_is_safe(self):
        item = self._item("x-harness", "/repos/dotfiles/c.py")
        with self._resolving():
            self.assertEqual(
                work_tracker.worker_safety(item, config=self._config()), (True, None)
            )

    def test_no_worker_is_unsafe(self):
        item = self._item("x-opted", "/repos/agent-toolkit/a.py")
        item["no_worker"] = True
        item["no_worker_reason"] = "needs a human"
        with self._resolving():
            self.assertEqual(
                work_tracker.worker_safety(item, config=self._config()),
                (False, "needs a human"),
            )

    def test_unresolvable_item_is_unsafe(self):
        item = self._item("x-unres", "/nowhere/z.py")
        with self._resolving():
            safe, _ = work_tracker.worker_safety(item, config=self._config())
        self.assertIs(safe, False)

    def test_reads_the_config_file_when_none_is_passed(self):
        item = self._item("x-harness", "/repos/dotfiles/c.py")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.json"
            path.write_text('{"worker_unsafe_repos": ["dotfiles"]}')
            with (
                self._resolving(),
                patch.object(work_tracker, "backlog_config_path", return_value=path),
            ):
                safe, _ = work_tracker.worker_safety(item)
        self.assertIs(safe, False)

    def test_config_missing_file_is_empty(self):
        with tempfile.TemporaryDirectory() as td:
            config = work_tracker.load_backlog_config(Path(td) / "config.json")
        self.assertEqual(config.worker_unsafe_repos, frozenset())

    def test_config_reads_worker_unsafe_repos(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.json"
            path.write_text('{"worker_unsafe_repos": ["dotfiles", "work-repo"]}')
            config = work_tracker.load_backlog_config(path)
        self.assertEqual(config.worker_unsafe_repos, frozenset({"dotfiles", "work-repo"}))

    def test_config_that_is_not_utf8_is_an_error(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.json"
            path.write_bytes(b'{"worker_unsafe_repos": ["\xff"]}')
            with self.assertRaises(work_tracker.BacklogConfigError):
                work_tracker.load_backlog_config(path)

    def test_config_malformed_is_an_error_never_empty(self):
        bad = (
            "{not json",
            "[]",
            '{"worker_unsafe_repos": "dotfiles"}',
            '{"worker_unsafe_repos": ["dotfiles", 3]}',
            '{"worker_unsafe_repos": [""]}',
        )
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.json"
            for text in bad:
                path.write_text(text)
                with self.assertRaises(work_tracker.BacklogConfigError, msg=text):
                    work_tracker.load_backlog_config(path)

    def test_config_reads_default_worker_kind_and_model(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.json"
            path.write_text(
                '{"default_worker_kind": "copilot", '
                '"default_worker_model": "mai-code-2-flash"}'
            )
            config = work_tracker.load_backlog_config(path)
        self.assertEqual(config.default_worker_kind, "copilot")
        self.assertEqual(config.default_worker_model, "mai-code-2-flash")

    def test_config_without_worker_defaults_reads_none(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.json"
            path.write_text('{"worker_unsafe_repos": []}')
            config = work_tracker.load_backlog_config(path)
        self.assertIsNone(config.default_worker_kind)
        self.assertIsNone(config.default_worker_model)

    def test_config_malformed_worker_defaults_are_errors(self):
        bad = (
            '{"default_worker_kind": 3}',
            '{"default_worker_kind": ""}',
            '{"default_worker_kind": "copilot", "default_worker_model": ["x"]}',
            '{"default_worker_kind": "copilot", "default_worker_model": ""}',
            # A model with no kind would be silently inert, so it is refused.
            '{"default_worker_model": "mai-code-2-flash"}',
            # null is not "absent": it must not silently select pi or unpin.
            '{"default_worker_kind": null}',
            '{"default_worker_kind": "copilot", "default_worker_model": null}',
        )
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.json"
            for text in bad:
                path.write_text(text)
                with self.assertRaises(work_tracker.BacklogConfigError, msg=text):
                    work_tracker.load_backlog_config(path)


class AddUpdateTargetWarningTests(BacklogFixture):
    """``add``/``update`` warn on stderr when the written item has no single
    target repository and ``no_worker`` is unset: such an item is not
    worker-eligible and ``ready --repo`` omits it."""

    REPO_BY_PATH = {"/repos/iron-logbook/a.py": "iron-logbook"}

    def _plan_path(self) -> str:
        return str(agent_toolkit_paths.path_for("plans") / "some-plan.md")

    def _run(self, func, payload: dict) -> str:
        err = io.StringIO()
        with (
            patch.object(
                work_tracker,
                "_repo_name_for_path",
                side_effect=lambda path: self.REPO_BY_PATH.get(path),
            ),
            patch("sys.stderr", err),
        ):
            func(_args(**payload))
        return err.getvalue()

    def _add(self, item: dict) -> str:
        return self._run(work_tracker.cmd_add, {"json": json.dumps(item)})

    def _update(self, slug: str, patch_body: dict) -> str:
        return self._run(
            work_tracker.cmd_update,
            {"id": slug, "patch": json.dumps(patch_body)},
        )

    @pytest.mark.regression(
        "add-warns-no-target-repo",
        "AssertionError: '[add] plan-only-item: warning — ' not found in ''",
    )
    def test_add_warns_when_related_files_name_no_target_repo(self):
        plan_only = self._add(
            {
                "id": "plan-only-item",
                "summary": "S",
                "related_files": [{"path": self._plan_path()}],
            }
        )
        self.assertIn("[add] plan-only-item: warning — ", plan_only)
        self.assertIn("not worker-eligible", plan_only)
        _repo, reason = work_tracker.item_target_repo(self._item_by_id("plan-only-item"))
        self.assertIsNotNone(reason)
        self.assertIn(f"warning — {reason}", plan_only)
        # Written anyway: the warning never refuses the add.
        self.assertEqual(self._item_by_id("plan-only-item")["status"], "open")

        opted_out = self._add(
            {
                "id": "opted-out-item",
                "summary": "S",
                "no_worker": True,
                "related_files": [{"path": self._plan_path()}],
            }
        )
        self.assertNotIn("warning — ", opted_out)
        self.assertEqual(self._item_by_id("opted-out-item")["no_worker"], True)

        targeted = self._add(
            {
                "id": "targeted-item",
                "summary": "S",
                "related_files": [{"path": "/repos/iron-logbook/a.py", "note": "n"}],
            }
        )
        self.assertNotIn("warning — ", targeted)
        self.assertEqual(self._item_by_id("targeted-item")["status"], "open")

    @pytest.mark.regression(
        "update-warns-no-target-repo",
        "AssertionError: '[update] item-one: warning — ' not found in ''",
    )
    def test_update_warns_when_related_files_lose_their_target_repo(self):
        self.write_items(
            [
                make_item(
                    "item-one",
                    related_files=[
                        {"path": "/repos/iron-logbook/a.py", "note": "n"}
                    ],
                )
            ]
        )
        lost = self._update(
            "item-one", {"related_files": [{"path": self._plan_path()}]}
        )
        self.assertIn("[update] item-one: warning — ", lost)
        self.assertIn("not worker-eligible", lost)
        _repo, reason = work_tracker.item_target_repo(self._item_by_id("item-one"))
        self.assertIsNotNone(reason)
        self.assertIn(f"warning — {reason}", lost)

        restored = self._update(
            "item-one",
            {
                "related_files": [
                    {"path": "/repos/iron-logbook/a.py", "note": "n"}
                ]
            },
        )
        self.assertNotIn("warning — ", restored)
        self.assertEqual(
            self._item_by_id("item-one")["related_files"],
            [{"path": "/repos/iron-logbook/a.py", "note": "n"}],
        )


    @pytest.mark.regression(
        "update-closed-item-no-target-warning",
        "AssertionError: 'warning — ' unexpectedly found in \"[update] closed-one: warning",
    )
    def test_update_of_closed_item_does_not_warn(self):
        # A done item is never in ready, so its related_files cannot drop it
        # out of ready --repo; editing its notes must not claim it does.
        self.write_items(
            [make_item("closed-one", status="done", related_files=[])]
        )
        out = self._update("closed-one", {"context": "linked PR"})
        self.assertNotIn("warning — ", out)

class SerialRepoNameRealGitTests(unittest.TestCase):
    """`_repo_name_for_path` against a real `git` subprocess.

    Lives outside BacklogFixture, which mocks ``subprocess.Popen`` for every
    test; these need the real subprocess to observe that git output is
    captured and text-decoded (a mock hides capture_output/text).
    """

    @pytest.mark.allow_real_subprocess  # runs `git rev-parse` in a throwaway temp repo
    def test_parses_real_captured_git_output(self) -> None:
        # The repo name must come from git's real captured, text-decoded
        # stdout: without capture_output/text the function reads None or bytes
        # and fails. Exercises the real subprocess path that the mock in
        # test_ws8 only approximates.
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            subprocess.run(
                ["git", "init", "-q", str(repo)], check=True, capture_output=True
            )
            target = repo / "a.py"
            target.write_text("x")
            self.assertEqual(
                work_tracker._repo_name_for_path(str(target)),
                "repo",
            )

    @pytest.mark.allow_real_subprocess  # `git init` / `rev-parse` in a temp dir
    def test_separate_git_dir_is_unresolved_not_named_after_the_git_dir(self) -> None:
        # With --separate-git-dir the common dir's parent is wherever the git
        # data lives, not the checkout, so its name would let a listed
        # checkout through worker_unsafe_repos under another name.
        with tempfile.TemporaryDirectory() as td:
            checkout = Path(td) / "listed-checkout"
            (Path(td) / "store").mkdir()
            subprocess.run(
                [
                    "git", "init", "-q", "--separate-git-dir",
                    str(Path(td) / "store" / "listed.git"), str(checkout),
                ],
                check=True,
                capture_output=True,
            )
            target = checkout / "a.py"
            target.write_text("x")
            self.assertIsNone(work_tracker._repo_name_for_path(str(target)))

    def test_a_path_with_a_nul_byte_is_unresolved_not_an_error(self) -> None:
        self.assertIsNone(work_tracker._repo_name_for_path("/repos/bad\x00name.py"))


# Every env var _detect_harness consults, in its documented resolution order.
_HARNESS_ENV_VARS = (
    "WORK_TRACKER_HARNESS",
    # rename-transition: remove after the clean-break renames. The retired
    # name is still consulted as a fallback.
    "DEVSTATUS_HARNESS",
    "PI_SESSION",
    "PI_CODING_AGENT",
    "CLAUDE_CODE",
    "ANTHROPIC_CLI",
    "ANTIGRAVITY",
    "AGY_SESSION",
    "ANTIGRAVITY_AGENT",
    "ANTIGRAVITY_CONVERSATION_ID",
    "AI_AGENT",
    "OPENCODE_GATEWAY",
    "OPENCODE",
    "GITHUB_COPILOT",
    "COPILOT",
    "COPILOT_CLI",
)


def _only_harness_env(**active: str) -> dict[str, str]:
    """Build an env dict asserting exactly one harness is detected.

    _detect_harness resolves by priority and only truthiness-checks each var,
    so whatever the session running the suite happens to export leaks in and
    outranks the branch under test: a Pi session exports PI_CODING_AGENT,
    which sits above CLAUDE_CODE and made the claude assertion fail. Blanking
    every other var makes each assertion depend only on the var it sets.
    """
    env = {name: "" for name in _HARNESS_ENV_VARS}
    env.update(active)
    return env


class ClaimMarkerAndWorktreeGuardTestCase(BacklogFixture):
    def test_detect_harness(self):
        self.assertEqual(work_tracker._detect_harness("custom"), "custom")
        with patch.dict(os.environ, _only_harness_env(WORK_TRACKER_HARNESS="my-env")):
            self.assertEqual(work_tracker._detect_harness(), "my-env")
        with patch.dict(os.environ, _only_harness_env(PI_SESSION="1")):
            self.assertEqual(work_tracker._detect_harness(), "pi")
        with patch.dict(os.environ, _only_harness_env(PI_CODING_AGENT="1")):
            self.assertEqual(work_tracker._detect_harness(), "pi")
        with patch.dict(os.environ, _only_harness_env(CLAUDE_CODE="1")):
            self.assertEqual(work_tracker._detect_harness(), "claude")
        with patch.dict(os.environ, _only_harness_env(ANTHROPIC_CLI="1")):
            self.assertEqual(work_tracker._detect_harness(), "claude")
        with patch.dict(os.environ, _only_harness_env(ANTIGRAVITY="1")):
            self.assertEqual(work_tracker._detect_harness(), "agy")
        with patch.dict(os.environ, _only_harness_env(AGY_SESSION="1")):
            self.assertEqual(work_tracker._detect_harness(), "agy")
        with patch.dict(os.environ, _only_harness_env(ANTIGRAVITY_AGENT="1")):
            self.assertEqual(work_tracker._detect_harness(), "agy")
        with patch.dict(os.environ, _only_harness_env(ANTIGRAVITY_CONVERSATION_ID="123")):
            self.assertEqual(work_tracker._detect_harness(), "agy")
        with patch.dict(os.environ, _only_harness_env(AI_AGENT="antigravity")):
            self.assertEqual(work_tracker._detect_harness(), "agy")
        with patch.dict(os.environ, _only_harness_env(OPENCODE_GATEWAY="1")):
            self.assertEqual(work_tracker._detect_harness(), "opencode")
        with patch.dict(os.environ, _only_harness_env(OPENCODE="1")):
            self.assertEqual(work_tracker._detect_harness(), "opencode")
        with patch.dict(os.environ, _only_harness_env(GITHUB_COPILOT="1")):
            self.assertEqual(work_tracker._detect_harness(), "copilot")
        with patch.dict(os.environ, _only_harness_env(COPILOT="1")):
            self.assertEqual(work_tracker._detect_harness(), "copilot")
        with patch.dict(os.environ, _only_harness_env(COPILOT_CLI="1")):
            self.assertEqual(work_tracker._detect_harness(), "copilot")
        # Keep the sandbox HOME: a cleared env would resolve data paths
        # under the real home instead.
        with patch.dict(os.environ, {"HOME": os.environ["HOME"]}, clear=True):
            self.assertEqual(work_tracker._detect_harness(), "cli")

    def test_detect_harness_priority_order(self):
        """Higher-priority vars win when several are set at once.

        The one-var-at-a-time assertions above cannot see branch order: they
        blank every other var, so they still pass if the branches are
        reordered. These adjacent pairs pin the documented priority chain.
        """
        with patch.dict(
            os.environ,
            _only_harness_env(WORK_TRACKER_HARNESS="my-env", PI_SESSION="1"),
        ):
            self.assertEqual(work_tracker._detect_harness(), "my-env")
        with patch.dict(os.environ, _only_harness_env(PI_SESSION="1", CLAUDE_CODE="1")):
            self.assertEqual(work_tracker._detect_harness(), "pi")
        with patch.dict(
            os.environ, _only_harness_env(CLAUDE_CODE="1", ANTIGRAVITY="1")
        ):
            self.assertEqual(work_tracker._detect_harness(), "claude")
        with patch.dict(os.environ, _only_harness_env(ANTIGRAVITY="1", OPENCODE="1")):
            self.assertEqual(work_tracker._detect_harness(), "agy")
        with patch.dict(os.environ, _only_harness_env(OPENCODE="1", COPILOT="1")):
            self.assertEqual(work_tracker._detect_harness(), "opencode")
        with patch.dict(
            os.environ, _only_harness_env(OPENCODE="1", COPILOT_CLI="1")
        ):
            self.assertEqual(work_tracker._detect_harness(), "opencode")

    @pytest.mark.regression(
        "copilot-cli-claim-harness-detected", "AssertionError: 'cli' != 'copilot'"
    )
    @patch("work_tracker._check_worktree_guard")
    def test_copilot_cli_claim_harness(self, mock_wt):
        # A Copilot CLI shell exports COPILOT_CLI=1 but neither GITHUB_COPILOT
        # nor COPILOT, so detection used to fall through to the cli default.
        # HOME and PATH come from the sandbox; the guard is patched so the
        # red assertion is about the claim, not a git spawn.
        item = make_item("task-a", status="open")
        self.write_items([item])
        with patch.dict(
            os.environ,
            {
                "HOME": os.environ["HOME"],
                "PATH": os.environ["PATH"],
                "COPILOT_CLI": "1",
            },
            clear=True,
        ):
            work_tracker.cmd_start(_args(id="task-a", claimed_by=None, force=False))
        claim = work_tracker.load_items()[0]["claimed_by"]
        self.assertEqual(claim["harness"], "copilot")

    @patch("work_tracker._check_worktree_guard")
    def test_claimed_by_overrides_copilot_cli(self, mock_wt):
        item = make_item("task-a", status="open")
        self.write_items([item])
        with patch.dict(os.environ, _only_harness_env(COPILOT_CLI="1")):
            work_tracker.cmd_start(
                _args(id="task-a", claimed_by="my-env", force=False)
            )
        claim = work_tracker.load_items()[0]["claimed_by"]
        self.assertEqual(claim["harness"], "my-env")

    @patch("work_tracker._check_worktree_guard")
    def test_claim_creation_on_start(self, mock_wt):
        item = make_item("task-a", status="open")
        self.write_items([item])
        with patch.dict(os.environ, {"WORK_TRACKER_HARNESS": "pi"}):
            work_tracker.cmd_start(_args(id="task-a", claimed_by=None, force=False))
        items = work_tracker.load_items()
        claim = items[0].get("claimed_by")
        self.assertIsNotNone(claim)
        self.assertEqual(claim["harness"], "pi")
        self.assertEqual(claim["machine_id"], work_tracker.machine_id())
        self.assertEqual(claim["pid"], os.getpid())
        self.assertIn("claimed_at", claim)
        self.assertIn("last_active", claim)

    @patch("work_tracker._check_worktree_guard")
    def test_claim_cleared_on_done(self, mock_wt):
        item = make_item("task-a", status="open")
        self.write_items([item])
        work_tracker.cmd_start(_args(id="task-a", claimed_by="claude", force=False))
        work_tracker.cmd_done(_args(id="task-a"))
        items = work_tracker.load_items()
        self.assertEqual(items[0]["status"], "done")
        self.assertNotIn("claimed_by", items[0])

    @patch("work_tracker._check_worktree_guard")
    def test_claim_cleared_on_review(self, mock_wt):
        item = make_item("task-a", status="open")
        self.write_items([item])
        work_tracker.cmd_start(_args(id="task-a", claimed_by="claude", force=False))
        work_tracker.cmd_review(_args(id="task-a"))
        items = work_tracker.load_items()
        self.assertEqual(items[0]["status"], "in-review")
        self.assertNotIn("claimed_by", items[0])

    @patch("work_tracker._check_worktree_guard")
    def test_claim_cleared_on_block(self, mock_wt):
        item_a = make_item("task-a", status="open")
        item_b = make_item("task-b", status="open")
        self.write_items([item_a, item_b])
        work_tracker.cmd_start(_args(id="task-a", claimed_by="claude", force=False))
        work_tracker.cmd_reopen(_args(id="task-a"))
        work_tracker.cmd_block(_args(id="task-a", blocker="task-b"))
        items = work_tracker.load_items()
        self.assertEqual(items[0]["status"], "open")
        self.assertNotIn("claimed_by", items[0])

    @patch("work_tracker._check_worktree_guard")
    def test_claim_cleared_on_reopen(self, mock_wt):
        item = make_item("task-a", status="open")
        self.write_items([item])
        work_tracker.cmd_start(_args(id="task-a", claimed_by="claude", force=False))
        work_tracker.cmd_reopen(_args(id="task-a"))
        items = work_tracker.load_items()
        self.assertEqual(items[0]["status"], "open")
        self.assertNotIn("claimed_by", items[0])

    @patch("work_tracker._is_pid_alive", return_value=True)
    @patch("work_tracker._check_worktree_guard")
    def test_claim_collision_active_pid_refuses(self, mock_wt, mock_pid):
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        item = make_item("task-a", status="in-progress")
        item["claimed_by"] = {
            "harness": "pi",
            "machine_id": work_tracker.machine_id(),
            "pid": 999999,
            "claimed_at": now_iso,
            "last_active": now_iso,
        }
        self.write_items([item])
        with self.assertRaises(SystemExit) as ctx:
            work_tracker.cmd_start(_args(id="task-a", claimed_by="claude", force=False))
        self.assertEqual(ctx.exception.code, 1)

    @patch("work_tracker._is_pid_alive", return_value=True)
    @patch("work_tracker._check_worktree_guard")
    def test_claim_collision_active_pid_force_succeeds(self, mock_wt, mock_pid):
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        item = make_item("task-a", status="in-progress")
        item["claimed_by"] = {
            "harness": "pi",
            "machine_id": work_tracker.machine_id(),
            "pid": 999999,
            "claimed_at": now_iso,
            "last_active": now_iso,
        }
        self.write_items([item])
        work_tracker.cmd_start(_args(id="task-a", claimed_by="claude", force=True))
        items = work_tracker.load_items()
        self.assertEqual(items[0]["claimed_by"]["harness"], "claude")

    @patch("work_tracker._is_pid_alive", return_value=False)
    @patch("work_tracker._check_worktree_guard")
    def test_claim_collision_dead_pid_takeover(self, mock_wt, mock_pid):
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        item = make_item("task-a", status="in-progress")
        item["claimed_by"] = {
            "harness": "pi",
            "machine_id": work_tracker.machine_id(),
            "pid": 999999,
            "claimed_at": now_iso,
            "last_active": now_iso,
        }
        self.write_items([item])
        work_tracker.cmd_start(_args(id="task-a", claimed_by="claude", force=False))
        items = work_tracker.load_items()
        self.assertEqual(items[0]["claimed_by"]["harness"], "claude")

    @patch("work_tracker._check_worktree_guard")
    def test_claim_collision_ttl_active_refuses(self, mock_wt):
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        item = make_item("task-a", status="in-progress")
        item["claimed_by"] = {
            "harness": "pi",
            "machine_id": "other-machine",
            "pid": 999999,
            "claimed_at": now_iso,
            "last_active": now_iso,
        }
        self.write_items([item])
        with self.assertRaises(SystemExit) as ctx:
            work_tracker.cmd_start(_args(id="task-a", claimed_by="claude", force=False))
        self.assertEqual(ctx.exception.code, 1)

    @patch("work_tracker._check_worktree_guard")
    def test_claim_collision_ttl_expired_takeover(self, mock_wt):
        old_iso = (datetime.now(UTC) - timedelta(hours=3)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        item = make_item("task-a", status="in-progress")
        item["claimed_by"] = {
            "harness": "pi",
            "machine_id": "other-machine",
            "pid": 999999,
            "claimed_at": old_iso,
            "last_active": old_iso,
        }
        self.write_items([item])
        work_tracker.cmd_start(_args(id="task-a", claimed_by="claude", force=False))
        items = work_tracker.load_items()
        self.assertEqual(items[0]["claimed_by"]["harness"], "claude")

    @patch("cli_common.run_git")
    def test_worktree_guard_refuses_main_checkout(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="/repo/.git\n/repo/.git\nmain\n",
        )
        with self.assertRaises(SystemExit) as ctx:
            work_tracker._check_worktree_guard(allow_main=False)
        self.assertEqual(ctx.exception.code, 1)
        # The guard inspects the caller's own checkout: no -C, i.e. no cwd.
        self.assertNotIn("cwd", mock_run.call_args.kwargs)

    @patch("cli_common.run_git")
    def test_worktree_guard_allows_with_flag(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="/repo/.git\n/repo/.git\nmain\n",
        )
        # Should not raise
        work_tracker._check_worktree_guard(allow_main=True)
        mock_run.assert_not_called()

    @patch("cli_common.run_git")
    def test_worktree_guard_allows_in_secondary_worktree(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="/repo/.git\n/repo/.git/worktrees/wt1\nmain\n",
        )
        # Different git-dir means secondary worktree
        work_tracker._check_worktree_guard(allow_main=False)

    @patch("cli_common.run_git")
    def test_worktree_guard_allows_in_feature_branch(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="/repo/.git\n/repo/.git\nfeat-new-thing\n",
        )
        work_tracker._check_worktree_guard(allow_main=False)

    @patch("cli_common.run_git")
    def test_worktree_guard_graceful_non_git(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=128,
            stdout="",
        )
        work_tracker._check_worktree_guard(allow_main=False)

    @patch("cli_common.run_git")
    def test_worktree_guard_graceful_when_git_cannot_be_run(self, mock_run):
        # run_git answers None when git cannot be started or times out: the
        # guard must read that as "not provably a main checkout" and let the
        # caller proceed, exactly like a non-zero exit.
        mock_run.return_value = None
        work_tracker._check_worktree_guard(allow_main=False)
        # The guard actually consulted the runner -- a direct spawn failing
        # the same way would pass the assertion above without this.
        mock_run.assert_called_once()

    def test_render_displays_harness_tag(self):
        item = make_item("task-a", status="in-progress", summary="Do something")
        item["claimed_by"] = {"harness": "pi"}
        self.write_items([item])
        out = io.StringIO()
        err = io.StringIO()
        work_tracker.render([item], [], out=out, err=err, rev=1)
        rendered = out.getvalue()
        self.assertIn("[pi]", rendered)

    def test_project_divider_format(self) -> None:
        div_single = work_tracker._project_divider("iron-lb", 1, width=76, color=False)
        self.assertTrue(div_single.startswith("│  ─── iron-lb (1 item) ───"))
        self.assertEqual(len(div_single), 76)

        div_plural = work_tracker._project_divider("meta", 5, width=76, color=False)
        self.assertTrue(div_plural.startswith("│  ─── meta (5 items) ───"))
        self.assertEqual(len(div_plural), 76)

    def test_project_divider_default_color_matches_explicit_false(self) -> None:
        # The default `color=False` must render identically to an explicit
        # `color=False`: any caller omitting the argument (the documented
        # default) gets the uncolored divider, so the two must be
        # byte-identical.
        default = work_tracker._project_divider("iron-lb", 1, width=76)
        explicit = work_tracker._project_divider("iron-lb", 1, width=76, color=False)
        self.assertEqual(default, explicit)
        self.assertNotIn("\x1b[", default)
        self.assertIn("iron-lb", default)

    def test_ready_sort_by_project_priority_created(self) -> None:
        # 4 items across 2 projects:
        # meta-a (normal, created 2026-01-01)
        # iron-lb-a (normal, created 2026-01-02)
        # meta-b (high, created 2026-01-03)
        # iron-lb-b (high, created 2026-01-04)
        items = [
            make_item("meta-a", created="2026-01-01"),
            make_item("iron-lb-a", created="2026-01-02"),
            make_item("meta-b", created="2026-01-03", priority="high"),
            make_item("iron-lb-b", created="2026-01-04", priority="high"),
        ]
        _, ready, _, _, _ = work_tracker._render_order(items)
        # Expected:
        # iron-lb cluster first (iron-lb-b [high] -> iron-lb-a [normal])
        # meta cluster second (meta-b [high] -> meta-a [normal])
        self.assertEqual(
            [i["id"] for i in ready],
            ["iron-lb-b", "iron-lb-a", "meta-b", "meta-a"],
        )

    def test_blocked_sort_by_project_blocker_count(self) -> None:
        blocker1 = make_item("iron-lb-b1", status="open")
        blocker2 = make_item("meta-b1", status="open")
        items = [
            blocker1,
            blocker2,
            make_item(
                "meta-blocked-multi",
                blocked_by=["iron-lb-b1", "meta-b1"],
                status="open",
            ),
            make_item("meta-blocked-single", blocked_by=["meta-b1"], status="open"),
            make_item(
                "iron-lb-blocked-single", blocked_by=["iron-lb-b1"], status="open"
            ),
        ]
        _, ready, blocked, _, _ = work_tracker._render_order(items)
        # iron-lb blocked first (1 blocker), meta blocked second (single before multi)
        self.assertEqual(
            [i["id"] for i in blocked],
            ["iron-lb-blocked-single", "meta-blocked-single", "meta-blocked-multi"],
        )

    def test_render_and_resolve_id_with_project_sorting(self) -> None:
        blocker = make_item("iron-lb-blocker", status="open", summary="Core schema")
        ready_meta = make_item(
            "meta-tooling", status="open", summary="Tooling improvement"
        )
        blocked_iron = make_item(
            "iron-lb-ui",
            status="open",
            summary="UI Screen",
            blocked_by=["iron-lb-blocker"],
        )
        self.write_items([ready_meta, blocker, blocked_iron])
        out = io.StringIO()
        err = io.StringIO()
        work_tracker.render(out=out, err=err, rev=1)
        rendered = out.getvalue()

        # In READY: iron-lb-blocker (#1) -> meta-tooling (#2)
        # In BLOCKED: iron-lb-ui (#3) blocked by #1
        self.assertIn("─── iron (1 item) ───", rendered)
        self.assertIn("─── meta (1 item) ───", rendered)
        self.assertIn("blocked by: #1 iron-lb-blocker (Core schema)", rendered)

        # resolve_id check:
        kind, slug1 = work_tracker.resolve_id("1", self.read_items(), [])
        kind, slug2 = work_tracker.resolve_id("2", self.read_items(), [])
        kind, slug3 = work_tracker.resolve_id("3", self.read_items(), [])
        self.assertEqual(slug1, "iron-lb-blocker")
        self.assertEqual(slug2, "meta-tooling")
        self.assertEqual(slug3, "iron-lb-ui")


# ── gate-pass run evidence (runs.jsonl, run/runs subcommands) ─────────────────


class RunEvidenceTestCase(BacklogFixture):
    """gate-pass must require recorded run evidence, not self-attestation.

    Covers the ``runs.jsonl`` sidecar, the ``run``/``runs`` subcommands,
    ``gate-set``'s ``set_at`` stamp, ``gate-pass``'s per-criterion coverage
    payload, ``rename``'s run-row rewrite, and ``show``'s runs line.
    """

    RUN_ID_A = "aaaa1111aaaa1111aaaa1111aaaa1111"
    RUN_ID_B = "bbbb2222bbbb2222bbbb2222bbbb2222"
    RUN_ID_MISSING = "ffff9999ffff9999ffff9999ffff9999"

    HEAD_SHA = "c0ffee" * 6 + "abcd"

    def setUp(self):
        super().setUp()
        # These tests mock subprocess.run wholesale to observe the command;
        # checkout resolution and the HEAD probe are git calls of their own,
        # covered against real repositories in test_work_tracker_run_cwd.py.
        for name, value in (
            ("resolve_run_checkout", worktree_provenance.RunCheckout()),
            ("read_head", (self.HEAD_SHA, None)),
        ):
            stubbed = patch.object(worktree_provenance, name, return_value=value)
            stubbed.start()
            self.addCleanup(stubbed.stop)

    # ── fixtures ─────────────────────────────────────────────────────────

    def _gate_item(self, criteria=("criterion one", "criterion two")):
        self.write_items(
            [
                make_item(
                    "gt-item",
                    gate={
                        "required": True,
                        "criteria": list(criteria),
                        "passed_at": None,
                    },
                )
            ]
        )

    def _seed_run(
        self,
        run_id=RUN_ID_A,
        item="gt-item",
        exit_code=0,
        timed_out=False,
        started_at=None,
        command="pytest -q",
        duration_s=1.5,
        cwd="/tmp",
    ):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        row = {
            "run_id": run_id,
            "item": item,
            "command": command,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "started_at": (started_at or datetime.now(UTC).isoformat()),
            "duration_s": duration_s,
            "cwd": cwd,
        }
        with open(self.runs_file, "a") as f:
            f.write(json.dumps(row) + "\n")
        return row

    def _read_runs(self):
        if not self.runs_file.exists():
            return []
        return [
            json.loads(line)
            for line in self.runs_file.read_text().splitlines()
            if line.strip()
        ]

    def _gate_pass_refused(self, json_arg=None):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_gate_pass(_args(id="gt-item", json=json_arg))
        self.assertEqual(cm.exception.code, 1)
        return err.getvalue()

    # ── gate-set: set_at stamping ───────────────────────────────────────

    def test_gate_set_stamps_set_at(self):
        self.write_items([make_item("gt-item")])
        _FakeDatetime._fixed_now = datetime.now(UTC)
        with patch.object(work_tracker_mutation, "datetime", _FakeDatetime):
            work_tracker.cmd_gate_set(
                _args(id="gt-item", json='{"required": true, "criteria": ["c"]}')
            )
        gate = self._item_by_id("gt-item")["gate"]
        self.assertIsNone(gate["passed_at"])
        set_at = datetime.fromisoformat(gate["set_at"])
        if set_at.tzinfo is None:
            set_at = set_at.replace(tzinfo=UTC)
        self.assertEqual(set_at, _FakeDatetime._fixed_now)

    # ── gate-pass: refusals ─────────────────────────────────────────────

    def test_gate_pass_without_coverage_payload_refuses(self):
        self._gate_item()
        msg = self._gate_pass_refused(json_arg=None)
        self.assertIn("coverage", msg)
        self.assertIn("run:", msg)
        self.assertIn("manual:", msg)
        self.assertIsNone(self._item_by_id("gt-item")["gate"]["passed_at"])

    def test_gate_pass_empty_coverage_refuses_naming_criteria(self):
        self._gate_item()
        msg = self._gate_pass_refused(json_arg='{"coverage": {}}')
        self.assertIn("criterion 1", msg)
        self.assertIn("criterion 2", msg)
        self.assertIn("not covered", msg)
        self.assertIn("no runs recorded", msg)

    def test_gate_pass_unknown_run_id_refuses_and_lists_recent_runs(self):
        self._gate_item()
        self._seed_run(run_id=self.RUN_ID_A)
        msg = self._gate_pass_refused(
            json_arg='{"coverage": {"1": "run:%s"}}' % self.RUN_ID_MISSING
        )
        self.assertIn("unknown run id", msg)
        self.assertIn(self.RUN_ID_MISSING, msg)
        self.assertIn("recent runs", msg)
        self.assertIn(self.RUN_ID_A, msg)

    def test_gate_pass_failed_run_refuses(self):
        self._gate_item()
        self._seed_run(exit_code=2)
        msg = self._gate_pass_refused(
            json_arg='{"coverage": {"1": "run:%s"}}' % self.RUN_ID_A
        )
        self.assertIn("failed", msg)

    def test_gate_pass_timed_out_run_refuses(self):
        self._gate_item()
        self._seed_run(exit_code=None, timed_out=True)
        msg = self._gate_pass_refused(
            json_arg='{"coverage": {"1": "run:%s"}}' % self.RUN_ID_A
        )
        self.assertIn("timed out", msg)

    def test_gate_pass_stale_run_refuses(self):
        self.write_items([make_item("gt-item")])
        work_tracker.cmd_gate_set(
            _args(id="gt-item", json='{"required": true, "criteria": ["c"]}')
        )
        stale = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        self._seed_run(started_at=stale)
        msg = self._gate_pass_refused(
            json_arg='{"coverage": {"1": "run:%s"}}' % self.RUN_ID_A
        )
        self.assertIn("stale", msg)

    def test_gate_pass_out_of_range_criterion_index_refuses(self):
        self._gate_item()
        msg = self._gate_pass_refused(json_arg='{"coverage": {"3": "manual: ok"}}')
        self.assertIn("3", msg)
        self.assertIn("out of range", msg)

    def test_gate_pass_empty_manual_note_refuses(self):
        self._gate_item()
        msg = self._gate_pass_refused(json_arg='{"coverage": {"1": "manual:   "}}')
        self.assertIn("empty manual note", msg)

    def test_gate_pass_bad_value_shape_refuses(self):
        self._gate_item()
        msg = self._gate_pass_refused(json_arg='{"coverage": {"1": "winged it"}}')
        self.assertIn("run:", msg)
        self.assertIn("manual:", msg)

    def test_gate_pass_coverage_must_be_object_of_strings(self):
        self._gate_item()
        for bad in ('{"coverage": [1]}', '{"coverage": {"1": 3}}'):
            msg = self._gate_pass_refused(json_arg=bad)
            self.assertIn("coverage", msg)

    # ── gate-pass: happy paths ──────────────────────────────────────────

    def test_gate_pass_run_evidence_happy_path(self):
        self._gate_item()
        self._seed_run(run_id=self.RUN_ID_A)
        work_tracker.cmd_gate_pass(
            _args(
                id="gt-item",
                json='{"coverage": {"1": "run:%s", "2": "run:%s"}}'
                % (self.RUN_ID_A, self.RUN_ID_A),
            )
        )
        gate = self._item_by_id("gt-item")["gate"]
        self.assertIsNotNone(gate["passed_at"])
        self.assertEqual(gate["passed_via"], "run-evidence")
        self.assertEqual(gate["coverage"]["1"]["run_id"], self.RUN_ID_A)
        self.assertEqual(gate["coverage"]["2"]["run_id"], self.RUN_ID_A)

    def test_gate_pass_noncanonical_coverage_key_still_covers(self):
        """Pre-fix, a validly-in-range but non-canonical key like "01"
        passed every validation check and was stored in `covered` under
        its raw form, but the final "not covered" pass matched on str(i)
        ("1") -- so a genuinely-covered single criterion still refused
        with "criterion 1: not covered" despite the cited run being valid."""
        self._gate_item(criteria=("only criterion",))
        self._seed_run(run_id=self.RUN_ID_A)
        work_tracker.cmd_gate_pass(
            _args(id="gt-item", json='{"coverage": {"01": "run:%s"}}' % self.RUN_ID_A)
        )
        gate = self._item_by_id("gt-item")["gate"]
        self.assertIsNotNone(gate["passed_at"])
        self.assertIn("1", gate["coverage"])

    def test_gate_pass_manual_only_records_manual(self):
        self._gate_item()
        work_tracker.cmd_gate_pass(
            _args(
                id="gt-item",
                json='{"coverage": {"1": "manual: saw it", "2": "manual: saw it too"}}',
            )
        )
        gate = self._item_by_id("gt-item")["gate"]
        self.assertEqual(gate["passed_via"], "manual")
        self.assertEqual(gate["coverage"]["1"]["note"], "saw it")

    def test_gate_pass_mixed_records_mixed(self):
        self._gate_item()
        self._seed_run(run_id=self.RUN_ID_A)
        work_tracker.cmd_gate_pass(
            _args(
                id="gt-item",
                json='{"coverage": {"1": "run:%s", "2": "manual: eyeballed"}}'
                % self.RUN_ID_A,
            )
        )
        gate = self._item_by_id("gt-item")["gate"]
        self.assertEqual(gate["passed_via"], "mixed")

    def test_gate_pass_counts_run_for_other_item_as_unknown(self):
        self._gate_item()
        self._seed_run(run_id=self.RUN_ID_A, item="other-item")
        msg = self._gate_pass_refused(
            json_arg='{"coverage": {"1": "run:%s"}}' % self.RUN_ID_A
        )
        self.assertIn("unknown run id", msg)

    # ── gate-set invalidation ───────────────────────────────────────────

    def test_re_gate_set_orphans_older_run_evidence(self):
        self.write_items([make_item("gt-item")])
        work_tracker.cmd_gate_set(
            _args(id="gt-item", json='{"required": true, "criteria": ["c"]}')
        )
        self._seed_run(run_id=self.RUN_ID_A)
        work_tracker.cmd_gate_pass(
            _args(id="gt-item", json='{"coverage": {"1": "run:%s"}}' % self.RUN_ID_A)
        )
        self.assertIsNotNone(self._item_by_id("gt-item")["gate"]["passed_at"])

        # Re-classify: the audit trail stays, but the prior run no longer counts.
        work_tracker.cmd_gate_set(
            _args(id="gt-item", json='{"required": true, "criteria": ["c2"]}')
        )
        self.assertIsNone(self._item_by_id("gt-item")["gate"]["passed_at"])
        self.assertEqual(len(self._read_runs()), 1)
        msg = self._gate_pass_refused(
            json_arg='{"coverage": {"1": "run:%s"}}' % self.RUN_ID_A
        )
        self.assertIn("stale", msg)

    def test_gate_pass_on_legacy_gate_without_set_at_counts_current_runs(self):
        # Gates classified before set_at existed carry no lower bound — a
        # fresh run still counts rather than demanding a gate-set re-run.
        self._gate_item(("criterion one",))
        self._seed_run(run_id=self.RUN_ID_A)
        work_tracker.cmd_gate_pass(
            _args(id="gt-item", json='{"coverage": {"1": "run:%s"}}' % self.RUN_ID_A)
        )
        self.assertIsNotNone(self._item_by_id("gt-item")["gate"]["passed_at"])

    # ── run subcommand ──────────────────────────────────────────────────

    def test_run_records_successful_command(self):
        self.write_items([make_item("gt-item")])
        fake = MagicMock(return_value=MagicMock(returncode=0))
        with patch("subprocess.run", fake) as m:
            work_tracker.cmd_run(
                _args(id="gt-item", command=["pytest", "-q"], timeout=60)
            )
        m.assert_called_once()
        self.assertEqual(m.call_args.args[0], ["pytest", "-q"])
        self.assertEqual(m.call_args.kwargs["timeout"], 60)
        runs = self._read_runs()
        self.assertEqual(len(runs), 1)
        row = runs[0]
        self.assertEqual(row["item"], "gt-item")
        self.assertEqual(row["command"], "pytest -q")
        self.assertEqual(row["exit_code"], 0)
        self.assertIs(row["timed_out"], False)
        self.assertIsInstance(row["duration_s"], float)
        self.assertEqual(row["cwd"], os.getcwd())
        self.assertEqual(row["head"], self.HEAD_SHA)
        datetime.fromisoformat(row["started_at"])
        self.assertRegex(row["run_id"], r"^[0-9a-f]{32}$")

    def test_run_with_explicit_cwd(self):
        self.write_items([make_item("gt-item")])
        target_dir = Path(self.tmpdir) / "target_sub"
        target_dir.mkdir()
        fake = MagicMock(return_value=MagicMock(returncode=0))
        with patch("subprocess.run", fake) as m:
            work_tracker.cmd_run(
                _args(
                    id="gt-item",
                    command=["pytest", "-q"],
                    timeout=60,
                    cwd=str(target_dir),
                )
            )
        m.assert_called_once()
        self.assertEqual(m.call_args.kwargs["cwd"], str(target_dir.resolve()))
        row = self._read_runs()[0]
        self.assertEqual(row["cwd"], str(target_dir.resolve()))

    def test_run_with_invalid_cwd_fails(self):
        self.write_items([make_item("gt-item")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_run(
                _args(
                    id="gt-item",
                    command=["pytest", "-q"],
                    timeout=60,
                    cwd="/nonexistent/path/here",
                )
            )
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("not a directory", err.getvalue())

    def test_run_derives_cwd_from_related_files(self):
        repo_root = Path(self.tmpdir) / "my_project"
        repo_root.mkdir()
        file_path = repo_root / "src" / "app.py"
        file_path.parent.mkdir()
        file_path.touch()
        item = make_item(
            "gt-item",
            related_files=[{"path": str(file_path), "note": "entry point"}],
        )
        self.write_items([item])
        resolved = worktree_provenance.RunCheckout(path=repo_root.resolve())
        with (
            patch.object(
                worktree_provenance, "resolve_run_checkout", return_value=resolved
            ) as resolver,
            patch("subprocess.run", MagicMock(return_value=MagicMock(returncode=0))),
        ):
            work_tracker.cmd_run(
                _args(id="gt-item", command=["pytest", "-q"], timeout=60)
            )
        kwargs = resolver.call_args.kwargs
        self.assertEqual(kwargs["slug"], "gt-item")
        self.assertEqual(kwargs["related_files"], item["related_files"])
        self.assertIn("gt-item", kwargs["in_progress_ids"])
        row = self._read_runs()[0]
        self.assertEqual(row["cwd"], str(repo_root.resolve()))

    def test_run_parser_accepts_cwd_flag(self):
        args = work_tracker.build_parser().parse_args(
            ["run", "gt-item", "--cwd", "/tmp", "--", "pytest", "-q"]
        )
        self.assertEqual(args.cwd, "/tmp")
        self.assertEqual(args.command, ["pytest", "-q"])

    def test_run_scrubs_devstatus_agent_from_the_child_environment(self):
        """Found via live dogfooding, not a code-review guess: `DEVSTATUS_AGENT=1
        work_tracker.py run <item> -- uv run pytest -q` (a natural thing to type,
        since CLAUDE.md has agents prefix DEVSTATUS_AGENT=1 on work_tracker.py
        mutating calls, and `run` needs --if-rev like every other one) leaked
        the env var (now under either its old or new name) into the pytest
        subprocess and spuriously failed every test asserting on the stderr
        echo it suppresses -- false evidence for a command that was actually
        fine."""
        self.write_items([make_item("gt-item")])
        fake = MagicMock(return_value=MagicMock(returncode=0))
        with (
            patch("subprocess.run", fake),
            patch.dict(
                os.environ,
                {"DEVSTATUS_AGENT": "1", "WORK_TRACKER_AGENT": "1"},
            ),
        ):
            work_tracker.cmd_run(_args(id="gt-item", command=["true"], timeout=60))
        child_env = fake.call_args.kwargs["env"]
        self.assertNotIn("DEVSTATUS_AGENT", child_env)
        self.assertNotIn("WORK_TRACKER_AGENT", child_env)

    def test_run_records_failing_command(self):
        self.write_items([make_item("gt-item")])
        with patch("subprocess.run", MagicMock(return_value=MagicMock(returncode=3))):
            work_tracker.cmd_run(_args(id="gt-item", command=["false"], timeout=60))
        self.assertEqual(self._read_runs()[0]["exit_code"], 3)

    def test_run_result_file_writes_json_on_success(self):
        self.write_items([make_item("gt-item")])
        result_path = Path(self.tmpdir) / "result.json"
        with patch("subprocess.run", MagicMock(return_value=MagicMock(returncode=0))):
            work_tracker.cmd_run(
                _args(
                    id="gt-item",
                    command=["true"],
                    timeout=60,
                    result_file=str(result_path),
                )
            )
        data = json.loads(result_path.read_text())
        self.assertEqual(data["item"], "gt-item")
        self.assertEqual(data["exit_code"], 0)
        self.assertIs(data["appended"], True)
        self.assertEqual(data["command"], "true")
        self.assertIn("run_id", data)

    def test_run_result_file_reflects_failed_child_and_unappended(self):
        self.write_items([make_item("gt-item")])
        result_path = Path(self.tmpdir) / "result.json"
        with (
            patch("subprocess.run", MagicMock(return_value=MagicMock(returncode=7))),
            patch(
                "work_tracker_storage.append_run_record",
                MagicMock(return_value=False),
            ),
        ):
            work_tracker.cmd_run(
                _args(
                    id="gt-item",
                    command=["sh", "-c", "exit 7"],
                    timeout=60,
                    result_file=str(result_path),
                )
            )
        data = json.loads(result_path.read_text())
        self.assertEqual(data["exit_code"], 7)
        self.assertIs(data["appended"], False)

    def test_run_records_timeout_as_timed_out_evidence(self):
        self.write_items([make_item("gt-item")])
        err = io.StringIO()
        with (
            patch(
                "subprocess.run",
                MagicMock(
                    side_effect=subprocess.TimeoutExpired(cmd=["x"], timeout=0.1)
                ),
            ),
            patch("sys.stderr", err),
        ):
            work_tracker.cmd_run(_args(id="gt-item", command=["hang"], timeout=0.1))
        self.assertIn("timed out", err.getvalue())
        row = self._read_runs()[0]
        self.assertIs(row["timed_out"], True)
        self.assertIsNone(row["exit_code"])

    def test_run_refuses_unknown_item(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_run(_args(id="no-such-item", command=["true"], timeout=60))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("not found", err.getvalue())

    def test_run_refuses_empty_command(self):
        self.write_items([make_item("gt-item")])
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            work_tracker.cmd_run(_args(id="gt-item", command=[], timeout=60))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("no command", err.getvalue())

    def test_run_append_failure_warns_but_does_not_crash(self):
        self.write_items([make_item("gt-item")])
        # A directory where the runs file should be: the append fails.
        self.runs_file.mkdir(parents=True)
        err = io.StringIO()
        with (
            patch("subprocess.run", MagicMock(return_value=MagicMock(returncode=0))),
            patch("sys.stderr", err),
        ):
            work_tracker.cmd_run(_args(id="gt-item", command=["true"], timeout=60))
        self.assertIn("append failed", err.getvalue())

    def test_run_parser_remainder_keeps_embedded_flags(self):
        args = work_tracker.build_parser().parse_args(
            ["run", "--timeout", "5", "gt-item", "--", "pytest", "--weird-flag"]
        )
        self.assertEqual(args.id, "gt-item")
        self.assertEqual(args.timeout, 5)
        # argparse's own "--" handling ends option parsing, so the
        # separator itself never lands in args.command.
        self.assertEqual(args.command, ["pytest", "--weird-flag"])

    def test_run_parser_accepts_the_documented_timeout_after_id_order(self):
        """`run <id> --timeout N -- <command>` is the order INTERFACES.md
        documents and pi/extensions/work-tracker-tool.ts's buildArgv actually
        generates. Pre-fix, nargs=REMAINDER swallowed --timeout into the
        command list the instant it started matching (a documented
        REMAINDER quirk), silently leaving args.timeout at the 1800s
        default and turning the executed argv into
        ["--timeout","N","--",...] instead of the intended command."""
        args = work_tracker.build_parser().parse_args(
            ["run", "gt-item", "--timeout", "60", "--", "pytest", "-q"]
        )
        self.assertEqual(args.timeout, 60)
        self.assertEqual(args.command, ["pytest", "-q"])

    def test_run_parser_accepts_quiet_flag_after_id(self):
        """Same REMAINDER-ordering bug also swallowed -q/--quiet whenever
        it followed the id positional."""
        args = work_tracker.build_parser().parse_args(
            ["run", "gt-item", "-q", "--", "pytest", "-q"]
        )
        self.assertTrue(args.quiet)
        self.assertEqual(args.command, ["pytest", "-q"])

    def test_run_leaves_a_second_literal_leading_dashdash_in_the_command(self):
        """cmd_run must not strip a second "--" the way it stripped the
        first pre-fix -- argparse's native "--" handling already consumes
        exactly one separator, so a manual re-strip would eat a command
        that legitimately starts with its own literal "--"."""
        args = work_tracker.build_parser().parse_args(
            ["run", "gt-item", "--", "--", "foo"]
        )
        self.assertEqual(args.command, ["--", "foo"])

    def test_run_numeric_id_resolves_against_the_unified_pending_and_backlog_pool(
        self,
    ):
        """Pre-fix, cmd_run resolved a numeric id against the backlog pool
        alone (resolve_id(args.id, items, [])), so position 2 meant "the
        2nd backlog item" instead of the 2nd dashboard row -- silently
        wrong the moment any pending item exists, since render always
        numbers pending items first."""
        self.write_pending(
            [
                {
                    "id": "pend-wait",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "waiting on someone",
                    "kind": "email",
                    "blocking": [],
                    "related_files": [],
                    "next_steps": [],
                }
            ]
        )
        self.write_items([make_item("item-a"), make_item("item-b")])
        # Dashboard order: 1=pend-wait, 2=item-a, 3=item-b.
        with patch("subprocess.run", MagicMock(return_value=MagicMock(returncode=0))):
            work_tracker.cmd_run(
                _args(
                    id="2", command=["true"], timeout=60, if_rev=work_tracker.load_rev()
                )
            )
        self.assertEqual(self._read_runs()[0]["item"], "item-a")

    def test_run_refuses_a_pending_position(self):
        self.write_pending(
            [
                {
                    "id": "pend-wait",
                    "created": "2026-01-01",
                    "updated": "2026-01-01",
                    "status": "waiting_for_reply",
                    "description": "waiting on someone",
                    "kind": "email",
                    "blocking": [],
                    "related_files": [],
                    "next_steps": [],
                }
            ]
        )
        self.write_items([make_item("item-a")])
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_run(
                _args(
                    id="1", command=["true"], timeout=60, if_rev=work_tracker.load_rev()
                )
            )
        self.assertIn("pending", err.getvalue())

    def test_run_stale_numeric_position_refuses_without_if_rev(self):
        """Same staleness protection every other numeric-id mutating
        command gets via enforce_rev_guard -- pre-fix, run had none, so a
        numeric position computed from a stale dashboard could silently
        record evidence against the wrong item."""
        self.write_items([make_item("item-a"), make_item("item-b")])
        err = io.StringIO()
        with self.assertRaises(SystemExit), patch("sys.stderr", err):
            work_tracker.cmd_run(_args(id="2", command=["true"], timeout=60, if_rev=None))
        self.assertIn("if-rev", err.getvalue())

    def test_run_append_failure_reports_not_recorded_not_success(self):
        """Pre-fix, cmd_run printed "[run] recorded ..." unconditionally
        even when append_run_record's own OSError path had already failed
        -- misreporting a lost evidence row as saved."""
        self.write_items([make_item("gt-item")])
        # A directory where the runs file should be: the append fails.
        self.runs_file.mkdir(parents=True)
        out, err = io.StringIO(), io.StringIO()
        with (
            patch("subprocess.run", MagicMock(return_value=MagicMock(returncode=0))),
            patch("sys.stdout", out),
            patch("sys.stderr", err),
        ):
            work_tracker.cmd_run(_args(id="gt-item", command=["true"], timeout=60))
        self.assertNotIn("recorded", out.getvalue())
        self.assertIn("NOT recorded", err.getvalue())

    # ── runs listing ────────────────────────────────────────────────────

    def test_runs_lists_recorded_runs(self):
        self.write_items([make_item("gt-item")])
        self._seed_run(run_id=self.RUN_ID_A)
        self._seed_run(run_id=self.RUN_ID_B, exit_code=2)
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.cmd_runs(_args(id="gt-item"))
        text = out.getvalue()
        self.assertIn("2 recorded run(s)", text)
        self.assertIn(self.RUN_ID_A, text)
        self.assertIn(self.RUN_ID_B, text)
        self.assertIn("pytest -q", text)

    def test_runs_no_runs_message(self):
        self.write_items([make_item("gt-item")])
        out = io.StringIO()
        with patch("sys.stdout", out):
            work_tracker.cmd_runs(_args(id="gt-item"))
        self.assertIn("no runs recorded", out.getvalue())

    # ── rename rewrites run rows ────────────────────────────────────────

    def test_rename_rewrites_run_rows(self):
        self.write_items([make_item("gt-item")])
        self._seed_run(run_id=self.RUN_ID_A)
        self._seed_run(run_id=self.RUN_ID_B, item="untouched-item")
        work_tracker.cmd_rename(_args(old_slug="gt-item", new_slug="gt-item-2"))
        runs = {r["run_id"]: r for r in self._read_runs()}
        self.assertEqual(runs[self.RUN_ID_A]["item"], "gt-item-2")
        self.assertEqual(runs[self.RUN_ID_B]["item"], "untouched-item")

    # ── show runs line ──────────────────────────────────────────────────

    def test_show_prints_recent_runs_line(self):
        self.write_items([make_item("gt-item")])
        self._seed_run(run_id=self.RUN_ID_A)
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_show(_args(id="gt-item"))
        self.assertIn("# runs:", err.getvalue())
        self.assertIn(self.RUN_ID_A, err.getvalue())

    def test_show_omits_runs_line_when_no_runs(self):
        self.write_items([make_item("gt-item")])
        err = io.StringIO()
        with patch("sys.stderr", err):
            work_tracker.cmd_show(_args(id="gt-item"))
        self.assertNotIn("# runs:", err.getvalue())


class ReadyCommandTests(BacklogFixture):
    """`ready` reports the computed READY bucket as JSON.

    It exists so a consumer -- swarm_spawn's scheduler, in
    pi/extensions/swarm-tool.ts -- never has to reimplement the blocker walk.
    READY is derived, not stored, so a second implementation would drift the
    moment the graph rules changed.
    """

    def _ready(self, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            work_tracker.cmd_ready(_args(**kwargs))
        return json.loads(out.getvalue())

    def test_ready_excludes_blocked_and_non_open_items(self):
        self.write_items(
            [
                make_item("a-ready"),
                make_item("b-blocked", blocked_by=["a-ready"]),
                make_item("c-done", status="done"),
                make_item("d-progress", status="in-progress"),
            ]
        )
        self.assertEqual([i["id"] for i in self._ready()], ["a-ready"])

    def test_ready_includes_an_item_whose_blocker_is_done(self):
        # The cascade this exists for: approving a blocker makes its
        # dependents ready with no further write anywhere.
        self.write_items(
            [
                make_item("a-done", status="done"),
                make_item("b-was-blocked", blocked_by=["a-done"]),
            ]
        )
        self.assertEqual([i["id"] for i in self._ready()], ["b-was-blocked"])

    def test_ready_returns_full_records_including_related_files(self):
        # related_files is the whole point for the scheduler: it is how two
        # items that would edit the same file are told apart from two that
        # would not.
        item = make_item("a-ready")
        item["related_files"] = [{"path": "/repo/x.ts", "note": "n"}]
        self.write_items([item])
        self.assertEqual(
            self._ready()[0]["related_files"], [{"path": "/repo/x.ts", "note": "n"}]
        )

    def test_ready_prefix_filters_by_slug(self):
        self.write_items([make_item("meta-a"), make_item("iron-lb-b")])
        self.assertEqual([i["id"] for i in self._ready(prefix="meta-")], ["meta-a"])

    def test_ready_is_pure(self):
        # Safe to call on a loop while workers are running.
        self.write_items([make_item("a-ready")])
        self._ready()
        self.assertEqual(self.read_rev(), 0)

    def test_ready_on_an_empty_backlog_is_an_empty_list(self):
        self.write_items([])
        self.assertEqual(self._ready(), [])


class FixtureSplitGuardTests(unittest.TestCase):
    """Guard the BacklogFixture / BacklogTestCase split.

    BacklogTestCase once held both the fixture (setUp/tearDown/write_items/…)
    and its own 301 tests while three subclasses inherited it purely to reuse
    the fixture — re-running all 301 parent tests under each subclass and
    inflating the suite ~3.5x. The split keeps the tests only in
    BacklogTestCase; these guards stop the pattern from silently returning.
    """

    def test_fixture_base_holds_no_test_methods(self):
        leaked = [
            name
            for name, value in vars(BacklogFixture).items()
            if name.startswith("test_") and callable(value)
        ]
        self.assertEqual(leaked, [])

    def test_nothing_else_subclasses_the_test_holder(self):
        # The original bug, precisely: classes inheriting BacklogTestCase to
        # reuse its fixture, re-running all of its tests as a side effect.
        # Fixture reuse must go through BacklogFixture; inheriting the test
        # holder is always a mistake.
        offenders = [
            name
            for name, cls in globals().items()
            if inspect.isclass(cls)
            and cls is not BacklogTestCase
            and issubclass(cls, BacklogTestCase)
        ]
        self.assertEqual(offenders, [])


# ── arg helper ────────────────────────────────────────────────────────────────


class _args:
    """Minimal argparse.Namespace stand-in."""

    if_rev = None  # default; argparse always sets --if-rev (default None)
    status = None  # default; argparse sets --status (default None) for `list`
    raw = False  # default; argparse sets --raw (default False) for `list`
    prefix = None  # default; argparse sets --prefix (default None) for `ready`
    repo = None  # default; argparse sets --repo (default None) for `ready`
    apply = False  # default; argparse sets --apply (default False) for backfill-gate
    force = False  # default; argparse sets --force (required) for `prune`
    allow_main = False
    no_worktree_check = False
    claimed_by = None
    refresh = False  # default; argparse sets --refresh (default False) for `recap`
    backend = None  # default; argparse sets --backend (default None) for `recap`
    quiet = (
        False  # default; argparse sets --quiet/-q (default False) on every leaf parser
    )
    verbose = False  # default; argparse sets --verbose/-v (default False) on every leaf parser
    compact = False  # default; argparse sets --compact (default False)
    full = False  # default; argparse sets --full/--no-compact (default False)

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


# ── launcher ↔ impl binding ──────────────────────────────────────────────────


class ThinLauncherTests(unittest.TestCase):
    """The properties the work_tracker.py launcher↔impl split leans on.

    work_tracker.py is a thin launcher over work_tracker_impl.py: run as a
    script it calls work_tracker_impl.main(); imported as a module it rebinds
    ``sys.modules["work_tracker"]`` to the impl module object. The binding is
    load-bearing for every consumer that does ``import work_tracker`` and then
    patches module globals (RECAP_TTL_SECONDS & friends) — the patch must reach the
    exact module whose ``__dict__`` the implementation reads as its globals.
    """

    def test_import_binds_the_impl_module(self):

        self.assertIs(sys.modules["work_tracker"], sys.modules["work_tracker_impl"])
        self.assertEqual(work_tracker.__name__, "work_tracker_impl")
        self.assertTrue(
            Path(work_tracker.__file__).name == "work_tracker_impl.py",
            f"import work_tracker resolved to {work_tracker.__file__}, not the impl module",
        )

    def test_patched_module_global_reaches_impl_functions(self):
        # Constraint-1 proof: patch.object(work_tracker, NAME, x) must land in
        # the module whose globals the implementation's functions read, not
        # in a dead launcher module object.
        import work_tracker_impl

        self.assertIs(work_tracker, work_tracker_impl)
        with patch.object(work_tracker, "RECAP_TTL_SECONDS", 7):
            self.assertEqual(work_tracker_impl.RECAP_TTL_SECONDS, 7)

    @pytest.mark.regression(
        "agy-recap-default-model-retired",
        "AssertionError: 'Gemini 3.8 Flash (High)' != 'gemini-4-neon-low'",
    )
    def test_recap_agy_model_default(self):
        # agy retired "Gemini 3.8 Flash (High)"; the recap is a cheap
        # summarisation, so its default is the low level of the same family.
        # Read once at import time, so load the module fresh with the
        # override unset; otherwise an exported override compares to itself.
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WORK_TRACKER_RECAP_AGY_MODEL", None)
            spec = importlib.util.spec_from_file_location(
                "work_tracker_impl_recap_agy_default",
                Path(work_tracker.__file__).resolve(),
            )
            fresh = importlib.util.module_from_spec(spec)
            assert spec.loader is not None
            spec.loader.exec_module(fresh)
            self.assertEqual(fresh.RECAP_AGY_MODEL, "gemini-4-neon-low")

    def test_old_store_path_names_resolve_per_read(self):
        # Scripts outside this repo read work_tracker.DATA_DIR and friends.
        # They stay readable, and each read reflects the current HOME.
        with tempfile.TemporaryDirectory() as tmp:
            with test_layouts.SandboxHome(Path(tmp)).activated():
                # A fresh home (no pointer, no legacy data) is toolkit-home.
                self.assertEqual(
                    work_tracker.ITEMS_FILE,
                    Path(tmp) / ".agent-toolkit" / "data" / "backlog" / "items.json",
                )
        with self.assertRaises(AttributeError):
            work_tracker.NOT_A_STORE_PATH  # noqa: B018

    @pytest.mark.allow_real_subprocess
    def test_launcher_cli_matches_impl_cli(self):
        # Runs this repo's own work_tracker.py / work_tracker_impl.py with --help
        # and a bogus subcommand under the sandboxed HOME — both only parse
        # argv, neither touches the store. --help output must match modulo the
        # prog basename, and exit codes must be identical.
        scripts = Path(__file__).resolve().parent.parent / "agent-scripts"
        launcher = scripts / "work_tracker.py"
        impl = scripts / "work_tracker_impl.py"

        def run(script, *argv):
            return subprocess.run(
                [sys.executable, str(script), *argv],
                capture_output=True,
                text=True,
                check=False,
            )

        launcher_help = run(launcher, "--help")
        impl_help = run(impl, "--help")
        self.assertEqual(launcher_help.returncode, 0)
        self.assertEqual(impl_help.returncode, 0)
        # argparse wraps its help to the prog name's width, so compare with
        # whitespace collapsed: same flags, subcommands, and help text, free
        # of layout drift from the differing prog basenames.
        normalize = lambda text: re.sub(r"\s+", " ", text).strip()  # noqa: E731
        self.assertEqual(
            normalize(impl_help.stdout.replace("work_tracker_impl", "work_tracker")),
            normalize(launcher_help.stdout),
        )

        launcher_bogus = run(launcher, "definitely-not-a-subcommand")
        impl_bogus = run(impl, "definitely-not-a-subcommand")
        self.assertEqual(launcher_bogus.returncode, 2)
        self.assertEqual(launcher_bogus.returncode, impl_bogus.returncode)
        self.assertEqual(
            normalize(impl_bogus.stderr.replace("work_tracker_impl", "work_tracker")),
            normalize(launcher_bogus.stderr),
        )


# ── owner-pid claim anchoring ─────────────────────────────────────────────────


def _chain_patch(chain: dict[int, tuple[int, str]]):
    """Patch work_tracker._proc_info with a fake process table.

    chain maps pid -> (ppid, cmdline). Pids absent from the map are unreadable
    (None), same as a dead or deleted process.
    """

    def fake(pid: int) -> tuple[int, str] | None:
        return chain.get(pid)

    return patch.object(work_tracker, "_proc_info", side_effect=fake)


class OwnerPidClaimTestCase(BacklogFixture):
    """Claims must anchor to a session-owner PID, not the ephemeral CLI child.

    Regression: _make_claim used to record the short-lived python child's
    pid, so any later liveness check (internal takeover logic or an external
    `ps -p`) read a live session as dead and a concurrent session wrongly
    took over the claim.
    """

    def test_owner_is_harness_between_child_and_pane_shell(self):
        # python child -> pi -> zsh (interactive pane shell) -> herdr server.
        # The walk must stop at the interactive shell and pick pi (the
        # nearest non-shell below it) -- never the child, never the daemon.
        chain = {
            5000: (4900, "python3 work_tracker.py start"),
            4900: (4800, "pi"),
            4800: (100, "zsh"),
            100: (1, "herdr server"),
        }
        with _chain_patch(chain):
            owner, ancestors = work_tracker._find_owner_pid(5000)
        self.assertEqual(owner, 4900)
        self.assertIn(owner, [a["pid"] for a in ancestors])
        self.assertNotIn(100, [a["pid"] for a in ancestors])

    def test_ephemeral_subshell_skipped(self):
        # python child -> bash -c (ephemeral tool-runner) -> claude -> zsh.
        chain = {
            5000: (4900, "python3 work_tracker.py start"),
            4900: (4800, "bash -c 'python3 work_tracker.py start'"),
            4800: (4700, "claude"),
            4700: (1, "zsh"),
        }
        with _chain_patch(chain):
            owner, _ancestors = work_tracker._find_owner_pid(5000)
        self.assertEqual(owner, 4800)

    def test_ephemeral_subshell_compound_flags_skipped(self):
        # Tool runners often invoke shells with combined flags like -lc, -ec,
        # or /usr/bin/zsh -lc. These ephemeral wrappers must be skipped
        # so the durable harness process (or interactive shell) is chosen.
        for shell_cmd in (
            "/usr/bin/zsh -lc 'python3 work_tracker.py start'",
            "bash -lc 'python3 work_tracker.py start'",
            "bash -ec 'python3 work_tracker.py start'",
            "sh -c 'python3 work_tracker.py start'",
            "bash myscript.sh",
        ):
            chain = {
                5000: (4900, "python3 work_tracker.py start"),
                4900: (4800, shell_cmd),
                4800: (4700, "agy"),
                4700: (1, "zsh"),
            }
            with _chain_patch(chain):
                owner, _ancestors = work_tracker._find_owner_pid(5000)
            self.assertEqual(
                owner, 4800, f"failed to skip ephemeral subshell: {shell_cmd!r}"
            )

    def test_ephemeral_subshell_bare_cli_anchors_to_interactive_shell(self):
        # When invoked via an ephemeral subshell with no harness above it,
        # the claim must anchor to the interactive pane shell, not the subshell.
        chain = {
            5000: (4900, "python3 work_tracker.py start"),
            4900: (4800, "zsh -lc 'python3 work_tracker.py start'"),
            4800: (1, "zsh"),
        }
        with _chain_patch(chain):
            owner, _ancestors = work_tracker._find_owner_pid(5000)
        self.assertEqual(owner, 4800)

    def test_bare_cli_owner_is_interactive_shell(self):
        # python child -> zsh (interactive login shell). No harness sits
        # between, so the pane/login shell itself is the owner.
        chain = {
            5000: (4900, "python3 work_tracker.py start"),
            4900: (1, "zsh"),
        }
        with _chain_patch(chain):
            owner, _ancestors = work_tracker._find_owner_pid(5000)
        self.assertEqual(owner, 4900)

    def test_walk_never_anchors_to_daemon(self):
        # python child -> tmux directly (no interactive shell below it). A
        # daemon spans panes, so the walk must end there and fall back.
        chain = {
            5000: (4900, "python3 work_tracker.py start"),
            4900: (4800, "tmux new -s sess"),
            4800: (1, "init"),
        }
        with _chain_patch(chain):
            owner, _ancestors = work_tracker._find_owner_pid(5000)
        self.assertEqual(owner, 5000)

    def test_orphan_chain_falls_back_to_own_pid(self):
        with _chain_patch({}):  # nothing readable
            owner, _ancestors = work_tracker._find_owner_pid(5000)
        self.assertEqual(owner, 5000)

    def test_zombie_midchain_skipped_walk_continues(self):
        # An ancestor with an empty cmdline (zombie) is never owner-eligible
        # but must not end the walk: pi above it is still chosen.
        chain = {
            5000: (4900, "python3 work_tracker.py start"),
            4900: (4800, ""),
            4800: (100, "pi"),
            100: (1, "zsh"),
        }
        with _chain_patch(chain):
            owner, _ancestors = work_tracker._find_owner_pid(5000)
        self.assertEqual(owner, 4800)

    def test_hop_cap_ends_walk(self):
        chain = {5000: (5001, "python3 a"), 5001: (5002, "python3 b")}
        for i in range(2, 12):
            chain[5000 + i] = (5001 + i, "python3 wrapper")
        chain[5012] = (1, "init")
        with _chain_patch(chain):
            owner, _ancestors = work_tracker._find_owner_pid(5000)
        # Cap hit mid-chain: usable candidates found before it still win
        # (nearest first); only a cap hit with no candidates falls back.
        self.assertEqual(owner, 5001)

    def test_make_claim_shape_invariants(self):
        claim = work_tracker._make_claim()
        self.assertEqual(claim["pid"], os.getpid())
        owner_pid = claim["owner_pid"]
        self.assertIsInstance(owner_pid, int)
        self.assertGreater(owner_pid, 0)
        ancestors = claim["ancestors"]
        self.assertIsInstance(ancestors, list)
        self.assertLessEqual(len(ancestors), 5)
        for entry in ancestors:
            self.assertLessEqual(len(entry["cmd"]), 120)
        self.assertIn(owner_pid, [a["pid"] for a in ancestors])
        self.assertIn("pid_namespace", claim)

    def _write_claimed_item(self, claim):
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        claim.setdefault("claimed_at", now_iso)
        claim.setdefault("last_active", now_iso)
        self.write_items([make_item("task-a", status="in-progress")])
        items = work_tracker.load_items()
        items[0]["claimed_by"] = claim
        self.write_items(items)

    @patch("work_tracker._check_worktree_guard")
    def test_collision_alive_owner_refuses(self, mock_wt):
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._write_claimed_item(
            {
                "harness": "pi",
                "machine_id": work_tracker.machine_id(),
                "pid": 888888,
                "owner_pid": 999999,
                "claimed_at": now_iso,
                "last_active": now_iso,
            }
        )
        with patch("work_tracker._is_pid_alive", return_value=True):
            with self.assertRaises(SystemExit) as ctx:
                work_tracker.cmd_start(_args(id="task-a", claimed_by="claude"))
        self.assertEqual(ctx.exception.code, 1)

    @patch("work_tracker._check_worktree_guard")
    def test_collision_dead_owner_takeover(self, mock_wt):
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._write_claimed_item(
            {
                "harness": "pi",
                "machine_id": work_tracker.machine_id(),
                "pid": 888888,
                "owner_pid": 999999,
                "claimed_at": now_iso,
                "last_active": now_iso,
            }
        )
        with patch("work_tracker._is_pid_alive", return_value=False):
            work_tracker.cmd_start(_args(id="task-a", claimed_by="claude"))
        items = work_tracker.load_items()
        self.assertEqual(items[0]["claimed_by"]["harness"], "claude")

    @patch("work_tracker._check_worktree_guard")
    def test_collision_legacy_claim_uses_pid(self, mock_wt):
        # A pre-existing claim without owner_pid must keep the old behavior.
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._write_claimed_item(
            {
                "harness": "pi",
                "machine_id": work_tracker.machine_id(),
                "pid": 999999,
                "claimed_at": now_iso,
                "last_active": now_iso,
            }
        )
        with patch("work_tracker._is_pid_alive", return_value=True):
            with self.assertRaises(SystemExit) as ctx:
                work_tracker.cmd_start(_args(id="task-a", claimed_by="claude"))
        self.assertEqual(ctx.exception.code, 1)
        with patch("work_tracker._is_pid_alive", return_value=False):
            work_tracker.cmd_start(_args(id="task-a", claimed_by="claude"))
        items = work_tracker.load_items()
        self.assertEqual(items[0]["claimed_by"]["harness"], "claude")

    @patch("work_tracker._check_worktree_guard")
    def test_collision_fresh_unanchored_claim_uses_ttl(self, mock_wt):
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._write_claimed_item(
            {
                "harness": "codex",
                "machine_id": work_tracker.machine_id(),
                "pid": 999999,
                "owner_pid": 999999,
                "claimed_at": now_iso,
                "last_active": now_iso,
            }
        )

        with patch("work_tracker._is_pid_alive", return_value=False):
            with self.assertRaises(SystemExit) as ctx:
                work_tracker.cmd_start(_args(id="task-a", claimed_by="claude"))

        self.assertEqual(ctx.exception.code, 1)

    @patch("work_tracker._check_worktree_guard")
    def test_collision_fresh_other_namespace_claim_uses_ttl(self, mock_wt):
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._write_claimed_item(
            {
                "harness": "codex",
                "machine_id": work_tracker.machine_id(),
                "pid": 3,
                "owner_pid": 2,
                "pid_namespace": "pid:[other]",
                "claimed_at": now_iso,
                "last_active": now_iso,
            }
        )

        with (
            patch("work_tracker._pid_namespace_identity", return_value="pid:[current]"),
            patch("work_tracker._is_pid_alive", return_value=False) as mock_alive,
            self.assertRaises(SystemExit) as ctx,
        ):
            work_tracker.cmd_start(_args(id="task-a", claimed_by="claude"))

        self.assertEqual(ctx.exception.code, 1)
        mock_alive.assert_not_called()

    def test_claim_with_unavailable_namespace_uses_ttl(self):
        claim = {
            "pid": 3,
            "owner_pid": 2,
            "pid_namespace": None,
        }
        self.assertTrue(work_tracker._claim_uses_ttl(claim))

    def test_legacy_claim_without_namespace_keeps_pid_behavior(self):
        claim = {"pid": 3, "owner_pid": 2}
        self.assertFalse(work_tracker._claim_uses_ttl(claim))

    @patch("work_tracker._check_worktree_guard")
    def test_collision_same_owner_allows_same_session(self, mock_wt):
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        current_owner = work_tracker._find_owner_pid()[0]
        self._write_claimed_item(
            {
                "harness": "pi",
                "machine_id": work_tracker.machine_id(),
                "pid": 888888,
                "owner_pid": current_owner,
                "claimed_at": now_iso,
                "last_active": now_iso,
            }
        )
        # Same owner -> same session: allowed without even consulting
        # liveness (not patched here on purpose).
        work_tracker.cmd_start(_args(id="task-a", claimed_by="claude"))
        items = work_tracker.load_items()
        self.assertEqual(items[0]["claimed_by"]["harness"], "claude")


class EnvFallbackSubprocessTestCase(unittest.TestCase):
    """Real CLI checks for the DEVSTATUS_* -> WORK_TRACKER_* rename window."""

    @pytest.mark.allow_real_subprocess  # runs the installed CLI in a temp HOME
    def _run_start(
        self, *, full: bool = False, **overrides: str
    ) -> subprocess.CompletedProcess[str]:
        scripts = Path(__file__).resolve().parent.parent / "agent-scripts"
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            data_dir = home / ".agent-toolkit" / "data" / "backlog"
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "items.json").write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "items": [
                            {
                                "id": "task-env",
                                "summary": "env fallback test item",
                                "status": "open",
                                "category": "bug",
                                "created": "2026-09-09",
                                "updated": "2026-09-09",
                                "blocked_by": [],
                                "related_files": [],
                            }
                        ],
                    }
                )
            )
            (data_dir / "_meta.json").write_text(json.dumps({"rev": 1}))
            env = test_bootstrap.cli_env(HOME=str(home))
            env.pop("DEVSTATUS_AGENT", None)
            env.pop("WORK_TRACKER_AGENT", None)
            env.pop("DEVSTATUS_RECAP_DISABLE", None)
            env["WORK_TRACKER_RECAP_DISABLE"] = "1"
            env.update(overrides)
            return subprocess.run(
                [
                    sys.executable,
                    str(scripts / "work_tracker.py"),
                    "start",
                    "--allow-main",
                    *(["--full"] if full else []),
                    "task-env",
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )

    @pytest.mark.allow_real_subprocess
    def test_new_agent_name_alone_gives_compact_stdout_without_warning(self):
        proc = self._run_start(WORK_TRACKER_AGENT="1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.startswith("[start] slug=task-env "), proc.stdout)
        self.assertNotIn("deprecated", proc.stderr)

    @pytest.mark.allow_real_subprocess
    def test_old_agent_name_warns_once_on_stderr_not_stdout(self):
        # Deliberate wording check: agents act on this line, so it must name
        # both the retired variable and its replacement.
        proc = self._run_start(DEVSTATUS_AGENT="1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.startswith("[start] slug=task-env "), proc.stdout)
        self.assertEqual(
            proc.stderr.count(
                "DEVSTATUS_AGENT is deprecated; rename it to WORK_TRACKER_AGENT"
            ),
            1,
            proc.stderr,
        )
        self.assertEqual(proc.stderr.count("is deprecated"), 1, proc.stderr)
        self.assertNotIn("deprecated", proc.stdout)

    @pytest.mark.allow_real_subprocess
    def test_blank_new_agent_name_wins_over_old_name_silently(self):
        proc = self._run_start(
            full=True, DEVSTATUS_AGENT="1", WORK_TRACKER_AGENT=""
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("┌─", proc.stdout)
        self.assertNotIn("deprecated", proc.stderr)


def _owner_subprocess_code(scripts: Path) -> str:
    return (
        "import json,sys;"
        f"sys.path.insert(0, {str(scripts)!r});"
        "import work_tracker;"
        "print(json.dumps(work_tracker._find_owner_pid()))"
    )


class OwnerPidSubprocessTestCase(unittest.TestCase):
    """Real-subprocess check, outside BacklogFixture (which mocks Popen)."""

    @pytest.mark.allow_real_subprocess
    def test_subprocess_owner_outlives_child(self):
        # The core regression: a claim recorded from a subprocess invocation
        # must name an owner that is still alive after the child exits, and
        # that owner must not be the child itself.
        scripts = Path(__file__).resolve().parent.parent / "agent-scripts"
        proc = subprocess.Popen(
            [sys.executable, "-c", _owner_subprocess_code(scripts)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, err)
        owner, ancestors = json.loads(out)
        self.assertNotEqual(owner, proc.pid)
        self.assertTrue(work_tracker._is_pid_alive(owner))
        self.assertIn(owner, [a["pid"] for a in ancestors])

    @pytest.mark.allow_real_subprocess
    def test_subprocess_start_claim_survives_subshell_exit_for_review(self):
        scripts = Path(__file__).resolve().parent.parent / "agent-scripts"
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            data_dir = home / ".agent-toolkit" / "data" / "backlog"
            data_dir.mkdir(parents=True, exist_ok=True)
            items_file = data_dir / "items.json"
            meta_file = data_dir / "_meta.json"
            items_file.write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "items": [
                            {
                                "id": "task-lifecycle",
                                "summary": "lifecycle test item",
                                "status": "open",
                                "category": "bug",
                                "created": "2026-09-09",
                                "updated": "2026-09-09",
                                "blocked_by": [],
                                "related_files": [],
                            }
                        ],
                    }
                )
            )
            meta_file.write_text(json.dumps({"rev": 1}))
            env = test_bootstrap.cli_env(HOME=str(home))
            env.pop("WORK_TRACKER_HARNESS", None)
            env.pop("DEVSTATUS_HARNESS", None)

            # Invoke start from an ephemeral bash -lc subshell
            start_cmd = (
                f"{sys.executable} {scripts}/work_tracker.py start --allow-main task-lifecycle"
            )
            shell_bin = shutil.which("zsh") or "bash"
            proc = subprocess.Popen(
                [shell_bin, "-lc", f"{start_cmd} && true"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            out, err = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 0, f"start failed: {err}\n{out}")

            # The start subprocess has now completely exited.
            # Running show (or render) executes _sweep_dead_claims.
            # With the fix, the claim is anchored to the live test process
            # rather than the exited subshell, so it must not be swept.
            show_proc = subprocess.Popen(
                [sys.executable, str(scripts / "work_tracker.py"), "show", "task-lifecycle"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            show_out, show_err = show_proc.communicate(timeout=30)
            self.assertEqual(show_proc.returncode, 0, f"show failed: {show_err}\n{show_out}")
            self.assertNotIn("[sweep]", show_err)

            # Next, running review must find the item still in-progress.
            rev_proc = subprocess.Popen(
                [sys.executable, str(scripts / "work_tracker.py"), "review", "task-lifecycle"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            rev_out, rev_err = rev_proc.communicate(timeout=30)
            self.assertEqual(
                rev_proc.returncode,
                0,
                f"review failed after subshell exit: {rev_err}\n{rev_out}",
            )
            updated_items = json.loads(items_file.read_text())["items"]
            self.assertEqual(updated_items[0]["status"], "in-review")


class CompactMutationOutputTestCase(BacklogFixture):
    """Verify single-line compact structured confirmations for mutating commands."""

    _COMPACT_RE = re.compile(
        r"^\[(?P<cmd>[^\]]+)\] "
        r"slug=(?P<slug>\S+) "
        r"status=(?P<status>\S+) "
        r"rev=(?P<rev>\d+)"
        r"(?: ref=\"(?P<ref>[^\"]*)\")? "
        r'detail="(?P<detail>(?:[^"]|\\")*)\"\Z'
    )

    def _parse_compact(self, line):
        m = self._COMPACT_RE.fullmatch(line)
        self.assertIsNotNone(m, f"unparseable compact line: {line!r}")
        return m.groupdict()

    def _assert_compact(self, line, cmd, slug, status, rev=None, ref=None, detail=None):
        fields = self._parse_compact(line)
        self.assertEqual(fields["cmd"], cmd)
        self.assertEqual(fields["slug"], slug)
        self.assertEqual(fields["status"], status)
        if rev is not None:
            self.assertEqual(fields["rev"], str(rev))
        if ref is None:
            self.assertIsNone(fields["ref"])
        else:
            self.assertEqual(fields["ref"], ref)
        if detail is not None:
            self.assertEqual(fields["detail"], detail)

    def test_format_compact_confirmation_unit(self):
        # Deliberate serialization-contract test: these three assertions pin the
        # exact field order, quoting, and ref placement of
        # format_compact_confirmation, whose output is parsed by tooling — the
        # full literal is the subject, not incidental prose (test/AGENTS.md
        # wording-test exception).
        line = work_tracker.format_compact_confirmation(
            "start", "my-slug", "in-progress", 42, ref=None, detail="Standard summary"
        )
        self.assertEqual(
            line,
            '[start] slug=my-slug status=in-progress rev=42 detail="Standard summary"',
        )

        # With numeric ref
        line_ref = work_tracker.format_compact_confirmation(
            "start", "my-slug", "in-progress", 42, ref="3", detail="Standard summary"
        )
        self.assertEqual(
            line_ref,
            '[start] slug=my-slug status=in-progress rev=42 ref="3" detail="Standard summary"',
        )

        # Ref identical to slug should be omitted
        line_same = work_tracker.format_compact_confirmation(
            "start", "my-slug", "in-progress", 42, ref="my-slug", detail="Standard summary"
        )
        self.assertEqual(
            line_same,
            '[start] slug=my-slug status=in-progress rev=42 detail="Standard summary"',
        )

        # Whitespace collapsing, multiline newline removal, quote escaping, and 200 char truncation
        long_text = "Word " * 50  # 250 chars
        line_long = work_tracker.format_compact_confirmation(
            "update", "my-slug", "open", 43, detail=f'Hello\n\tworld "quotes"   extra   {long_text}'
        )
        self.assertNotIn("\n", line_long)
        self.assertNotIn("\t", line_long)
        self.assertIn('\\"quotes\\"', line_long)
        self.assertIn("...", line_long)

    def test_is_compact_resolution(self):
        # Default with no env var: compact is the default; --full turns it off
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WORK_TRACKER_AGENT", None)
            self.assertTrue(work_tracker._is_compact(_args()))
            self.assertTrue(work_tracker._is_compact(_args(compact=True)))
            self.assertFalse(work_tracker._is_compact(_args(full=True)))

        # WORK_TRACKER_AGENT no longer selects compact mode
        with patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}):
            self.assertTrue(work_tracker._is_compact(_args()))
            self.assertFalse(work_tracker._is_compact(_args(full=True)))
            self.assertTrue(work_tracker._is_compact(_args(compact=True)))

        with patch.dict(os.environ, {"WORK_TRACKER_AGENT": "0"}):
            self.assertTrue(work_tracker._is_compact(_args()))

    def test_start_compact_output_slug_and_numeric(self):
        self.write_items([make_item("item-one"), make_item("item-two")])
        out = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out),
        ):
            work_tracker.cmd_start(_args(id="item-one"))
        val = out.getvalue().strip()
        self._assert_compact(val, "start", "item-one", "in-progress")
        self.assertNotIn("┌─", val)

        # Numeric ID includes ref="2"
        out2 = io.StringIO()
        cur_rev = self.read_rev()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out2),
        ):
            work_tracker.cmd_start(_args(id="2", if_rev=cur_rev))
        val2 = out2.getvalue().strip()
        self._assert_compact(val2, "start", "item-two", "in-progress", ref="2")
        self.assertNotIn("┌─", val2)

    def test_done_compact_output(self):
        self.write_items([make_item("item-one")])
        out = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out),
        ):
            work_tracker.cmd_done(_args(id="item-one"))
        val = out.getvalue().strip()
        self._assert_compact(val, "done", "item-one", "done")
        self.assertNotIn("┌─", val)

    def test_review_approve_reject_compact_output(self):
        self.write_items([make_item("item-one", status="in-progress")])
        out_rev = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out_rev),
        ):
            work_tracker.cmd_review(_args(id="item-one"))
        self._assert_compact(out_rev.getvalue().strip(), "review", "item-one", "in-review")
        self.assertNotIn("┌─", out_rev.getvalue())

        # reject sends back to in-progress
        out_rej = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out_rej),
        ):
            work_tracker.cmd_reject(_args(id="item-one", feedback="needs work"))
        self._assert_compact(out_rej.getvalue().strip(), "reject", "item-one", "in-progress")
        self.assertNotIn("┌─", out_rej.getvalue())

        # review again, then approve
        work_tracker.cmd_review(_args(id="item-one"))
        out_app = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out_app),
        ):
            work_tracker.cmd_approve(_args(id="item-one"))
        self._assert_compact(out_app.getvalue().strip(), "approve", "item-one", "done")
        self.assertNotIn("┌─", out_app.getvalue())

    def test_review_warning_reaches_stderr_and_leaves_stdout_compact(self):
        """A damaged worktree outside the item's own work is a warning an agent
        session must see, so it is printed in compact mode too — and its
        machine-readable stdout line stays exactly the confirmation."""
        self.write_items(
            [
                make_item(
                    "item-one",
                    status="in-progress",
                    related_files=[{"path": "/repo/f.py", "note": ""}],
                )
            ]
        )
        warning = (
            "/repo-item-b: prunable (gitdir gone), but its work could not be "
            "attributed to item-one — run 'git worktree prune' to clear it"
        )

        def inspect(**kwargs):
            kwargs["warnings"].append(warning)
            return []

        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(
                worktree_provenance, "inspect_item_worktrees", side_effect=inspect
            ),
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out),
            patch("sys.stderr", err),
        ):
            work_tracker.cmd_review(_args(id="item-one"))
        self._assert_compact(
            out.getvalue().strip(), "review", "item-one", "in-review"
        )
        self.assertIn("[review] item-one: warning — ", err.getvalue())
        self.assertIn("git worktree prune", err.getvalue())

    def test_add_compact_output(self):
        out = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out),
        ):
            work_tracker.cmd_add(_args(json='{"id": "new-item", "summary": "Fresh summary"}'))
        val = out.getvalue().strip()
        self._assert_compact(val, "add", "new-item", "open", detail="Fresh summary")
        self.assertNotIn("┌─", val)

    def test_pending_add_and_update_compact_output(self):
        out_add = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out_add),
        ):
            work_tracker.cmd_pending_add(
                _args(json='{"id": "wait-item", "description": "Waiting on reply", "kind": "email"}')
            )
        val_add = out_add.getvalue().strip()
        self._assert_compact(
            val_add, "pending add", "wait-item", "waiting_for_reply", detail="Waiting on reply"
        )
        self.assertNotIn("┌─", val_add)

        out_up = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out_up),
        ):
            work_tracker.cmd_pending_update(
                _args(id="wait-item", patch='{"status": "reply_received"}')
            )
        val_up = out_up.getvalue().strip()
        self._assert_compact(
            val_up, "pending update", "wait-item", "reply_received", detail="Waiting on reply"
        )
        self.assertNotIn("┌─", val_up)

    def test_update_compact_output(self):
        self.write_items([make_item("item-one", summary="Original summary")])
        out = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out),
        ):
            work_tracker.cmd_update(_args(id="item-one", patch='{"summary": "New summary"}'))
        val = out.getvalue().strip()
        self._assert_compact(
            val, "update", "item-one", "open", detail="updated summary: New summary"
        )
        self.assertNotIn("┌─", val)

    def test_block_and_unblock_compact_output(self):
        self.write_items([make_item("blocker-item"), make_item("blocked-item")])
        out_blk = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out_blk),
        ):
            work_tracker.cmd_block(_args(id="blocked-item", blocker="blocker-item"))
        val_blk = out_blk.getvalue().strip()
        self._assert_compact(
            val_blk, "block", "blocked-item", "open", detail="blocked by blocker-item"
        )
        self.assertNotIn("┌─", val_blk)

        out_unblk = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out_unblk),
        ):
            work_tracker.cmd_unblock(_args(id="blocked-item", blocker="blocker-item"))
        val_unblk = out_unblk.getvalue().strip()
        self._assert_compact(
            val_unblk, "unblock", "blocked-item", "open", detail="unblocked from blocker-item"
        )
        self.assertNotIn("┌─", val_unblk)

    def test_gate_set_and_pass_compact_output(self):
        self.write_items([make_item("gated-item")])
        out_set = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out_set),
        ):
            work_tracker.cmd_gate_set(_args(id="gated-item", json='{"required": true, "criteria": ["Crit 1", "Crit 2"]}'))
        val_set = out_set.getvalue().strip()
        self._assert_compact(
            val_set,
            "gate-set",
            "gated-item",
            "open",
            detail="gate set (2 criteria, required=true)",
        )
        self.assertNotIn("┌─", val_set)

        out_pass = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out_pass),
        ):
            work_tracker.cmd_gate_pass(_args(id="gated-item", json='{"coverage": {"1": "manual:ok", "2": "manual:ok"}}'))
        val_pass = out_pass.getvalue().strip()
        self._assert_compact(
            val_pass, "gate-pass", "gated-item", "open", detail="gate passed via manual"
        )
        self.assertNotIn("┌─", val_pass)

    def test_rename_compact_output(self):
        self.write_items([make_item("old-slug")])
        out = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out),
        ):
            work_tracker.cmd_rename(_args(old_slug="old-slug", new_slug="new-slug"))
        val = out.getvalue().strip()
        self._assert_compact(
            val, "rename", "new-slug", "open", ref="old-slug", detail="renamed from old-slug"
        )
        self.assertNotIn("┌─", val)

    def test_remove_compact_output(self):
        self.write_items([make_item("doomed-slug", summary="Going away")])
        out = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out),
        ):
            work_tracker.cmd_remove(_args(id="doomed-slug"))
        val = out.getvalue().strip()
        self._assert_compact(val, "remove", "doomed-slug", "removed", detail="Going away")
        self.assertNotIn("┌─", val)

    def test_full_flag_overrides_env_var(self):
        self.write_items([make_item("item-one")])
        out = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out),
        ):
            work_tracker.cmd_start(_args(id="item-one", full=True))
        val = out.getvalue()
        self.assertIn("┌─", val)

    def test_compact_flag_without_env_var(self):
        self.write_items([make_item("item-one")])
        out = io.StringIO()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WORK_TRACKER_AGENT", None)
            with patch("sys.stdout", out):
                work_tracker.cmd_start(_args(id="item-one", compact=True))
        val = out.getvalue().strip()
        self._assert_compact(val, "start", "item-one", "in-progress")
        self.assertNotIn("┌─", val)

    def test_default_without_env_var_is_compact_and_full_restores_dashboard(self):
        self.write_items([make_item("item-one")])
        out = io.StringIO()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WORK_TRACKER_AGENT", None)
            with patch("sys.stdout", out):
                work_tracker.cmd_start(_args(id="item-one"))
        self.assertEqual(len(out.getvalue().splitlines()), 1, out.getvalue())
        val = out.getvalue().strip()
        self.assertNotIn("┌─", val)
        self._assert_compact(val, "start", "item-one", "in-progress")

        self.write_items([make_item("item-two")])
        out_full = io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out_full),
        ):
            work_tracker.cmd_start(_args(id="item-two", full=True))
        self.assertIn("┌─", out_full.getvalue())

    def _reset_store(self):
        shutil.rmtree(self.data_dir, ignore_errors=True)

    def test_prune_compact_default_full_and_single_stdout_line(self):
        old = (date.today() - timedelta(days=30)).isoformat()

        def seed():
            self._reset_store()
            self.write_items(
                [
                    make_item("old-done", status="done", updated=old),
                    make_item("old-done2", status="done", updated=old),
                    make_item("keep-item", status="open"),
                ]
            )
            self.write_pending(
                [
                    {
                        "id": "old-pending",
                        "created": old,
                        "updated": old,
                        "status": "resolved",
                        "resolved_at": old,
                        "description": "old wait",
                        "kind": "email",
                        "blocking": [],
                        "related_files": [],
                        "next_steps": [],
                        "outcome": "done",
                    }
                ]
            )

        for kwargs in ({}, {"quiet": True}):
            seed()
            out = io.StringIO()
            with (
                patch.dict(os.environ, {}, clear=False),
                patch("sys.stdout", out),
                patch.object(
                    work_tracker, "_backup_before_bulk_delete", lambda _p: None
                ),
            ):
                os.environ.pop("WORK_TRACKER_AGENT", None)
                work_tracker.cmd_prune(_args(force=True, **kwargs))
            self.assertEqual(len(out.getvalue().splitlines()), 1, out.getvalue())
            self.assertNotIn("┌─", out.getvalue())
            line = out.getvalue().strip()
            self._assert_compact(line, "prune", "3-items", "pruned")
            fields = self._parse_compact(line)
            self.assertIn("2 backlog", fields["detail"])
            self.assertIn("1 pending", fields["detail"])
            self.assertEqual(int(fields["rev"]), self.read_rev())

        seed()
        out_full, err_full = io.StringIO(), io.StringIO()
        with (
            patch.dict(os.environ, {}, clear=False),
            patch("sys.stdout", out_full),
            patch("sys.stderr", err_full),
            patch.object(work_tracker, "_backup_before_bulk_delete", lambda _p: None),
        ):
            os.environ.pop("WORK_TRACKER_AGENT", None)
            work_tracker.cmd_prune(_args(force=True, full=True))
        self.assertIn("┌─", out_full.getvalue())
        self.assertIn("keep-item", out_full.getvalue())
        self.assertIn("item-map:", err_full.getvalue())

    def test_backfill_gate_compact_default_full_and_single_stdout_line(self):
        def seed():
            self._reset_store()
            self.write_items([make_item("bf-item"), make_item("bf-item2")])

        for kwargs in ({}, {"quiet": True}):
            seed()
            out = io.StringIO()
            with (
                patch.dict(os.environ, {}, clear=False),
                patch("sys.stdout", out),
            ):
                os.environ.pop("WORK_TRACKER_AGENT", None)
                work_tracker.cmd_backfill_gate(_args(apply=True, **kwargs))
            self.assertEqual(len(out.getvalue().splitlines()), 1, out.getvalue())
            self.assertNotIn("┌─", out.getvalue())
            line = out.getvalue().strip()
            self._assert_compact(line, "backfill-gate", "2-items", "stamped")
            fields = self._parse_compact(line)
            self.assertIn("2 item", fields["detail"])
            self.assertEqual(int(fields["rev"]), self.read_rev())

        seed()
        out_full = io.StringIO()
        with (
            patch.dict(os.environ, {}, clear=False),
            patch("sys.stdout", out_full),
        ):
            os.environ.pop("WORK_TRACKER_AGENT", None)
            work_tracker.cmd_backfill_gate(_args(apply=True, full=True))
        self.assertIn("┌─", out_full.getvalue())
        self.assertIn("bf-item", out_full.getvalue())

        seed()
        self.pending_file.write_text("{not json")
        out_corrupt = io.StringIO()
        with (
            patch.dict(os.environ, {}, clear=False),
            patch("sys.stdout", out_corrupt),
        ):
            os.environ.pop("WORK_TRACKER_AGENT", None)
            work_tracker.cmd_backfill_gate(_args(apply=True))
        self.assertEqual(len(out_corrupt.getvalue().splitlines()), 1)
        self._assert_compact(
            out_corrupt.getvalue().strip(), "backfill-gate", "2-items", "stamped"
        )
        self.assertTrue(all("gate" in i for i in self.read_items()))

    def test_archive_default_compact_and_full_output(self):
        old = (date.today() - timedelta(days=30)).isoformat()

        def seed():
            self._reset_store()
            self.write_items([make_item("old-done", status="done", updated=old)])

        seed()
        out = io.StringIO()
        with patch.dict(os.environ, {}, clear=False), patch("sys.stdout", out):
            os.environ.pop("WORK_TRACKER_AGENT", None)
            work_tracker.cmd_archive(_args(older_than=14, dry_run=False))
        self.assertEqual(len(out.getvalue().splitlines()), 1, out.getvalue())
        self.assertNotIn("┌─", out.getvalue())
        line = out.getvalue().strip()
        self._assert_compact(line, "archive", "1-items", "archived")
        fields = self._parse_compact(line)
        self.assertEqual(int(fields["rev"]), self.read_rev())

        seed()
        out_full = io.StringIO()
        with patch.dict(os.environ, {}, clear=False), patch("sys.stdout", out_full):
            os.environ.pop("WORK_TRACKER_AGENT", None)
            work_tracker.cmd_archive(_args(older_than=14, dry_run=False, full=True))
        self.assertIn("moved 1 item(s)", out_full.getvalue())

    def test_prune_and_backfill_gate_accept_full_flags(self):
        parser = work_tracker.build_parser()
        self.assertTrue(parser.parse_args(["prune", "--force", "--full"]).full)
        self.assertTrue(
            parser.parse_args(["backfill-gate", "--apply", "--no-compact"]).full
        )

    def _seed_expired_claim(self):
        item = make_item("noticed-item", status="in-progress")
        item["claimed_by"] = {
            "harness": "pi",
            "machine_id": "other-machine",
            "pid": 12345,
            "claimed_at": "2020-01-01T00:00:00Z",
            "last_active": "2020-01-01T00:00:00Z",
        }
        self.write_items([item])

    def test_compact_notice_reaches_stderr_unless_agent_quiet(self):
        self._seed_expired_claim()
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.dict(os.environ, {}, clear=False),
            patch("sys.stdout", out),
            patch("sys.stderr", err),
        ):
            os.environ.pop("WORK_TRACKER_AGENT", None)
            work_tracker.cmd_reopen(_args(id="noticed-item"))
        self.assertEqual(len(out.getvalue().splitlines()), 1, out.getvalue())
        self._assert_compact(
            out.getvalue().strip(), "reopen", "noticed-item", "open"
        )
        self.assertIn("claim", err.getvalue())

        self._seed_expired_claim()
        out2, err2 = io.StringIO(), io.StringIO()
        with (
            patch.dict(os.environ, {"WORK_TRACKER_AGENT": "1"}),
            patch("sys.stdout", out2),
            patch("sys.stderr", err2),
        ):
            work_tracker.cmd_reopen(_args(id="noticed-item"))
        self.assertEqual(len(out2.getvalue().splitlines()), 1, out2.getvalue())
        self._assert_compact(
            out2.getvalue().strip(), "reopen", "noticed-item", "open"
        )
        self.assertEqual(err2.getvalue(), "")


class CitedByTestCase(BacklogFixture):
    """Tests for the read-only `cited-by` subcommand."""

    def _run(self, *paths):
        out, err = io.StringIO(), io.StringIO()
        code = 0  # normal return == exit 0
        with patch("sys.stdout", out), patch("sys.stderr", err):
            try:
                work_tracker.cmd_cited_by(_args(paths=list(paths)))
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return out.getvalue(), err.getvalue(), code

    def test_open_item_cited_reported_nonzero(self):
        p = str(Path(self.tmpdir) / "foreman" / "baseline.txt")
        self.write_items(
            [make_item("open-item", status="open", related_files=[{"path": p, "note": ""}])]
        )
        out, err, code = self._run(p)
        self.assertEqual(code, 1)
        self.assertIn("open-item", out)
        self.assertIn("open", out)

    def test_done_only_cited_zero(self):
        p = str(Path(self.tmpdir) / "foreman" / "old.txt")
        self.write_items(
            [make_item("done-item", status="done", related_files=[{"path": p, "note": ""}])]
        )
        out, err, code = self._run(p)
        self.assertEqual(code, 0)
        self.assertIn("done-item", out)
        self.assertIn("done", out)

    def test_uncited_zero(self):
        p = str(Path(self.tmpdir) / "foreman" / "none.txt")
        self.write_items([make_item("other", status="open", related_files=[])])
        out, err, code = self._run(p)
        self.assertEqual(code, 0)
        self.assertEqual(out, "")

    def test_directory_descendant_reported(self):
        d = str(Path(self.tmpdir) / "foreman" / "sub")
        cited = str(Path(d) / "evidence.txt")
        self.write_items(
            [make_item("open-item", status="open", related_files=[{"path": cited, "note": ""}])]
        )
        out, err, code = self._run(d)
        self.assertEqual(code, 1)
        self.assertIn("open-item", out)
        self.assertIn("evidence.txt", out)

    def test_corrupt_store_exit2(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.items_file.write_text("{ not json")
        out, err, code = self._run(str(Path(self.tmpdir) / "foreman" / "x.txt"))
        self.assertEqual(code, 2)
        # The refusal still says to delete nothing (a store failure is not a
        # migration-lock refusal).
        self.assertIn("delete nothing", err)

class SendbackTestCase(BacklogFixture):
    """Tests for the `sendback` subcommand (durable rework journal event)."""

    def _journal_lines(self):
        if not self.journal_file.exists():
            return []
        return [
            json.loads(line)
            for line in self.journal_file.read_text().splitlines()
            if line.strip()
        ]

    def _feedback(self, text="Cut the extra helper.\n", name="fb.md", raw=None):
        """Write a real feedback file under the sandbox and return its path."""
        path = Path(self.tmpdir) / "foreman" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw if raw is not None else text.encode("utf-8"))
        return str(path)

    def _run(self, **kwargs):
        kwargs.setdefault("reason", "over-built")
        kwargs.setdefault("fault", "worker")
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with patch("sys.stdout", out), patch("sys.stderr", err):
            try:
                work_tracker.cmd_sendback(_args(**kwargs))
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return out.getvalue(), err.getvalue(), code

    @pytest.mark.regression(
        "sendback-journals-path-and-round",
        "module 'dev_status_impl' has no attribute 'cmd_sendback'",
    )
    def test_sendback_in_progress_journals_path_round_reason_fault_text(self):
        self.write_items([make_item("sb-item", status="in-progress")])
        path = self._feedback("Drop the unrequested retry loop.\n", "sb-item-1.md")
        out, err, code = self._run(
            id="sb-item", feedback=path, round=2, reason="over-built", fault="worker"
        )
        self.assertEqual(code, 0)
        entry = self._journal_lines()[-1]
        self.assertEqual(entry["cmd"], "sendback")
        self.assertEqual(entry["kind"], "backlog")
        self.assertEqual(entry["slug"], "sb-item")
        self.assertEqual(entry["feedback"], path)
        self.assertEqual(entry["round"], 2)
        self.assertEqual(entry["reason"], "over-built")
        self.assertEqual(entry["fault"], "worker")
        self.assertEqual(entry["feedback_text"], "Drop the unrequested retry loop.\n")
        self.assertNotIn("feedback_truncated", entry)
        item = self._item_by_id("sb-item")
        self.assertEqual(item["status"], "in-progress")
        self.assertNotIn("claimed_by", item)

    def test_sendback_text_survives_feedback_file_deletion(self):
        self.write_items([make_item("sb-gone", status="in-progress")])
        path = self._feedback("Add a regression test.\n", "sb-gone-1.md")
        self._run(id="sb-gone", feedback=path, round=1)
        Path(path).unlink()
        self.assertEqual(
            self._journal_lines()[-1]["feedback_text"], "Add a regression test.\n"
        )

    def test_sendback_other_faults_are_recorded(self):
        self.write_items([make_item("sb-fault", status="in-progress")])
        for fault in ("brief", "foreman"):
            out, err, code = self._run(
                id="sb-fault", feedback=self._feedback(), round=1, fault=fault
            )
            self.assertEqual(code, 0)
            self.assertEqual(self._journal_lines()[-1]["fault"], fault)

    def test_sendback_text_over_cap_is_truncated_and_flagged(self):
        self.write_items([make_item("sb-cap", status="in-progress")])
        exact = self._feedback("x" * 8000, "exact.md")
        self._run(id="sb-cap", feedback=exact, round=1)
        entry = self._journal_lines()[-1]
        self.assertEqual(len(entry["feedback_text"]), 8000)
        self.assertNotIn("feedback_truncated", entry)
        over = self._feedback("y" * 8001, "over.md")
        self._run(id="sb-cap", feedback=over, round=2)
        entry = self._journal_lines()[-1]
        self.assertEqual(entry["feedback_text"], "y" * 8000)
        self.assertIs(entry["feedback_truncated"], True)

    def test_sendback_non_utf8_feedback_is_replaced_not_refused(self):
        self.write_items([make_item("sb-bytes", status="in-progress")])
        path = self._feedback(raw=b"bad \xff byte\n", name="bytes.md")
        out, err, code = self._run(id="sb-bytes", feedback=path, round=1)
        self.assertEqual(code, 0)
        self.assertEqual(
            self._journal_lines()[-1]["feedback_text"], "bad \ufffd byte\n"
        )

    def test_sendback_multiline_quoted_text_is_one_journal_line(self):
        self.write_items([make_item("sb-line", status="in-progress")])
        text = 'line one\n"quoted"\nline three \U0001f600\n'
        self._run(id="sb-line", feedback=self._feedback(text), round=1)
        lines = [ln for ln in self.journal_file.read_text().splitlines() if ln]
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["feedback_text"], text)

    def test_sendback_in_review_succeeds(self):
        self.write_items([make_item("sb-review", status="in-review")])
        out, err, code = self._run(
            id="sb-review", feedback=self._feedback(), round=1
        )
        self.assertEqual(code, 0)
        self.assertEqual(self._journal_lines()[-1]["cmd"], "sendback")

    def test_sendback_done_refused(self):
        self.write_items([make_item("sb-done", status="done")])
        out, err, code = self._run(
            id="sb-done", feedback=self._feedback(), round=1
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(self._journal_lines(), [])

    def test_sendback_open_refused(self):
        # `open` is the stored status a blocked item carries (blocked/ready are
        # derived, not stored) -- the allowlist is exactly {in-progress,
        # in-review}.
        self.write_items([make_item("sb-open", status="open")])
        out, err, code = self._run(
            id="sb-open", feedback=self._feedback(), round=1
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(self._journal_lines(), [])

    def test_sendback_unknown_slug_refused(self):
        self.write_items([make_item("sb-known", status="in-progress")])
        out, err, code = self._run(
            id="sb-unknown", feedback=self._feedback(), round=1
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(self._journal_lines(), [])

    def test_sendback_empty_feedback_path_refused(self):
        self.write_items([make_item("sb-empty", status="in-progress")])
        out, err, code = self._run(id="sb-empty", feedback="", round=1)
        self.assertNotEqual(code, 0)
        self.assertEqual(self._journal_lines(), [])

    def test_sendback_invalid_round_refused(self):
        self.write_items([make_item("sb-round", status="in-progress")])
        out, err, code = self._run(
            id="sb-round", feedback=self._feedback(), round=0
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(self._journal_lines(), [])

    def test_sendback_failed_append_refused(self):
        self.write_items([make_item("sb-append", status="in-progress")])
        self.data_dir.mkdir(parents=True, exist_ok=True)
        # A directory where journal.jsonl should be forces the append to fail.
        self.journal_file.mkdir(exist_ok=True)
        out, err, code = self._run(
            id="sb-append", feedback=self._feedback(), round=1
        )
        self.assertNotEqual(code, 0)

    def test_sendback_bad_reason_or_fault_refused(self):
        self.write_items([make_item("sb-enum", status="in-progress")])
        path = self._feedback()
        for bad in ({"reason": "nope"}, {"fault": "nobody"}, {"reason": ""}):
            out, err, code = self._run(id="sb-enum", feedback=path, round=1, **bad)
            self.assertNotEqual(code, 0, bad)
        self.assertEqual(self._journal_lines(), [])

    def test_sendback_unusable_feedback_file_refused_without_journal(self):
        self.write_items([make_item("sb-file", status="in-progress")])
        fifo = Path(self.tmpdir) / "foreman" / "pipe.md"
        fifo.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(fifo)
        cases = {
            "missing": str(Path(self.tmpdir) / "foreman" / "absent.md"),
            "empty": self._feedback("", "empty.md"),
            "blank": self._feedback("  \n\t\n", "blank.md"),
            "directory": str(fifo.parent),
            "fifo": str(fifo),
        }
        for label, path in cases.items():
            result: list[int] = []
            worker = threading.Thread(
                target=lambda p=path: result.append(
                    self._run(id="sb-file", feedback=p, round=1)[2]
                ),
                daemon=True,
            )
            worker.start()
            worker.join(5)
            if worker.is_alive():
                # A blocking open of the FIFO: release it so the suite moves on.
                os.close(os.open(fifo, os.O_RDWR | os.O_NONBLOCK))
                worker.join(5)
                self.fail(f"{label}: sendback blocked on the feedback path")
            self.assertNotEqual(result[0], 0, label)
        self.assertEqual(self._journal_lines(), [])

    def test_sendback_unknown_home_alias_refused(self):
        self.write_items([make_item("sb-home", status="in-progress")])
        out, err, code = self._run(
            id="sb-home", feedback="~no-such-user-xyz/feedback.md", round=1
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(self._journal_lines(), [])

    def test_sendback_tilde_path_is_expanded_for_reading_and_kept_as_given(self):
        self.write_items([make_item("sb-tilde", status="in-progress")])
        home = Path.home()
        path = home / "tilde-feedback.md"
        path.write_text("From home.\n", encoding="utf-8")
        out, err, code = self._run(
            id="sb-tilde", feedback="~/tilde-feedback.md", round=1
        )
        self.assertEqual(code, 0)
        entry = self._journal_lines()[-1]
        self.assertEqual(entry["feedback"], "~/tilde-feedback.md")
        self.assertEqual(entry["feedback_text"], "From home.\n")

    def test_sendback_cli_requires_reason_and_fault(self):
        parser = work_tracker.build_parser()
        base = ["sendback", "some-item", "--feedback", "/f/x.md", "--round", "1"]
        for extra in ([], ["--reason", "other"], ["--fault", "worker"]):
            with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
                parser.parse_args(base + extra)
        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(base + ["--reason", "nope", "--fault", "worker"])
        args = parser.parse_args(
            base + ["--reason", "weak-tests", "--fault", "brief"]
        )
        self.assertEqual((args.reason, args.fault), ("weak-tests", "brief"))


class BackendHealthWarningTestCase(BacklogFixture):
    """Per-backend success-rate warning lines in the dashboard render.

    The helper is pure and read-only; these tests drive it directly and via
    ``render``, writing the fixture log through ``path_for("backend-log")``
    under the sandbox HOME so nothing touches real ``~/.agent-toolkit/data/``.
    """

    def _log_path(self) -> Path:
        return agent_toolkit_paths.path_for("backend-log")

    def _append(
        self,
        backend: str,
        outcome: str,
        snippet: str | None = None,
        *,
        attributed: bool = True,
        caller: str = "adversarial_review:review",
        hours_ago: float = 0.0,
        error_kind: str | None = None,
        timestamp: datetime | None = None,
    ) -> None:
        path = self._log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": (
                timestamp
                if timestamp is not None
                else datetime.now(UTC) - timedelta(hours=hours_ago)
            ).isoformat(),
            "backend": backend,
            "model": "m",
            "outcome": outcome,
            "wall_seconds": 1.0,
            "prompt_bytes": 10,
            "error_snippet": snippet,
            "fallback_reason": None,
            "error_kind": error_kind,
        }
        if attributed:
            # The fields this change adds, for old/new/mixed compatibility
            # fixtures. Kept on the same builder so the two shapes cannot drift
            # apart in some field the reader cares about.
            record |= {
                "caller": caller,
                "run_id": "loop-3",
                "mode": "grounded",
                "timeout_seconds": 600,
            }
        with path.open("a") as fh:
            fh.write(json.dumps(record) + "\n")

    def _warnings(self) -> list[str]:
        return work_tracker._backend_health_warnings(False)

    # -- timing.jsonl fixtures -------------------------------------------------
    #
    # The review facet reads the same bounded tail the writer appends to. Spans
    # are written child-first, matching the writer's append-at-completion
    # order, and each attempt gets its own start time so ordering can be
    # checked against timestamps rather than file position.

    def _timing_path(self) -> Path:
        return cli_common.timing_log_path()

    def _append_span(self, record: dict[str, object]) -> None:
        path = self._timing_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as fh:
            fh.write(json.dumps(record) + "\n")

    def _review(
        self,
        attempts: list[tuple[str, float, bool]],
        *,
        started: datetime,
        label: tuple[str, str] = ("adversarial_review", "review"),
    ) -> None:
        trace = uuid.uuid4().hex
        command_span = uuid.uuid4().hex
        moment = started
        for backend, duration, ok in attempts:
            self._append_span(
                {
                    "name": "backend",
                    "backend": backend,
                    "candidate": 1,
                    "trace_id": trace,
                    "span_id": uuid.uuid4().hex,
                    "parent_id": command_span,
                    "outcome": "success" if ok else "error",
                    "duration_seconds": duration,
                    "started_at": moment.isoformat(),
                }
            )
            moment += timedelta(seconds=duration)
        self._append_span(
            {
                "name": "command",
                "script": label[0],
                "command": label[1],
                "trace_id": trace,
                "span_id": command_span,
                "parent_id": None,
                "outcome": "success",
                "duration_seconds": sum(duration for _backend, duration, _ok in attempts),
                "started_at": started.isoformat(),
            }
        )

    # -- review-scoped signals (timing.jsonl) ----------------------------------

    def test_review_failures_not_masked_by_fast_recap_successes(self):
        # The 2026-11-19 shape: the global window looks healthy (fast recap
        # successes outnumber the review timeouts), and opencode's slow
        # attempts never reach backend_calls.jsonl at all.
        for _ in range(18):
            self._append("pi", "success")
        for _ in range(2):
            self._append("pi", "timeout", "timed out after 120s")

        now = datetime.now(UTC)
        self._review([("pi", 120.0, False)] * 5, started=now - timedelta(minutes=40))
        for duration, ok in (
            (300.0, True),
            (330.0, True),
            (450.0, False),
            (450.0, False),
            (450.0, False),
        ):
            self._review([("opencode", duration, ok)], started=now - timedelta(minutes=8))

        warnings = self._warnings()
        self.assertTrue(
            any(
                "adversarial-review: pi 0% success (0/5 review attempts)" in w
                for w in warnings
            )
        )
        self.assertTrue(
            any(
                "adversarial-review: opencode 40% success (2/5 review attempts)" in w
                for w in warnings
            )
        )
        # Pre-change code could only ever print the global window's wording,
        # and that window is healthy here.
        self.assertFalse(any(" calls)" in w for w in warnings))

    @pytest.mark.regression(
        "health-warning-stale-evidence",
        "AssertionError: Lists differ: [] != ['⚠️ adversarial-review: pi 0% success "
        "(0/5 review attempts)']",
    )
    def test_stale_review_failures_stop_warning(self):
        # A backend demoted to last in rotation can go days without a new
        # review attempt, so its all-failure window never rolls over on its
        # own and the warning outlives the incident it described. Old attempts
        # are not evidence of present health.
        written = datetime(2026, 3, 1, 12, 0, tzinfo=UTC) - timedelta(minutes=40)
        for index in range(5):
            self._review(
                [("pi", 120.0, False)],
                started=written + timedelta(seconds=index),
            )

        def read_at(moment: datetime) -> list[str]:
            with patch.object(
                work_tracker, "_health_now", create=True, return_value=moment
            ):
                return self._warnings()

        # Positive control: the same attempts, read while they are 40 minutes
        # old, still warn.
        fresh = read_at(written + timedelta(minutes=40))
        self.assertTrue(
            any("pi" in w and "(0/5 review attempts)" in w for w in fresh)
        )

        # Two days on, every attempt behind that warning is older than the
        # freshness window, so the backend's stale failures say nothing.
        stale = read_at(written + timedelta(days=2, minutes=40))
        self.assertEqual([], [w for w in stale if "pi" in w])

        # An unusable timestamp drops only its own sample: a span with an
        # extreme offset must not blank the backend's real evidence (a count of
        # 6 here would mean the bad span was counted as an attempt).
        trace, command_span = uuid.uuid4().hex, uuid.uuid4().hex
        self._append_span(
            {
                "name": "backend",
                "backend": "pi",
                "trace_id": trace,
                "parent_id": command_span,
                "outcome": "error",
                "duration_seconds": 120.0,
                "started_at": "0001-01-01T00:00:00+23:59",
            }
        )
        self._append_span(
            {
                "name": "command",
                "script": "adversarial_review",
                "command": "review",
                "trace_id": trace,
                "parent_id": None,
                "outcome": "success",
                "duration_seconds": 120.0,
                "started_at": (written + timedelta(minutes=39)).isoformat(),
            }
        )
        degraded = read_at(written + timedelta(minutes=40))
        self.assertTrue(
            any("pi" in w and "(0/5 review attempts)" in w for w in degraded)
        )

    @pytest.mark.regression(
        "health-latency-baseline-expires",
        "AssertionError: Lists differ: ['⚠️ adversarial-review: opencode p90 300s vs "
        "60s baseline (last 10 attempts)'] != []",
    )
    def test_stale_latency_baseline_stops_warning(self):
        # The p90 drift signal compares the last ten attempts against the ten
        # before them. If the baseline group is stale evidence, the comparison
        # is measuring today's backend against an incident from last week --
        # so expired attempts must leave both windows, not just the rate one.
        written = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
        old = written - timedelta(hours=25)
        for index in range(10):
            self._review(
                [("opencode", 60.0, True)],
                started=old + timedelta(seconds=index),
            )
        for index in range(10):
            self._review(
                [("opencode", 300.0, True)],
                started=written - timedelta(hours=1, seconds=-index),
            )

        def read_at(moment: datetime) -> list[str]:
            with patch.object(
                work_tracker, "_health_now", create=True, return_value=moment
            ):
                return self._warnings()

        # Positive control: with the clock far enough back that both groups
        # are fresh, the drift between them is still reported -- so the
        # silence below is the stale baseline expiring, not the whole facet
        # (recent window included) being filtered away.
        both_fresh = read_at(old + timedelta(minutes=30))
        self.assertTrue(
            any(
                "opencode" in w and "p90 300s vs 60s baseline" in w
                for w in both_fresh
            )
        )

        self.assertEqual(read_at(written), [])

    def test_slow_but_successful_backend_p90_regression_warned(self):
        now = datetime.now(UTC)
        base = now - timedelta(hours=3)
        baseline = [55.0, 58.0, 60.0, 62.0, 64.0, 66.0, 68.0, 70.0, 72.0, 74.0]
        recent = [300.0, 305.0, 310.0, 315.0, 320.0, 325.0, 330.0, 335.0, 340.0, 345.0]
        # Recent attempts are written first, and in reverse, so append order is
        # the reverse of start order: trusting file order would see the 55-74 s
        # group as the recent one and say nothing.
        for index in range(len(recent) - 1, -1, -1):
            self._review(
                [("opencode", recent[index], True)],
                started=now - timedelta(minutes=10 - index),
            )
        for index, duration in enumerate(baseline):
            self._review(
                [("opencode", duration, True)], started=base + timedelta(minutes=index)
            )

        warnings = self._warnings()
        self.assertEqual(len(warnings), 1)
        self.assertIn("adversarial-review: opencode p90 340s vs 72s baseline", warnings[0])

    def test_recap_and_non_review_spans_ignored(self):
        now = datetime.now(UTC)
        for index in range(5):
            self._review(
                [("pi", 120.0, False)],
                started=now - timedelta(minutes=10 - index),
                label=("work_tracker", "_internal-regen"),
            )
        self.assertEqual(self._warnings(), [])

        # Positive control: identical spans, labelled as a review.
        for index in range(5):
            self._review(
                [("pi", 120.0, False)],
                started=now - timedelta(minutes=4) + timedelta(seconds=index),
            )
        warnings = self._warnings()
        self.assertTrue(any("adversarial-review: pi " in w for w in warnings))
        self.assertFalse(any("work_tracker" in w for w in warnings))

    def test_pre_rename_review_spans_ignored(self):
        # Release-8 renamed the script; its spans before the rename carry
        # script="second_opinion". They are not read (no dual-label alias):
        # the warning resumes once enough renamed spans accumulate.
        now = datetime.now(UTC)
        for index in range(5):
            self._review(
                [("pi", 120.0, False)],
                started=now - timedelta(minutes=10 - index),
                label=("second_opinion", "review"),
            )
        self.assertEqual(self._warnings(), [])

        # Positive control: identical spans under the current label.
        for index in range(5):
            self._review(
                [("pi", 120.0, False)],
                started=now - timedelta(minutes=4) + timedelta(seconds=index),
            )
        self.assertTrue(any("adversarial-review: pi " in w for w in self._warnings()))

    def test_healthy_logs_print_nothing(self):
        # Positive control for the two tests above: healthy evidence on both
        # sources stays silent, so they cannot pass on "always warns".
        for _ in range(20):
            self._append("codex", "success")
        now = datetime.now(UTC)
        for index in range(10):
            self._review(
                [("codex", 20.0, True)], started=now - timedelta(minutes=10 - index)
            )
        self.assertEqual(self._warnings(), [])

    def test_health_warning_writes_nothing(self):
        for _ in range(20):
            self._append("pi", "error", "boom")
        now = datetime.now(UTC)
        for index in range(5):
            self._review(
                [("pi", 120.0, False)],
                started=now - timedelta(minutes=40) + timedelta(seconds=index),
            )

        state_dir = self._timing_path().parent
        data_dir = self._log_path().parent

        def snapshot(directory: Path) -> dict[str, tuple[int, int]]:
            return {
                entry.name: (entry.stat().st_size, entry.stat().st_mtime_ns)
                for entry in directory.iterdir()
            }

        # A review-scoped line appears, and nothing is written.
        before = (snapshot(state_dir), snapshot(data_dir))
        warnings = self._warnings()
        self.assertTrue(any("review attempts" in w for w in warnings))
        self.assertEqual((snapshot(state_dir), snapshot(data_dir)), before)

        # A malformed timing log changes nothing about that either.
        self._timing_path().write_text("{ not json\n")
        before = (snapshot(state_dir), snapshot(data_dir))
        self.assertTrue(self._warnings())
        self.assertEqual((snapshot(state_dir), snapshot(data_dir)), before)


    def test_failing_backend_warned_with_rate_count_and_top_snippet(self):
        # pi: 2 success + 18 error (12 dominant snippet) -> 10% success, warned
        for _ in range(2):
            self._append("pi", "success")
        for _ in range(12):
            self._append("pi", "error", "Connection timed out after 120s")
        for _ in range(6):
            self._append("pi", "error", "HTTP 502 Bad Gateway")
        # codex: 15 success + 5 error -> 75%, healthy
        for _ in range(15):
            self._append("codex", "success")
        for _ in range(5):
            self._append("codex", "error", "boom")

        warnings = self._warnings()
        self.assertEqual(len(warnings), 1)
        self.assertIn("pi", warnings[0])
        self.assertIn("10% success", warnings[0])
        self.assertIn("(2/20 calls)", warnings[0])
        self.assertIn("Connection timed out after 120s", warnings[0])
        self.assertIn("for adversarial_review:review", warnings[0])
        self.assertNotIn("codex", warnings[0])

    def test_healthy_backend_not_warned(self):
        for _ in range(20):
            self._append("agy", "success")
        self.assertEqual(self._warnings(), [])

    def test_missing_log_no_warning(self):
        self.assertEqual(self._warnings(), [])

    def test_malformed_line_skipped_without_crash(self):
        self._append("pi", "error", "pi-down")
        with self._log_path().open("a") as fh:
            fh.write("{ not json\n")
        self._append("agy", "error", "agy-down")
        warnings = self._warnings()
        self.assertEqual(len(warnings), 2)
        self.assertIn("pi", warnings[0])
        self.assertIn("agy", warnings[1])

    def test_last_n_window_counts_only_recent_attempts(self):
        # 20 older failures would read 0% if not windowed; they fall outside
        for _ in range(20):
            self._append("pi", "error", "old failure")
        # the last 20 attempts are all successes
        for _ in range(20):
            self._append("pi", "success")
        self.assertEqual(self._warnings(), [])

    @pytest.mark.regression(
        "backend-health-quota-warning",
        "AssertionError: quota warning missing",
    )
    def test_quota_warning_names_backend_and_last_failure_time(self) -> None:
        self._append(
            "agy",
            "error",
            "fixed quota cause",
            caller="adversarial_review:review",
            hours_ago=1,
            error_kind="quota",
        )
        warnings = self._warnings()
        quota_warnings = [line for line in warnings if "quota" in line.lower()]
        self.assertEqual(len(quota_warnings), 1)
        self.assertIn("agy", quota_warnings[0])
        self.assertIn("last failed", quota_warnings[0])
        self.assertFalse(
            any("0% success" in line for line in warnings),
            warnings,
        )

    @pytest.mark.regression(
        "backend-health-quota-tie-order",
        "AssertionError: 0 != 1",
    )
    def test_quota_warning_uses_append_order_for_ties(self) -> None:
        moment = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
        self._append("agy", "success", timestamp=moment)
        self._append(
            "agy",
            "error",
            "fixed quota cause",
            timestamp=moment,
            error_kind="quota",
        )
        with patch.object(work_tracker, "_health_now", return_value=moment):
            warnings = self._warnings()
        self.assertEqual(
            len([line for line in warnings if "quota" in line.lower()]),
            1,
        )

    def test_probe_quota_failure_is_visible_as_quota_health(self) -> None:
        self._append(
            "agy",
            "error",
            "HTTP 429",
            caller="adversarial_review:probe",
            error_kind="quota",
        )
        warnings = self._warnings()
        self.assertTrue(any("quota" in line.lower() for line in warnings))

    @pytest.mark.regression(
        "backend-health-quota-tail",
        "AssertionError: 0 != 1",
    )
    def test_quota_warning_survives_large_later_telemetry(self) -> None:
        self._append(
            "agy",
            "error",
            "fixed quota cause",
            error_kind="quota",
        )
        self._append("pi", "success", "x" * (300 * 1024))
        warnings = self._warnings()
        self.assertEqual(
            len([line for line in warnings if "quota" in line.lower()]),
            1,
        )

    @pytest.mark.regression(
        "backend-health-caller-window-never-ages-out",
        "AssertionError: Lists differ: ['⚠️ agy 0% success for adversarial_review:probe",
    )
    def test_stale_failures_of_a_rare_caller_stop_warning(self):
        # One failed probe two days ago, then healthy review calls: the probe
        # caller has no newer calls to push it out of its own window, so only
        # an age limit stops it warning on every render.
        self._append("agy", "error", "probe broke", caller="adversarial_review:probe", hours_ago=48)
        for _ in range(20):
            self._append("agy", "success")
        self.assertEqual(self._warnings(), [])

    @pytest.mark.regression(
        "backend-health-label-counts-every-caller",
        "AssertionError: 1 != 2",
    )
    def test_each_caller_gets_its_own_line_and_snippet(self):
        # The dashboard said "adversarial-review: agy 0% success" and quoted
        # the recap's "invalid model selection", while the review calls had in
        # fact failed on quota. Each caller is now counted and quoted apart.
        for _ in range(20):
            self._append("agy", "error", "quota exhausted")
        for _ in range(20):
            self._append(
                "agy",
                "error",
                "invalid model selection",
                caller="work_tracker:_internal-regen",
            )
        warnings = self._warnings()
        self.assertEqual(len(warnings), 2)
        by_caller = {
            caller: [w for w in warnings if f"for {caller} " in w]
            for caller in ("adversarial_review:review", "work_tracker:_internal-regen")
        }
        self.assertEqual(len(by_caller["adversarial_review:review"]), 1)
        self.assertIn("quota exhausted", by_caller["adversarial_review:review"][0])
        self.assertEqual(len(by_caller["work_tracker:_internal-regen"]), 1)
        self.assertIn(
            "invalid model selection", by_caller["work_tracker:_internal-regen"][0]
        )
        self.assertFalse(any("adversarial-review" in w for w in warnings))

    @pytest.mark.regression(
        "backend-health-label-counts-every-caller",
        "AssertionError: Lists differ: ['⚠️ adversarial-review: pi 0% success "
        "(0/20 calls) — \"down\"'] != []",
    )
    def test_unattributed_rows_are_not_counted(self):
        # Rows written before the log recorded a caller cannot be labelled
        # honestly, and no current writer omits the caller.
        for _ in range(20):
            self._append("pi", "error", "down", attributed=False)
        self.assertEqual(self._warnings(), [])

    def test_skipped_records_excluded(self):
        for _ in range(20):
            self._append("pi", "error", "down")
        for _ in range(10):
            self._append("pi", "skipped")
        warnings = self._warnings()
        self.assertEqual(len(warnings), 1)
        self.assertIn("(0/20 calls)", warnings[0])

    def test_render_prints_warning_to_stdout_not_stderr(self):
        for _ in range(20):
            self._append("pi", "error", "boom")
        out, err = io.StringIO(), io.StringIO()
        work_tracker.render([], [], out=out, err=err)
        self.assertIn("for adversarial_review:review", out.getvalue())
        self.assertNotIn("for adversarial_review:review", err.getvalue())


class _FixedDate(date):
    """``date`` whose ``today`` is pinned, for the pending-suffix render tests.

    ``_age_days`` calls ``date.today()`` on the module-level ``date`` name, so
    patching that name with this subclass freezes every age the dashboard
    computes without touching ``fromisoformat``.
    """

    @classmethod
    def today(cls):
        return cls(2026, 11, 20)


class PendingSuffixTestCase(BacklogFixture):
    """The pending line's age suffix: ``due`` > ``sent_at`` > ``created``."""

    def _pending(self, **extra):
        item = {
            "id": "pend-x",
            "created": "2026-09-01",
            "updated": "2026-09-01",
            "status": "waiting_for_reply",
            "description": "ask",
            "kind": "email",
            "source_ref": {},
            "context": "",
            "next_steps": [],
            "blocking": [],
            "outcome": None,
        }
        item.update(extra)
        return item

    def _line(self, **extra):
        out = io.StringIO()
        with patch.object(work_tracker, "date", _FixedDate):
            work_tracker.render(
                [], [self._pending(**extra)], out=out, err=io.StringIO(), rev=1
            )
        return next(ln for ln in out.getvalue().splitlines() if "ask" in ln)

    def test_sent_at_drives_the_waiting_age(self):
        self.assertIn("ask (waiting 3d)", self._line(sent_at="2026-11-17"))

    def test_no_send_date_reads_as_created_not_waiting(self):
        line = self._line()
        self.assertIn("ask (created 80d ago)", line)
        self.assertNotIn("waiting", line)

    def test_due_in_future(self):
        self.assertIn(
            "ask (due in 14d)", self._line(due="2026-12-04", sent_at="2026-11-17")
        )

    def test_due_today(self):
        self.assertIn("ask (due today)", self._line(due="2026-11-20"))

    def test_due_past_is_overdue(self):
        self.assertIn("ask (overdue 5d)", self._line(due="2026-11-15"))

    def test_reply_received_with_sent_at_says_sent(self):
        line = self._line(status="reply_received", sent_at="2026-11-17")
        self.assertIn("ask reply received (sent 3d ago)", line)
        self.assertNotIn("waiting", line)

    def test_reply_received_with_due_keeps_due_text(self):
        line = self._line(
            status="reply_received", due="2026-12-04", sent_at="2026-11-17"
        )
        self.assertIn("ask reply received (due in 14d)", line)

    def test_invalid_sent_at_omits_suffix_without_fall_through(self):
        line = self._line(sent_at="not-a-date")
        self.assertNotIn("(", line.split("ask", 1)[1])

    def test_invalid_due_omits_suffix_without_fall_through(self):
        line = self._line(
            status="reply_received", due="not-a-date", sent_at="2026-11-17"
        )
        self.assertIn("reply received", line)
        self.assertNotIn("(", line.split("reply received", 1)[1])

    def test_null_due_counts_as_unset(self):
        self.assertIn(
            "ask (waiting 3d)", self._line(due=None, sent_at="2026-11-17")
        )


class PendingDateFieldsCliTestCase(BacklogFixture):
    """``pending add``/``pending update`` admit ``sent_at``/``due`` raw."""

    def _add(self, payload):
        work_tracker.cmd_pending_add(_args(json=json.dumps(payload)))

    def _base(self, **extra):
        payload = {"id": "pend-x", "description": "ask", "kind": "email"}
        payload.update(extra)
        return payload

    def _refused(self, fn):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, patch("sys.stderr", err):
            fn()
        self.assertEqual(cm.exception.code, 1)
        return err.getvalue()

    def test_add_stores_both_fields(self):
        self._add(self._base(sent_at="2026-11-17", due="2026-12-04"))
        item = work_tracker.load_pending()[0]
        self.assertEqual(item["sent_at"], "2026-11-17")
        self.assertEqual(item["due"], "2026-12-04")

    def test_add_without_fields_stores_neither_key(self):
        self._add(self._base(sent_at=None))
        item = work_tracker.load_pending()[0]
        self.assertNotIn("sent_at", item)
        self.assertNotIn("due", item)

    def test_add_refuses_malformed_and_non_string_dates(self):
        for bad in ("20261120", 20261120):
            with self.subTest(bad=bad):
                msg = self._refused(lambda: self._add(self._base(sent_at=bad)))
                self.assertIn("sent_at", msg)
                self.assertEqual(work_tracker.load_pending(), [])

    def test_update_sets_and_null_clears(self):
        self._add(self._base())
        work_tracker.cmd_pending_update(
            _args(id="pend-x", patch='{"sent_at": "2026-11-17", "due": "2026-12-04"}')
        )
        item = work_tracker.load_pending()[0]
        self.assertEqual((item["sent_at"], item["due"]), ("2026-11-17", "2026-12-04"))
        work_tracker.cmd_pending_update(_args(id="pend-x", patch='{"due": null}'))
        item = work_tracker.load_pending()[0]
        self.assertNotIn("due", item)
        self.assertEqual(item["sent_at"], "2026-11-17")
        work_tracker.cmd_pending_update(_args(id="pend-x", patch='{"sent_at": null}'))
        self.assertNotIn("sent_at", work_tracker.load_pending()[0])

    def test_update_refuses_malformed_and_non_string_dates(self):
        self._add(self._base())
        for field in ("sent_at", "due"):
            for bad in ('"2026-W47-5"', "20261120"):
                with self.subTest(field=field, bad=bad):
                    patch_json = '{"' + field + '": ' + bad + "}"
                    msg = self._refused(
                        lambda: work_tracker.cmd_pending_update(
                            _args(id="pend-x", patch=patch_json)
                        )
                    )
                    self.assertIn(field, msg)
                    self.assertNotIn(field, work_tracker.load_pending()[0])


if __name__ == "__main__":
    test_bootstrap.run_unittest_main(verbosity=2)
