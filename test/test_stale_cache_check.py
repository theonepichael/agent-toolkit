#!/usr/bin/env python3
"""Tests for stale_cache_check.py, through main() with fixture transcripts."""

import io
import json
import os
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402
from pytest_shim import pytest
import stale_cache_check  # noqa: E402

NOW = datetime(2026, 12, 14, 20, 0, tzinfo=UTC)


def assistant(
    at: datetime,
    *,
    msg_id: str = "msg_a",
    read: int = 0,
    write_5m: int = 0,
    write_1h: int = 0,
    fresh_input: int = 2,
    sidechain: bool = False,
) -> dict[str, object]:
    return {
        "type": "assistant",
        "isSidechain": sidechain,
        "timestamp": at.isoformat().replace("+00:00", "Z"),
        "message": {
            "id": msg_id,
            "role": "assistant",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {
                "input_tokens": fresh_input,
                "cache_read_input_tokens": read,
                "cache_creation_input_tokens": write_5m + write_1h,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": write_5m,
                    "ephemeral_1h_input_tokens": write_1h,
                },
            },
        },
    }


def user(at: datetime) -> dict[str, object]:
    return {
        "type": "user",
        "timestamp": at.isoformat().replace("+00:00", "Z"),
        "message": {"role": "user", "content": "hi"},
    }


class StaleCacheCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.transcript = self.tmp / "session.jsonl"
        env = {"STALE_CACHE_STATE_DIR": str(self.tmp / "state")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ("STALE_CACHE_CHECK", "STALE_CACHE_MIN_TOKENS"):
            os.environ.pop(key, None)

    def write(self, *entries: dict[str, object], tail: str = "") -> None:
        text = "".join(json.dumps(e) + "\n" for e in entries) + tail
        self.transcript.write_text(text, encoding="utf-8")

    def run_hook(
        self, hook_input: object | None = None, now: datetime = NOW
    ) -> dict[str, object] | None:
        if hook_input is None:
            hook_input = self.typed("a typed prompt")
        out = io.StringIO()
        code = stale_cache_check.main(
            [], stdin=io.StringIO(json.dumps(hook_input)), stdout=out, now=now
        )
        self.assertEqual(code, 0)
        text = out.getvalue()
        if not text:
            return None
        self.assertEqual(text.count("\n"), 1, text)  # exactly one JSON object
        return json.loads(text)

    def typed(self, prompt: object) -> dict[str, object]:
        return {
            "session_id": "sess-1",
            "transcript_path": str(self.transcript),
            "prompt": prompt,
        }

    def assert_blocks(self, result: dict[str, object] | None) -> None:
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.get("decision"), "block")

    def assert_diagnostic(self, result: dict[str, object] | None, what: str) -> None:
        self.assertIsNotNone(result)
        assert result is not None
        self.assertNotIn("decision", result)
        self.assertIn(what, str(result.get("systemMessage")))

    # -- decisions ---------------------------------------------------------

    def test_fresh_cache_allows_silently(self) -> None:
        self.write(assistant(NOW - timedelta(minutes=2), read=300_000))
        self.assertIsNone(self.run_hook())

    def test_large_cache_idle_past_an_hour_blocks_then_allows_the_resubmit(
        self,
    ) -> None:
        self.write(
            user(NOW - timedelta(hours=2, minutes=1)),
            assistant(NOW - timedelta(hours=2), read=290_000, write_1h=10_000),
        )
        first = self.run_hook()
        self.assert_blocks(first)
        assert first is not None
        self.assertIn("300,000", str(first["reason"]))
        self.assertIn("2 h 0 min", str(first["reason"]))
        self.assertIsNone(self.run_hook())

    def test_a_later_call_in_the_same_session_is_warned_about_again(self) -> None:
        self.write(assistant(NOW - timedelta(hours=2), read=300_000))
        self.assert_blocks(self.run_hook())
        self.write(assistant(NOW - timedelta(hours=2), msg_id="msg_b", read=300_000))
        self.assert_blocks(self.run_hook())

    @pytest.mark.regression(
        "stale-cache-task-report-blocked",
        "AssertionError: {'decision': 'block', 'reason': 'Paused: this "
        "session has been idle 2 h 0 min, so its prompt cache has expired. "
        "Sending now resends about 300,000 tokens of context without the cache. "
        "Run /compact or /clear first, or press Enter to send the prompt "
        "anyway.'} is not None",
    )
    def test_task_report_is_allowed_and_leaves_the_typed_prompt_blocked(
        self,
    ) -> None:
        self.write(assistant(NOW - timedelta(hours=2), read=300_000))
        report = "<task-notification>\n<task-id>t1</task-id>\n</task-notification>"
        self.assertIsNone(self.run_hook(self.typed(report)))
        with_tag_later = self.typed(f"please note: {report}")
        self.assert_blocks(self.run_hook(with_tag_later))
        self.assertIsNone(self.run_hook(with_tag_later))
        self.write(assistant(NOW - timedelta(hours=2), msg_id="msg_b", read=300_000))
        self.assert_blocks(
            self.run_hook(self.typed("<task-notification-example>typed"))
        )

    def test_prompt_text_the_hook_cannot_read_is_allowed_with_a_diagnostic(
        self,
    ) -> None:
        self.write(assistant(NOW - timedelta(hours=2), read=300_000))
        no_text = {"session_id": "sess-1", "transcript_path": str(self.transcript)}
        self.assert_diagnostic(self.run_hook(no_text), "prompt")
        self.assert_diagnostic(self.run_hook(self.typed({"kind": "text"})), "prompt")
        self.assert_blocks(self.run_hook())  # neither used up the marker

    def test_one_hour_write_idle_twelve_minutes_allows(self) -> None:
        self.write(assistant(NOW - timedelta(minutes=12), read=10_000, write_1h=290_000))
        self.assertIsNone(self.run_hook())

    def test_five_minute_rebuild_idle_twelve_minutes_blocks(self) -> None:
        self.write(assistant(NOW - timedelta(minutes=12), write_5m=300_000))
        self.assert_blocks(self.run_hook())

    def test_large_read_with_small_five_minute_write_needs_the_hour(self) -> None:
        self.write(assistant(NOW - timedelta(minutes=12), read=300_000, write_5m=500))
        self.assertIsNone(self.run_hook())
        self.write(assistant(NOW - timedelta(hours=2), read=300_000, write_5m=500))
        self.assert_blocks(self.run_hook())

    def test_large_uncached_input_does_not_count(self) -> None:
        self.write(
            assistant(NOW - timedelta(hours=2), read=50_000, fresh_input=400_000)
        )
        self.assertIsNone(self.run_hook())

    def test_threshold_comes_from_the_environment(self) -> None:
        os.environ["STALE_CACHE_MIN_TOKENS"] = "1000"
        self.write(assistant(NOW - timedelta(hours=2), read=5_000))
        self.assert_blocks(self.run_hook())

    def test_disabled_check_stays_silent(self) -> None:
        os.environ["STALE_CACHE_CHECK"] = "0"
        self.write(assistant(NOW - timedelta(hours=2), read=300_000))
        self.assertIsNone(self.run_hook())

    def test_sidechain_calls_are_not_the_snapshot(self) -> None:
        self.write(
            assistant(NOW - timedelta(minutes=1), read=300_000),
            assistant(NOW - timedelta(hours=2), msg_id="msg_sub", read=300_000,
                      sidechain=True),
        )
        self.assertIsNone(self.run_hook())

    def test_duplicate_rows_for_one_call_are_one_snapshot(self) -> None:
        # Three rows repeat one 100K call; summed they would cross 200K.
        row = assistant(NOW - timedelta(hours=2), read=100_000)
        self.write(row, row, row)
        self.assertIsNone(self.run_hook())

    def test_small_cold_context_allows(self) -> None:
        self.write(assistant(NOW - timedelta(hours=5), read=150_000, write_1h=1_000))
        self.assertIsNone(self.run_hook())

    def test_uncached_input_does_not_count_on_the_five_minute_path(self) -> None:
        self.write(
            assistant(NOW - timedelta(minutes=12), write_5m=50_000, fresh_input=400_000)
        )
        self.assertIsNone(self.run_hook())

    def test_sidechain_only_transcript_allows_silently(self) -> None:
        self.write(assistant(NOW - timedelta(hours=2), read=300_000, sidechain=True))
        self.assertIsNone(self.run_hook())

    def test_line_separator_inside_a_message_is_not_a_record_break(self) -> None:
        note = user(NOW - timedelta(minutes=30))
        note["message"] = {"role": "user", "content": "a\u2028b\u2029c"}
        self.write(assistant(NOW - timedelta(hours=2), read=300_000))
        with self.transcript.open("a", encoding="utf-8") as f:
            f.write(json.dumps(note, ensure_ascii=False) + "\n")
        self.assert_blocks(self.run_hook())

    # -- no evidence -------------------------------------------------------

    def test_no_assistant_call_yet_allows_silently(self) -> None:
        self.write(user(NOW))
        self.assertIsNone(self.run_hook())

    def test_missing_transcript_allows_silently(self) -> None:
        self.assertIsNone(self.run_hook())

    def test_partial_final_line_is_ignored(self) -> None:
        self.write(assistant(NOW - timedelta(hours=2), read=300_000), tail='{"type": "ass')
        self.assert_blocks(self.run_hook())

    def test_tail_starting_mid_line_still_reads_the_last_call(self) -> None:
        filler = user(NOW - timedelta(hours=3))
        filler["message"] = {"role": "user", "content": "x" * 4096}
        with mock.patch.object(stale_cache_check, "TAIL_BYTES", 3000):
            self.write(filler, assistant(NOW - timedelta(hours=2), read=300_000))
            self.assert_blocks(self.run_hook())

    # -- diagnostics -------------------------------------------------------

    def test_truncated_tail_without_a_call_is_a_diagnostic(self) -> None:
        big = user(NOW)
        big["message"] = {"role": "user", "content": "x" * 5000}
        with mock.patch.object(stale_cache_check, "TAIL_BYTES", 3000):
            self.write(assistant(NOW - timedelta(hours=2), read=300_000), big)
            self.assert_diagnostic(self.run_hook(), "last 4 MB")

    def test_assistant_lines_without_usage_are_format_drift(self) -> None:
        row = assistant(NOW - timedelta(hours=2), read=300_000)
        message = row["message"]
        assert isinstance(message, dict)
        message["tokens"] = message.pop("usage")
        self.write(row)
        self.assert_diagnostic(self.run_hook(), "no usage")

    def test_lines_without_a_type_are_format_drift(self) -> None:
        self.write({"kind": "assistant", "payload": {}})
        self.assert_diagnostic(self.run_hook(), "no type")

    def test_malformed_usage_is_a_diagnostic_not_a_block(self) -> None:
        row = assistant(NOW - timedelta(hours=2), read=300_000)
        message = row["message"]
        assert isinstance(message, dict)
        usage = message["usage"]
        assert isinstance(usage, dict)
        usage["cache_read_input_tokens"] = "300000"
        self.write(row)
        self.assert_diagnostic(self.run_hook(), "cache_read_input_tokens")

    def test_unzoned_timestamp_is_a_diagnostic(self) -> None:
        row = assistant(NOW - timedelta(hours=2), read=300_000)
        row["timestamp"] = "2026-12-14T18:00:00"
        self.write(row)
        self.assert_diagnostic(self.run_hook(), "timestamp")

    def test_unsafe_message_id_is_a_diagnostic(self) -> None:
        self.write(assistant(NOW - timedelta(hours=2), msg_id="../x", read=300_000))
        self.assert_diagnostic(self.run_hook(), "id")
        self.assertFalse((self.tmp / "state").exists())  # nothing was claimed

    def test_unsafe_session_id_is_a_diagnostic(self) -> None:
        self.write(assistant(NOW - timedelta(hours=2), read=300_000))
        result = self.run_hook(
            {"session_id": "../evil", "transcript_path": str(self.transcript)}
        )
        self.assert_diagnostic(result, "session_id")

    def test_unparseable_middle_line_is_a_diagnostic(self) -> None:
        self.transcript.write_text(
            "not json\n" + json.dumps(assistant(NOW - timedelta(hours=2), read=300_000))
            + "\n",
            encoding="utf-8",
        )
        self.assert_diagnostic(self.run_hook(), "unparseable")

    def test_unwritable_state_dir_is_a_diagnostic_not_a_block(self) -> None:
        blocker = self.tmp / "file"
        blocker.write_text("")
        os.environ["STALE_CACHE_STATE_DIR"] = str(blocker / "state")
        self.write(assistant(NOW - timedelta(hours=2), read=300_000))
        result = self.run_hook()
        self.assertIsNotNone(result)
        assert result is not None
        self.assertNotIn("decision", result)
        self.assertIn("systemMessage", result)

    def test_newer_unreadable_call_is_never_skipped_for_an_older_one(self) -> None:
        newer = assistant(NOW - timedelta(minutes=1), msg_id="msg_new")
        message = newer["message"]
        assert isinstance(message, dict)
        message["usage"] = []
        self.write(assistant(NOW - timedelta(hours=2), read=300_000), newer)
        self.assert_diagnostic(self.run_hook(), "no usage")

    def test_non_object_line_is_format_drift(self) -> None:
        self.transcript.write_text(
            json.dumps([assistant(NOW - timedelta(hours=2), read=300_000)]) + "\n",
            encoding="utf-8",
        )
        self.assert_diagnostic(self.run_hook(), "not a JSON object")

    def test_transcript_that_is_not_a_regular_file_is_a_diagnostic(self) -> None:
        result = self.run_hook({"session_id": "s", "transcript_path": str(self.tmp)})
        self.assert_diagnostic(result, "regular file")

    def test_nul_in_transcript_path_is_a_diagnostic_not_a_crash(self) -> None:
        result = self.run_hook({"session_id": "s", "transcript_path": "a\u0000b"})
        self.assert_diagnostic(result, "ValueError")

    def test_unreadable_stdin_is_a_diagnostic_not_a_crash(self) -> None:
        out = io.StringIO()
        code = stale_cache_check.main([], stdin=io.StringIO("{not json"), stdout=out, now=NOW)
        self.assertEqual(code, 0)
        self.assert_diagnostic(json.loads(out.getvalue()), "not readable JSON")

    def test_invalid_threshold_is_a_diagnostic(self) -> None:
        self.write(assistant(NOW - timedelta(hours=2), read=300_000))
        for bad in ("lots", "0"):
            with self.subTest(bad=bad):
                os.environ["STALE_CACHE_MIN_TOKENS"] = bad
                self.assert_diagnostic(self.run_hook(), "STALE_CACHE_MIN_TOKENS")

    def test_exactly_an_hour_idle_is_not_yet_cold(self) -> None:
        self.write(assistant(NOW - timedelta(hours=1), read=300_000))
        self.assertIsNone(self.run_hook())

    def test_out_of_range_timestamp_is_a_diagnostic(self) -> None:
        row = assistant(NOW - timedelta(hours=2), read=300_000)
        row["timestamp"] = "0001-01-01T00:00:00+01:00"
        self.write(row)
        self.assert_diagnostic(self.run_hook(), "out of range")

    def test_non_object_hook_input_is_a_diagnostic(self) -> None:
        self.assert_diagnostic(self.run_hook(["not", "an", "object"]), "hook input")


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
