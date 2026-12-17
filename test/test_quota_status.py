#!/usr/bin/env python3
"""Tests for quota_status.py. Run with: python3 test_quota_status.py

Covers the per-harness adapters (agy, codex, claude) and the cooldown
consult helper with recorded fixtures only — no real vendor CLI is ever run.
The subprocess boundary is injected (a fake ``run`` for agy, a fake ``spawn``
for codex), so these tests exercise parsing and validation, not live
accounts. The agy/codex fixtures are verbatim captures of the observed
machine output; the account id, credit id/title, and plan type appear in the
codex fixture on purpose, to prove the adapter never copies them.
"""

import io
import json
import queue
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402
from pytest_shim import pytest
import quota_status  # noqa: E402


def _completed(stdout: str, returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], returncode, stdout, "")


AGY_USAGE_JSON = json.dumps(
    {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 0,
                                "reset_time": "2026-12-21T20:30:42Z",
                            },
                            {
                                "id": "gemini-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "disabled": True,
                                "remaining_fraction": 0.9997333288192749,
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 1,
                            },
                            {
                                "id": "3p-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": 1,
                            },
                        ],
                    },
                ],
            },
        },
    }
)

CODEX_RESULT = {
    "ordinaryUsageAllowed": True,
    "rateLimits": {
        "limitId": "codex",
        "primary": {"usedPercent": 45, "windowDurationMins": 300, "resetsAt": 1797556435},
        "secondary": {"usedPercent": 65, "windowDurationMins": 10080, "resetsAt": 1798050468},
        "credits": {"hasCredits": True, "unlimited": False, "balance": "2229.0281362500"},
        "rateLimitReachedType": None,
        "planType": "plus",
    },
    "rateLimitsByLimitId": {"codex": {}},
    "rateLimitResetCredits": {
        "availableCount": 1,
        "credits": [
            {
                "id": "RateLimitResetCredit_306b3feb2444819199a1a562c9e55313",
                "resetType": "codexRateLimits",
                "status": "available",
                "grantedAt": 1795669941,
                "title": "Full reset (Weekly + 5 hr)",
                "description": "Thanks for using Codex!",
            }
        ],
    },
    "accountId": "891d6201-6430-417a-b01d-d1886f92003e",
}


class AgyBucketTests(unittest.TestCase):
    def test_weekly_exhausted_bucket_maps_percent_and_reset(self) -> None:
        bucket = quota_status._agy_bucket(
            {
                "id": "gemini-weekly",
                "window": "weekly",
                "remaining_fraction": 0,
                "reset_time": "2026-12-21T20:30:42Z",
            }
        )
        self.assertEqual(bucket["pool"], "gemini-weekly")
        self.assertEqual(bucket["window"], "weekly")
        self.assertEqual(bucket["percent_used"], 100.0)
        self.assertIsNotNone(bucket["resets_at"])
        self.assertIsNone(bucket["credits"])

    def test_disabled_bucket_reports_null_percent_and_reset(self) -> None:
        bucket = quota_status._agy_bucket(
            {
                "id": "gemini-5h",
                "window": "5h",
                "disabled": True,
                "remaining_fraction": 0.9997,
            }
        )
        self.assertIsNone(bucket["percent_used"])
        self.assertIsNone(bucket["resets_at"])

    def test_remaining_fraction_out_of_range_is_format_changed(self) -> None:
        with self.assertRaises(quota_status.QuotaFormatError):
            quota_status._agy_bucket(
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.2}
            )

    def test_bool_remaining_fraction_is_format_changed(self) -> None:
        with self.assertRaises(quota_status.QuotaFormatError):
            quota_status._agy_bucket(
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": True}
            )

    def test_unsafe_pool_id_is_format_changed(self) -> None:
        with self.assertRaises(quota_status.QuotaFormatError):
            quota_status._agy_bucket(
                {"id": "account id", "window": "weekly", "remaining_fraction": 0.5}
            )


