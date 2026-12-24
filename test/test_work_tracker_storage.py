#!/usr/bin/env python3
"""Tests for work_tracker_storage.py. Run with: python3 test_work_tracker_storage.py

Split out of test_work_tracker.py (2026-09-18): work_tracker_storage.py was
extracted from work_tracker_impl.py as a standalone pure-persistence module
well before this file existed, but its direct unit tests stayed behind in
the mega test file. Everything else in test_work_tracker.py exercises
work_tracker_impl.py's CLI surface end-to-end (a characterization tier, not
unit tests of an extracted module), which is why it isn't also split by
this same rule -- see agent-scripts/AGENTS.md's "work_tracker stack: module
map" for the pure-logic-vs-orchestration boundary that decides this.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402
from pytest_shim import pytest

import work_tracker  # noqa: E402
import work_tracker_storage  # noqa: E402
import test_layouts  # noqa: E402
import cli_common  # noqa: E402


def make_item(slug, summary=None):
    return {
        "id": slug,
        "created": "2026-01-01",
        "updated": "2026-01-01",
        "status": "open",
        "summary": summary or f"Summary of {slug}",
        "category": "feature",
        "blocked_by": [],
        "related_files": [],
        "context": "",
        "next_steps": "",
    }


class BacklogStorageExtractionTestCase(unittest.TestCase):
    """Tests for the extracted work_tracker_storage module and storage boundary."""

    def test_storage_module_import_and_exports(self):
        expected_exports = [
            "load_items",
            "save_items",
            "load_pending",
            "save_pending",
            "load_rev",
            "bump_rev",
            "backlog_lock",
            "out_of_scope_lock",
            "append_journal_event",
            "read_journal_entries",
            "journal_entry",
            "parse_journal_ts",
            "journal_last_entry_within",
            "backup_before_bulk_delete",
            "load_runs",
            "write_runs_file",
            "append_run_record",
            "load_out_of_scope_index",
            "save_out_of_scope_index",
            "out_of_scope_md_path",
            "load_recap_cache",
            "save_recap_cache",
            "machine_id",
        ]
        for name in expected_exports:
            self.assertTrue(
                hasattr(work_tracker_storage, name),
                f"work_tracker_storage is missing expected export: {name}",
            )

    def test_storage_reexports_in_work_tracker_impl(self):
        for name in (
            "load_items",
            "save_items",
            "load_pending",
            "save_pending",
            "load_rev",
            "bump_rev",
            "backlog_lock",
            "out_of_scope_lock",
            "append_journal_event",
            "read_journal_entries",
            "machine_id",
        ):
            self.assertTrue(
                hasattr(work_tracker, name),
                f"work_tracker (impl) missing backward-compatible export: {name}",
            )

    def test_both_modules_resolve_the_same_store_per_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = test_layouts.SandboxHome(Path(tmp))
            with home.activated():
                items_file = home.toolkit_home / "data" / "backlog" / "items.json"
                items_file.parent.mkdir(parents=True)
                items_file.write_text(
                    json.dumps(
                        {
                            "schema_version": 2,
                            "items": [
                                make_item("storage-item-1", summary="from items")
                            ],
                        }
                    )
                )
                # Via work_tracker
                items1 = work_tracker.load_items()
                self.assertEqual([i["id"] for i in items1], ["storage-item-1"])
                # Via work_tracker_storage default resolution
                items2 = work_tracker_storage.load_items()
                self.assertEqual([i["id"] for i in items2], ["storage-item-1"])

                # Saving via storage updates the same file
                items2.append(make_item("storage-item-2", summary="added"))
                work_tracker_storage.save_items(items2)
                reloaded = work_tracker.load_items()
                self.assertEqual(
                    [i["id"] for i in reloaded], ["storage-item-1", "storage-item-2"]
                )

    def test_storage_lock_reentrancy(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            lock_file = tmp_path / ".test.lock"
            # Same-thread nested acquisition should not block
            with work_tracker_storage.backlog_lock(
                data_dir=tmp_path, lock_file=lock_file
            ), work_tracker_storage.backlog_lock(
                data_dir=tmp_path, lock_file=lock_file
            ):
                pass

    def test_archive_storage_roundtrip_and_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_path = Path(tmp) / "items-archive.json"
            # Missing archive returns empty list
            self.assertEqual(work_tracker_storage.load_archive(archive_path), [])

            items = [
                make_item("archived-1", summary="old done item 1"),
                make_item("archived-2", summary="old done item 2"),
            ]
            work_tracker_storage.save_archive(items, archive_path)
            loaded = work_tracker_storage.load_archive(archive_path)
            self.assertEqual([i["id"] for i in loaded], ["archived-1", "archived-2"])

            # Verify schema format and indent
            content = archive_path.read_text()
            data = json.loads(content)
            self.assertEqual(data["schema_version"], 2)
            self.assertEqual(len(data["items"]), 2)
            self.assertIn("\n  ", content)  # indent=2 check

    def test_load_all_items_merges_with_live_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            items_path = Path(tmp) / "items.json"
            archive_path = Path(tmp) / "items-archive.json"

            live_items = [
                make_item("item-1", summary="live version of item 1"),
                make_item("item-live-only", summary="live only item"),
            ]
            archive_items = [
                make_item("item-1", summary="archived stale version of item 1"),
                make_item("item-archive-only", summary="archived only item"),
            ]

            work_tracker_storage.save_items(live_items, items_path)
            work_tracker_storage.save_archive(archive_items, archive_path)

            all_items = work_tracker_storage.load_all_items(items_path, archive_path)
            all_dict = {i["id"]: i["summary"] for i in all_items}

            self.assertEqual(
                set(all_dict.keys()), {"item-1", "item-live-only", "item-archive-only"}
            )
            # Invariant: live shadows archive on ID collision
            self.assertEqual(all_dict["item-1"], "live version of item 1")



class JournalCrashSafetyTestCase(unittest.TestCase):
    """Torn-tail tolerance and durable (flush + fsync) journal appends."""

    @pytest.mark.regression(
        "journal-append-after-torn-tail",
        "AssertionError: 'c' not found in ['a']",
    )
    def test_append_after_torn_tail_is_readable(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            jf = tmp_path / "journal.jsonl"
            jf.write_text(
                '{"ts":"2026-01-01T00:00:00+00:00","cmd":"a","rev":1}\n'
                '{"ts":"2026-01-01T00:00:01+00:00","cmd":"b",'
            )
            ok = work_tracker_storage.append_journal_event(
                {"cmd": "c"}, journal_file=jf, data_dir=tmp_path
            )
            self.assertTrue(ok)
            cmds = [
                e["cmd"]
                for e in work_tracker_storage.read_journal_entries(journal_file=jf)
            ]
            self.assertIn("c", cmds)
            self.assertNotIn("b", cmds)

    def test_read_tolerates_torn_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            jf = Path(tmp) / "journal.jsonl"
            jf.write_text(
                '{"ts":"2026-01-01T00:00:00+00:00","cmd":"a","rev":1}\n'
                '{"ts":"2026-01-01T00:00:01+00:00","cmd":"b",'
            )
            entries = work_tracker_storage.read_journal_entries(journal_file=jf)
            self.assertEqual([e["cmd"] for e in entries], ["a"])

    @pytest.mark.regression(
        "journal-append-fsync-failure-nonfatal",
        "AssertionError: True is not false",
    )
    def test_append_fsync_failure_returns_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            jf = tmp_path / "journal.jsonl"
            with patch.object(
                work_tracker_storage.os, "fsync", side_effect=OSError("disk failure")
            ):
                ok = work_tracker_storage.append_journal_event(
                    {"cmd": "x"}, journal_file=jf, data_dir=tmp_path
                )
            self.assertFalse(ok)

    @pytest.mark.regression(
        "journal-append-fsyncs-journal-parent",
        "AssertionError: False is not true",
    )
    def test_append_fsyncs_journal_parent_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            sub = Path(tmp) / "custom"
            sub.mkdir()
            jf = sub / "journal.jsonl"
            called_dirs = []
            with patch.object(
                work_tracker_storage, "_fsync_dir", side_effect=called_dirs.append
            ):
                ok = work_tracker_storage.append_journal_event(
                    {"cmd": "x"}, journal_file=jf
                )
            self.assertTrue(ok)
            self.assertEqual(len(called_dirs), 1)
            self.assertTrue(called_dirs[0] == jf.parent)

    def test_shared_fsync_dir_raises_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            cli_common.os, "fsync", side_effect=OSError("disk failure")
        ), self.assertRaises(OSError):
            cli_common.fsync_dir(Path(tmp))

    def test_store_loaders_name_the_corrupt_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("{bad")
            with self.assertRaises(work_tracker_storage.StoreLoadError) as probe:
                work_tracker_storage._load_store(bad, lambda: bad, "probe", 1)
            self.assertIn(f"probe file corrupted at {bad}", str(probe.exception))
            wrong = Path(tmp) / "wrong.json"
            wrong.write_text('{"schema_version": 99, "items": []}')
            loaders = (
                (work_tracker_storage.load_items, "backlog", 2),
                (work_tracker_storage.load_archive, "archive", 2),
                (work_tracker_storage.load_pending, "pending-items", 1),
            )
            for loader, label, version in loaders:
                with self.assertRaises(work_tracker_storage.StoreLoadError) as exc:
                    loader(bad)
                self.assertIn(f"{label} file corrupted at {bad}", str(exc.exception))
                with self.assertRaises(work_tracker_storage.StoreLoadError) as exc:
                    loader(wrong)
                self.assertIn(f"is not schema_version {version}", str(exc.exception))


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