class AgyReadTests(unittest.TestCase):
    def test_read_agy_maps_all_buckets(self) -> None:
        buckets = quota_status._read_agy(run=lambda *a, **k: _completed(AGY_USAGE_JSON))
        self.assertEqual(len(buckets), 4)
        self.assertEqual(buckets[0]["percent_used"], 100.0)
        self.assertIsNone(buckets[1]["percent_used"])

    def test_read_agy_nonzero_exit_is_unknown(self) -> None:
        self.assertIsNone(
            quota_status._read_agy(run=lambda *a, **k: _completed("", returncode=1))
        )

    def test_read_agy_missing_cli_is_unknown(self) -> None:
        def run(*a, **k):
            raise OSError("no agy")

        self.assertIsNone(quota_status._read_agy(run=run))

    def test_read_agy_malformed_json_is_format_changed(self) -> None:
        with self.assertRaises(quota_status.QuotaFormatError):
            quota_status._read_agy(run=lambda *a, **k: _completed("not json"))

    def test_read_agy_missing_groups_is_format_changed(self) -> None:
        with self.assertRaises(quota_status.QuotaFormatError):
            quota_status._read_agy(
                run=lambda *a, **k: _completed(json.dumps({"status": "SUCCESS"}))
            )

    def test_read_agy_empty_groups_is_empty_result(self) -> None:
        payload = json.dumps({"status": "SUCCESS", "command": {"data": {"groups": []}}})
        self.assertEqual(quota_status._read_agy(run=lambda *a, **k: _completed(payload)), [])


class CodexBucketTests(unittest.TestCase):
    def test_codex_maps_windows_and_credits(self) -> None:
        buckets = quota_status._codex_buckets(CODEX_RESULT)
        self.assertEqual(len(buckets), 2)
        self.assertEqual(buckets[0]["pool"], "codex")
        self.assertEqual(buckets[0]["window"], "primary")
        self.assertEqual(buckets[0]["percent_used"], 45.0)
        self.assertEqual(buckets[1]["window"], "secondary")
        self.assertEqual(buckets[0]["credits"], "2229.0281362500")

    def test_codex_does_not_leak_account_or_credit_details(self) -> None:
        serialized = [quota_status._serialize(b) for b in quota_status._codex_buckets(CODEX_RESULT)]
        text = json.dumps(serialized)
        self.assertNotIn("891d6201", text)  # accountId
        self.assertNotIn("RateLimitResetCredit_", text)  # credit id
        self.assertNotIn("Full reset", text)  # credit title
        self.assertNotIn("plus", text)  # plan type is never printed

    def test_codex_both_windows_null_with_balance_emits_credit_record(self) -> None:
        result = {
            "rateLimits": {
                "limitId": "codex",
                "primary": None,
                "secondary": None,
                "credits": {"hasCredits": True, "unlimited": False, "balance": "12.5"},
            }
        }
        buckets = quota_status._codex_buckets(result)
        self.assertEqual(len(buckets), 1)
        self.assertIsNone(buckets[0]["window"])
        self.assertIsNone(buckets[0]["percent_used"])
        self.assertEqual(buckets[0]["credits"], "12.5")

    def test_codex_both_windows_null_no_balance_is_empty(self) -> None:
        result = {"rateLimits": {"limitId": "codex", "primary": None, "secondary": None}}
        self.assertEqual(quota_status._codex_buckets(result), [])

    def test_codex_missing_rate_limits_is_format_changed(self) -> None:
        with self.assertRaises(quota_status.QuotaFormatError):
            quota_status._codex_buckets({})

    def test_codex_wrong_typed_used_percent_is_format_changed(self) -> None:
        result = {"rateLimits": {"primary": {"usedPercent": "45", "resetsAt": 1}}}
        with self.assertRaises(quota_status.QuotaFormatError):
            quota_status._codex_buckets(result)

    def test_codex_unsafe_limit_id_is_format_changed(self) -> None:
        result = {"rateLimits": {"limitId": "account 123", "primary": {"usedPercent": 45}}}
        with self.assertRaises(quota_status.QuotaFormatError):
            quota_status._codex_buckets(result)


class CodexAtLimitTests(unittest.TestCase):
    """codex_account_at_limit: the structured "at its limit" classifier."""

    def test_reached_type_returns_true(self) -> None:
        with patch.object(
            quota_status,
            "_drive_codex",
            return_value={"rateLimits": {"rateLimitReachedType": "rate_limit_reached"}},
        ):
            self.assertTrue(quota_status.codex_account_at_limit())

    def test_exhausted_window_returns_true(self) -> None:
        with patch.object(
            quota_status,
            "_drive_codex",
            return_value={
                "rateLimits": {
                    "primary": {"usedPercent": 100},
                    "secondary": {"usedPercent": 50},
                }
            },
        ):
            self.assertTrue(quota_status.codex_account_at_limit())

    def test_not_at_limit_returns_false(self) -> None:
        with patch.object(
            quota_status,
            "_drive_codex",
            return_value={
                "rateLimits": {"rateLimitReachedType": None, "primary": {"usedPercent": 45}}
            },
        ):
            self.assertFalse(quota_status.codex_account_at_limit())

    def test_unknown_source_returns_none(self) -> None:
        with patch.object(quota_status, "_drive_codex", return_value=None):
            self.assertIsNone(quota_status.codex_account_at_limit())

    def test_drive_failure_returns_none(self) -> None:
        def fail(**k):
            raise quota_status.QuotaFormatError("drift")

        with patch.object(quota_status, "_drive_codex", side_effect=fail):
            self.assertIsNone(quota_status.codex_account_at_limit())

    def test_usable_credits_returns_false_despite_reached_type(self) -> None:
        # The observed real-account state: rateLimitReachedType set and primary
        # at 100%, but hasCredits true and spendControlReached false — the
        # account still works, so it is not at its limit.
        with patch.object(
            quota_status,
            "_drive_codex",
            return_value={
                "rateLimits": {
                    "rateLimitReachedType": "rate_limit_reached",
                    "primary": {"usedPercent": 100},
                    "credits": {"hasCredits": True, "unlimited": False, "balance": "2215.43"},
                    "spendControlReached": False,
                }
            },
        ):
            self.assertFalse(quota_status.codex_account_at_limit())

    def test_unlimited_credits_returns_false(self) -> None:
        with patch.object(
            quota_status,
            "_drive_codex",
            return_value={
                "rateLimits": {
                    "rateLimitReachedType": "rate_limit_reached",
                    "credits": {"hasCredits": False, "unlimited": True, "balance": None},
                    "spendControlReached": False,
                }
            },
        ):
            self.assertFalse(quota_status.codex_account_at_limit())

    def test_no_credits_with_reached_type_returns_true(self) -> None:
        with patch.object(
            quota_status,
            "_drive_codex",
            return_value={
                "rateLimits": {
                    "rateLimitReachedType": "rate_limit_reached",
                    "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
                    "spendControlReached": False,
                }
            },
        ):
            self.assertTrue(quota_status.codex_account_at_limit())

    def test_spend_control_reached_blocks_usable_credits(self) -> None:
        with patch.object(
            quota_status,
            "_drive_codex",
            return_value={
                "rateLimits": {
                    "rateLimitReachedType": "rate_limit_reached",
                    "credits": {"hasCredits": True, "unlimited": False, "balance": "1.0"},
                    "spendControlReached": True,
                }
            },
        ):
            self.assertTrue(quota_status.codex_account_at_limit())

    def test_unrecognised_credits_shape_returns_none(self) -> None:
        with patch.object(
            quota_status,
            "_drive_codex",
            return_value={"rateLimits": {"rateLimitReachedType": "rate_limit_reached", "credits": "not-an-object"}},
        ):
            self.assertIsNone(quota_status.codex_account_at_limit())


class ClaudeReadTests(unittest.TestCase):
    def _write(self, record: dict, td: str) -> Path:
        path = Path(td) / "sidecar.json"
        path.write_text(json.dumps(record), encoding="utf-8")
        return path

    def test_claude_reads_well_formed_sidecar(self) -> None:
        now = 1_000_000.0
        with tempfile.TemporaryDirectory() as td:
            path = self._write(
                {"used_percentage": 42.0, "resets_at": 1_010_000.0, "saved_at": 999_990.0}, td
            )
            buckets = quota_status._read_claude(now=now, path=path)
        self.assertEqual(len(buckets), 1)
        self.assertEqual(buckets[0]["pool"], "5h")
        self.assertEqual(buckets[0]["percent_used"], 42.0)

    def test_claude_absent_sidecar_is_unknown(self) -> None:
        self.assertIsNone(quota_status._read_claude(now=1_000_000.0, path=Path("/nonexistent")))

    def test_claude_past_resets_at_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = self._write(
                {"used_percentage": 42.0, "resets_at": 900_000.0, "saved_at": 950_000.0}, td
            )
            self.assertIsNone(quota_status._read_claude(now=1_000_000.0, path=path))

    def test_claude_stale_saved_at_is_unknown(self) -> None:
        # saved_at older than one five-hour window (5*3600s), future resets_at.
        now = 1_000_000.0
        with tempfile.TemporaryDirectory() as td:
            path = self._write(
                {"used_percentage": 42.0, "resets_at": 1_010_000.0, "saved_at": 900_000.0}, td
            )
            self.assertIsNone(quota_status._read_claude(now=now, path=path))

    def test_claude_malformed_json_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sidecar.json"
            path.write_text("{not json", encoding="utf-8")
            self.assertIsNone(quota_status._read_claude(now=1_000_000.0, path=path))


class CooldownConsultTests(unittest.TestCase):
    def test_non_codex_backend_returns_none(self) -> None:
        now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
        self.assertIsNone(quota_status.soonest_reset_remaining_seconds("agy", now))
        self.assertIsNone(quota_status.soonest_reset_remaining_seconds("pi", now))

    def test_codex_single_exhausted_window_returns_reset(self) -> None:
        now = datetime.fromtimestamp(1_000_000.0, tz=UTC)
        original = quota_status._read_codex
        quota_status._read_codex = lambda **k: [
            quota_status._bucket("codex", "primary", 100.0, 1_009_000.0, None),
            quota_status._bucket("codex", "secondary", 50.0, 1_010_000.0, None),
        ]
        try:
            self.assertEqual(
                quota_status.soonest_reset_remaining_seconds("codex", now), 9000
            )
        finally:
            quota_status._read_codex = original

    def test_codex_multiple_exhausted_windows_returns_none(self) -> None:
        now = datetime.fromtimestamp(1_000_000.0, tz=UTC)
        original = quota_status._read_codex
        quota_status._read_codex = lambda **k: [
            quota_status._bucket("codex", "primary", 100.0, 1_009_000.0, None),
            quota_status._bucket("codex", "secondary", 100.0, 1_010_000.0, None),
        ]
        try:
            self.assertIsNone(quota_status.soonest_reset_remaining_seconds("codex", now))
        finally:
            quota_status._read_codex = original

    def test_codex_consult_failure_returns_none(self) -> None:
        now = datetime.fromtimestamp(1_000_000.0, tz=UTC)
        original = quota_status._read_codex

        def fail(**k):
            raise quota_status.QuotaFormatError("drift")

        quota_status._read_codex = fail
        try:
            self.assertIsNone(quota_status.soonest_reset_remaining_seconds("codex", now))
        finally:
            quota_status._read_codex = original

    def test_two_exhausted_windows_one_missing_reset_returns_none(self) -> None:
        now = datetime.fromtimestamp(1_000_000.0, tz=UTC)
        original = quota_status._read_codex
        quota_status._read_codex = lambda **k: [
            quota_status._bucket("codex", "primary", 100.0, 1_009_000.0, None),
            quota_status._bucket("codex", "secondary", 100.0, None, None),
        ]
        try:
            self.assertIsNone(quota_status.soonest_reset_remaining_seconds("codex", now))
        finally:
            quota_status._read_codex = original


class SerializeTests(unittest.TestCase):
    def test_serialize_converts_epoch_to_iso(self) -> None:
        bucket = quota_status._bucket("codex", "primary", 45.0, 1797556435, "12.5")
        out = quota_status._serialize(bucket)
        self.assertEqual(out["resets_at"], "2026-12-18T01:13:55Z")

    def test_serialize_null_resets_stays_null(self) -> None:
        bucket = quota_status._bucket("5h", "5h", 42.0, None, None)
        self.assertIsNone(quota_status._serialize(bucket)["resets_at"])


class NextResponseTests(unittest.TestCase):
    """_next_response: the codex JSON-RPC frame classification boundary."""

    # A far-future monotonic deadline, so the queue is drained by the frames
    # the test pre-populates rather than by a real-clock wait.
    _FAR_DEADLINE = 10**15

    def test_matches_response_after_notifications(self) -> None:
        lines: queue.Queue[str | None] = queue.Queue()
        lines.put(json.dumps({"method": "notify"}))
        lines.put(json.dumps({"method": "another"}))
        lines.put(json.dumps({"id": 1, "result": {"x": 1}}))
        lines.put(None)
        resp = quota_status._next_response(lines, 1, self._FAR_DEADLINE)
        self.assertEqual(resp, {"id": 1, "result": {"x": 1}})

    def test_unexpected_response_id_is_format_changed(self) -> None:
        lines: queue.Queue[str | None] = queue.Queue()
        lines.put(json.dumps({"id": 99, "result": {}}))
        with self.assertRaises(quota_status.QuotaFormatError):
            quota_status._next_response(lines, 1, self._FAR_DEADLINE)

    def test_frame_with_neither_id_nor_method_is_format_changed(self) -> None:
        lines: queue.Queue[str | None] = queue.Queue()
        lines.put(json.dumps({"foo": 1}))
        with self.assertRaises(quota_status.QuotaFormatError):
            quota_status._next_response(lines, 1, self._FAR_DEADLINE)

    def test_non_json_line_is_format_changed(self) -> None:
        lines: queue.Queue[str | None] = queue.Queue()
        lines.put("not json")
        with self.assertRaises(quota_status.QuotaFormatError):
            quota_status._next_response(lines, 1, self._FAR_DEADLINE)

    def test_eof_before_response_is_unknown(self) -> None:
        lines: queue.Queue[str | None] = queue.Queue()
        lines.put(None)
        self.assertIsNone(quota_status._next_response(lines, 1, self._FAR_DEADLINE))


class RunMainTests(unittest.TestCase):
    """The CLI boundary: empty buckets render as "unknown", not an empty list."""

    def test_empty_buckets_render_as_unknown(self) -> None:
        buf = io.StringIO()
        with patch.object(sys, "argv", ["quota_status"]), patch.object(
            quota_status, "_read_harness", return_value=[]
        ), patch.object(sys, "stdout", buf):
            quota_status._run_main()
        report = json.loads(buf.getvalue())
        self.assertEqual(report["agy"], "unknown")
        self.assertEqual(report["codex"], "unknown")


class _FakeStdin:
    """Captures the JSON-RPC request lines written by ``_send``."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def write(self, text: str) -> int:
        self.lines.append(text)
        return len(text)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


class FakeCodexProc:
    """A scripted codex app-server: frames on stdout, writes captured to stdin."""

    def __init__(self, frames: list[str]) -> None:
        self.stdin = _FakeStdin()
        self.stdout = io.StringIO("\n".join(frames) + "\n")

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        pass


class CodexHandshakeTests(unittest.TestCase):
    """_drive_codex: the full initialize -> rateLimits/read protocol."""

    def test_full_handshake_drives_initialize_and_rate_limits(self) -> None:
        frames = [
            json.dumps({"jsonrpc": "2.0", "method": "remoteControl/status/changed"}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"codexHome": "/x", "platformFamily": "unix", "platformOs": "linux", "userAgent": "u"},
                }
            ),
            json.dumps({"jsonrpc": "2.0", "method": "notify"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": CODEX_RESULT}),
        ]
        proc = FakeCodexProc(frames)
        result = quota_status._drive_codex(spawn=lambda: proc, timeout=5.0)
        self.assertEqual(result, CODEX_RESULT)
        sent = [json.loads(m) for m in proc.stdin.lines]
        self.assertEqual([m["method"] for m in sent], [
            "initialize",
            "notifications/initialized",
            "account/rateLimits/read",
        ])

    def test_initialize_error_is_unknown(self) -> None:
        proc = FakeCodexProc(
            [json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32601}})]
        )
        self.assertIsNone(quota_status._drive_codex(spawn=lambda: proc, timeout=5.0))

    def test_missing_codex_cli_is_unknown(self) -> None:
        def spawn():
            raise OSError("no codex")

        self.assertIsNone(quota_status._drive_codex(spawn=spawn, timeout=5.0))


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
