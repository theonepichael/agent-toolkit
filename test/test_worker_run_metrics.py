#!/usr/bin/env python3
"""test_worker_run_metrics.py — unit tests for worker_run_metrics.py."""

from __future__ import annotations

import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402

import analyze_sessions  # noqa: E402
import herdr_queue_runner  # noqa: E402
import worker_run_metrics  # noqa: E402
from pytest_shim import pytest  # noqa: E402


def _pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_len(field: int, payload: bytes) -> bytes:
    return _pb_varint((field << 3) | 2) + _pb_varint(len(payload)) + payload


def _request_id_blob(req_id: str) -> bytes:
    return _pb_len(1, _pb_len(4, _pb_len(11, req_id.encode("utf-8"))))


def _agy_db(db_path: Path, request_ids: list[str]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
        for idx, req_id in enumerate(request_ids):
            conn.execute(
                "INSERT INTO gen_metadata (idx, data) VALUES (?, ?)",
                (idx, _request_id_blob(req_id)),
            )
        conn.commit()
    finally:
        conn.close()


def _pi_session_lines(
    session_id: str,
    cwd: str,
    model: str,
    *,
    write_path: str | None = None,
    costs: list[float],
) -> list[dict[str, object]]:
    lines: list[dict[str, object]] = [
        {
            "type": "session",
            "id": session_id,
            "cwd": cwd,
            "timestamp": "2026-01-01T00:00:00Z",
        },
        {"type": "model_change", "modelId": model},
        {
            "type": "message",
            "timestamp": "2026-01-01T00:00:01Z",
            "message": {"role": "user", "content": [{"type": "text", "text": "go"}]},
        },
    ]
    for i, cost in enumerate(costs):
        content: list[dict[str, object]] = [
            {"type": "text", "text": f"step {i}"}
        ]
        if write_path and i == 0:
            content.append(
                {
                    "type": "toolCall",
                    "name": "write",
                    "arguments": {"path": write_path},
                }
            )
        lines.append(
            {
                "type": "message",
                "timestamp": f"2026-01-01T00:0{i + 2}:00Z",
                "message": {
                    "role": "assistant",
                    "content": content,
                    "usage": {"input": 100, "output": 50, "cost": {"total": cost}},
                },
            }
        )
    return lines


class TestWorkerRunMetrics(unittest.TestCase):
    def setUp(self) -> None:
        self.sandbox = test_bootstrap.install_sandbox_home()

    def _launch(
        self,
        slug: str,
        *,
        ts: str,
        model: str | None = None,
        worker_session: str | None = None,
        worker_harness: str | None = None,
        kind: str = "worker",
    ) -> dict[str, object]:
        rec: dict[str, object] = {"kind": kind, "slug": slug, "ts": ts}
        if model is not None:
            rec["model"] = model
        if worker_session is not None:
            rec["worker_session"] = worker_session
        if worker_harness is not None:
            rec["worker_harness"] = worker_harness
        return rec

    def _run(self, argv: list[str]) -> str:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = worker_run_metrics.main(argv)
        self.assertEqual(rc, 0)
        return buf.getvalue()

    # ── pure aggregation tests ────────────────────────────────────────────

    def test_read_backlog_includes_archived_items_live_overriding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "items.json").write_text(
                json.dumps({"schema_version": 2, "items": [{"id": "a", "status": "open"}]})
            )
            (work / "items-archive.json").write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "items": [
                            {"id": "a", "status": "done"},
                            {"id": "b", "status": "done"},
                        ],
                    }
                )
            )
            items = worker_run_metrics._read_backlog(work)
        self.assertEqual({k: v["status"] for k, v in items.items()}, {"a": "open", "b": "done"})

    def test_landed_pi_item(self) -> None:
        session = "/sandbox/.pi/agent/sessions/x/abc.jsonl"
        items = {
            "slug-a": {
                "id": "slug-a",
                "status": "done",
                "completed_at": "2026-01-01T00:10:00Z",
            }
        }
        launches = [
            self._launch(
                "slug-a",
                ts="2026-01-01T00:00:00Z",
                worker_session=session,
                worker_harness="pi",
            )
        ]
        # patch the session reader to a fake, read-only-free measurement
        original = worker_run_metrics._pi_session_info
        worker_run_metrics._pi_session_info = lambda p: worker_run_metrics.SessionInfo(
            harness="pi",
            session_model="deepseek-v4-pro",
            minutes_to_first_write=5.0,
            spend_to_first_write=0.05,
            first_write_complete=True,
            total_spend=0.20,
            total_spend_complete=True,
            readable=True,
        )
        try:
            rows = worker_run_metrics.compute_report(launches, items, {}, [])
        finally:
            worker_run_metrics._pi_session_info = original

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["harness"], "pi")
        self.assertEqual(row["model"], "deepseek-v4-pro")
        self.assertEqual(row["launched"], 1)
        self.assertEqual(row["landed"], 1)
        self.assertEqual(row["sent_back"], 0)
        self.assertEqual(row["unjoined"], 0)
        self.assertEqual(row["first_write"]["median_minutes"], 5.0)
        self.assertEqual(row["first_write"]["median_spend"], 0.05)
        self.assertEqual(row["first_write"]["spend_unit"], "USD")
        self.assertAlmostEqual(row["spend_per_landed"]["value"], 0.20)
        self.assertEqual(row["spend_per_landed"]["unit"], "USD")
        self.assertTrue(row["spend_per_landed"]["complete"])
        self.assertEqual(row["spend_per_landed"]["covered"], 1)
        self.assertEqual(row["spend_per_landed"]["of"], 1)

    def test_unreadable_journal_renders_unmeasured(self) -> None:
        session = "/sandbox/.pi/agent/sessions/x/abc.jsonl"
        items = {"slug-b": {"id": "slug-b", "status": "done"}}
        done_ts = {"slug-b": "2026-01-01T00:10:00Z"}
        launches = [
            self._launch("slug-b", ts="2026-01-01T00:00:00Z", worker_session=session)
        ]
        original = worker_run_metrics._pi_session_info
        worker_run_metrics._pi_session_info = lambda p: worker_run_metrics.SessionInfo(
            harness="pi",
            session_model="m",
            minutes_to_first_write=None,
            spend_to_first_write=None,
            first_write_complete=True,
            total_spend=None,
            total_spend_complete=True,
            readable=True,
        )
        try:
            rows = worker_run_metrics.compute_report(launches, items, done_ts, None)
        finally:
            worker_run_metrics._pi_session_info = original
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["sent_back"])  # unreadable journal -> unmeasured

    def test_copilot_session_reports_native_aic_spend_from_fixture_events(self) -> None:
        session_id = "123e4567-e89b-12d3-a456-426614174001"
        events = (
            Path.home() / ".copilot" / "session-state" / session_id / "events.jsonl"
        )
        events.parent.mkdir(parents=True)
        events.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session.usage_record",
                            "data": {
                                "usage": {
                                    "aiCreditsStatus": "complete",
                                    "copilotUsage": {"totalNanoAiu": 488305000},
                                }
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "session.usage_record",
                            "data": {
                                "usage": {
                                    "aiCreditsStatus": "complete",
                                    "copilotUsage": {"totalNanoAiu": 78140000},
                                }
                            },
                        }
                    ),
                ]
            )
            + "\n"
        )
        launches = [
            {
                "kind": "worker",
                "slug": "copilot-measured",
                "ts": "2026-01-01T00:00:00Z",
                "worker_session": session_id,
                "worker_harness": "copilot",
            }
        ]
        items = {
            "copilot-measured": {
                "id": "copilot-measured",
                "status": "done",
                "completed_at": "2026-01-01T00:10:00Z",
            }
        }

        rows = worker_run_metrics.compute_report(launches, items, {})

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["harness"], "copilot")
        self.assertEqual(row["spend_per_landed"]["unit"], "AIC")
        self.assertAlmostEqual(row["spend_per_landed"]["value"], 0.566445)
        self.assertTrue(row["spend_per_landed"]["complete"])

    def test_copilot_incomplete_session_keeps_its_known_aic_floor(self) -> None:
        session_id = "123e4567-e89b-12d3-a456-426614174018"
        events = (
            Path.home() / ".copilot" / "session-state" / session_id / "events.jsonl"
        )
        events.parent.mkdir(parents=True, exist_ok=True)
        events.write_text(
            "\n".join(
                json.dumps(
                    {
                        "type": "session.usage_record",
                        "data": {
                            "usage": {
                                "aiCreditsStatus": status,
                                "copilotUsage": {"totalNanoAiu": nano},
                            }
                        },
                    }
                )
                for status, nano in (("complete", 500000000), ("incomplete", 250000000))
            )
            + "\n"
        )
        launches = [
            {
                "kind": "worker",
                "slug": "copilot-incomplete",
                "ts": "2026-01-01T00:00:00Z",
                "worker_session": session_id,
                "worker_harness": "copilot",
            }
        ]
        items = {
            "copilot-incomplete": {
                "id": "copilot-incomplete",
                "status": "done",
                "completed_at": "2026-01-01T00:10:00Z",
            }
        }

        rows = worker_run_metrics.compute_report(launches, items, {})

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["spend_per_landed"]["unit"], "AIC")
        # The readable floor is reported, flagged incomplete rather than zero.
        self.assertAlmostEqual(row["spend_per_landed"]["value"], 0.75)
        self.assertFalse(row["spend_per_landed"]["complete"])
        # Copilot has no shared first-write milestone, so TTFW spend stays None
        # with a readable session -- not an incomplete reading.
        self.assertIsNone(row["first_write"]["median_spend"])
        self.assertEqual(row["first_write"]["spend_unit"], "AIC")
        self.assertTrue(row["first_write"]["spend_complete"])

    @pytest.mark.regression(
        "sendback-counted-per-receiving-model",
        "compute_report() takes 3 positional arguments but 4 were given",
    )
    def test_sendback_counted_per_receiving_model(self) -> None:
        session_a = "/sandbox/.pi/agent/sessions/x/a.jsonl"
        session_b = "/sandbox/.pi/agent/sessions/x/b.jsonl"
        items = {"slug-sb": {"id": "slug-sb", "status": "done"}}
        done_ts = {"slug-sb": "2026-01-01T00:10:00Z"}
        launches = [
            self._launch("slug-sb", ts="2026-01-01T00:00:00Z", worker_session=session_a),
            self._launch("slug-sb", ts="2026-01-01T00:08:00Z", worker_session=session_b),
        ]
        # model A receives the send-back at 00:05, before B's launch at 00:08.
        sendbacks = [("slug-sb", "2026-01-01T00:05:00Z")]
        info = {
            session_a: worker_run_metrics.SessionInfo(
                harness="pi", session_model="model-a", minutes_to_first_write=None,
                spend_to_first_write=None, first_write_complete=True,
                total_spend=None, total_spend_complete=True, readable=True,
            ),
            session_b: worker_run_metrics.SessionInfo(
                harness="pi", session_model="model-b", minutes_to_first_write=None,
                spend_to_first_write=None, first_write_complete=True,
                total_spend=None, total_spend_complete=True, readable=True,
            ),
        }
        original = worker_run_metrics._pi_session_info
        worker_run_metrics._pi_session_info = lambda p: info[str(p)]
        try:
            rows = worker_run_metrics.compute_report(launches, items, done_ts, sendbacks)
        finally:
            worker_run_metrics._pi_session_info = original
        by_model = {r["model"]: r for r in rows}
        self.assertEqual(by_model["model-a"]["sent_back"], 1)
        self.assertEqual(by_model["model-b"]["sent_back"], 0)

    def test_sendback_unattributed_when_no_launch_at_or_before(self) -> None:
        session = "/sandbox/.pi/agent/sessions/x/a.jsonl"
        items = {"slug-u": {"id": "slug-u", "status": "done"}}
        done_ts = {"slug-u": "2026-01-01T00:10:00Z"}
        launches = [
            self._launch("slug-u", ts="2026-01-01T00:05:00Z", worker_session=session)
        ]
        sendbacks = [("slug-u", "2026-01-01T00:00:00Z")]  # before every launch
        original = worker_run_metrics._pi_session_info
        worker_run_metrics._pi_session_info = lambda p: worker_run_metrics.SessionInfo(
            harness="pi", session_model="m", minutes_to_first_write=None,
            spend_to_first_write=None, first_write_complete=True,
            total_spend=None, total_spend_complete=True, readable=True,
        )
        try:
            rows = worker_run_metrics.compute_report(launches, items, done_ts, sendbacks)
        finally:
            worker_run_metrics._pi_session_info = original
        self.assertEqual(rows[0]["sent_back"], 0)

    def test_sendback_invalid_timestamp_unattributed(self) -> None:
        session = "/sandbox/.pi/agent/sessions/x/a.jsonl"
        items = {"slug-v": {"id": "slug-v", "status": "done"}}
        done_ts = {"slug-v": "2026-01-01T00:10:00Z"}
        launches = [
            self._launch("slug-v", ts="2026-01-01T00:05:00Z", worker_session=session)
        ]
        sendbacks = [("slug-v", "bad timestamp")]
        original = worker_run_metrics._pi_session_info
        worker_run_metrics._pi_session_info = lambda p: worker_run_metrics.SessionInfo(
            harness="pi", session_model="m", minutes_to_first_write=None,
            spend_to_first_write=None, first_write_complete=True,
            total_spend=None, total_spend_complete=True, readable=True,
        )
        try:
            rows = worker_run_metrics.compute_report(launches, items, done_ts, sendbacks)
        finally:
            worker_run_metrics._pi_session_info = original
        self.assertEqual(rows[0]["sent_back"], 0)

    def test_sendback_events_only_counts_sendback_cmd(self) -> None:
        journal = self.sandbox / ".agent-toolkit" / "data" / "backlog" / "journal.jsonl"
        journal.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            {"cmd": "reject", "kind": "backlog", "slug": "r", "ts": "2026-01-01T00:01:00Z"},
            {"cmd": "sendback", "kind": "backlog", "slug": "s", "ts": "2026-01-01T00:02:00Z"},
            {"cmd": "approve", "kind": "backlog", "slug": "s", "ts": "2026-01-01T00:03:00Z"},
        ]
        journal.write_text(
            "\n".join(json.dumps(x) for x in lines) + "\nnot json\n"
        )
        events = worker_run_metrics._sendback_events(journal)
        self.assertEqual(events, [("s", "2026-01-01T00:02:00Z")])

    def test_sendback_events_unreadable_returns_none(self) -> None:
        journal = self.sandbox / ".agent-toolkit" / "data" / "backlog" / "missing.jsonl"
        self.assertIsNone(worker_run_metrics._sendback_events(journal))

    def test_unjoinable_launch_record(self) -> None:
        items = {"slug-c": {"id": "slug-c", "status": "open"}}
        launches = [
            self._launch("slug-c", ts="2026-01-01T00:00:00Z", worker_session=None)
        ]
        rows = worker_run_metrics.compute_report(launches, items, {})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["harness"], "unknown")
        self.assertEqual(rows[0]["launched"], 1)
        self.assertEqual(rows[0]["landed"], 0)
        self.assertEqual(rows[0]["unjoined"], 1)
        self.assertEqual(rows[0]["spend_per_landed"]["unit"], "unmeasured")

    @pytest.mark.regression(
        "copilot-worker-harness-ledger-priority",
        "AssertionError: 'agy' != 'copilot'",
    )
    def test_copilot_uuid_uses_ledger_harness_and_native_unmeasured_unit(self) -> None:
        session_id = "123e4567-e89b-12d3-a456-426614174000"
        launches = [
            {
                "kind": "worker",
                "slug": "copilot-run",
                "ts": "2026-01-01T00:00:00Z",
                "worker_session": session_id,
                "worker_harness": "copilot",
            }
        ]
        items = {
            "copilot-run": {
                "id": "copilot-run",
                "status": "done",
                "completed_at": "2026-01-01T00:10:00Z",
            }
        }

        rows = worker_run_metrics.compute_report(launches, items, {})

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["harness"], "copilot")
        self.assertEqual(row["first_write"]["spend_unit"], "AIC")
        self.assertFalse(row["first_write"]["spend_complete"])
        self.assertEqual(row["spend_per_landed"]["unit"], "AIC")
        self.assertIsNone(row["spend_per_landed"]["value"])

    @pytest.mark.regression(
        "unjoined-declared-launch-spend-incomplete",
        "AssertionError: True is not false",
    )
    def test_missing_session_id_marks_declared_harness_spend_incomplete(self) -> None:
        session = "/sandbox/.pi/agent/sessions/recorded.jsonl"
        items = {
            "slug-unjoined": {
                "id": "slug-unjoined",
                "status": "done",
                "completed_at": "2026-01-01T00:20:00Z",
            }
        }
        launches = [
            self._launch(
                "slug-unjoined",
                ts="2026-01-01T00:00:00Z",
                model="m",
                worker_session=session,
                worker_harness="pi",
            ),
            self._launch(
                "slug-unjoined",
                ts="2026-01-01T00:10:00Z",
                model="m",
                worker_harness="pi",
            ),
        ]
        original = worker_run_metrics._pi_session_info
        worker_run_metrics._pi_session_info = lambda p: worker_run_metrics.SessionInfo(
            "pi", "m", None, 0.1, True, 1.0, True, True
        )
        try:
            rows = worker_run_metrics.compute_report(launches, items, {})
        finally:
            worker_run_metrics._pi_session_info = original

        row = next(r for r in rows if r["harness"] == "pi")
        self.assertFalse(row["spend_per_landed"]["complete"])
        self.assertFalse(row["first_write"]["spend_complete"])

    def test_slug_absent_from_items_is_unjoined(self) -> None:
        session = "/sandbox/.pi/agent/sessions/x/abc.jsonl"
        original = worker_run_metrics._pi_session_info
        worker_run_metrics._pi_session_info = lambda p: worker_run_metrics.SessionInfo(
            harness="pi",
            session_model="m",
            minutes_to_first_write=None,
            spend_to_first_write=None,
            first_write_complete=True,
            total_spend=None,
            total_spend_complete=True,
            readable=True,
        )
        try:
            rows = worker_run_metrics.compute_report(
                [self._launch("gone", ts="2026-01-01T00:00:00Z", worker_session=session)],
                {},
                {},
            )
        finally:
            worker_run_metrics._pi_session_info = original
        self.assertEqual(rows[0]["unjoined"], 1)
        self.assertEqual(rows[0]["landed"], 0)

    def test_relaunch_two_models_lands_in_final_group(self) -> None:
        s_a = "/sandbox/.pi/agent/sessions/a.jsonl"
        s_b = "/sandbox/.pi/agent/sessions/b.jsonl"
        items = {
            "slug-e": {"id": "slug-e", "status": "done", "completed_at": "2026-01-01T00:20:00Z"}
        }
        launches = [
            self._launch("slug-e", ts="2026-01-01T00:00:00Z", model="model-A", worker_session=s_a),
            self._launch("slug-e", ts="2026-01-01T00:10:00Z", model="model-B", worker_session=s_b),
        ]
        def fake(path: Path) -> worker_run_metrics.SessionInfo:
            spend = 0.10 if str(path).endswith("a.jsonl") else 0.30
            return worker_run_metrics.SessionInfo(
                harness="pi",
                session_model=None,
                minutes_to_first_write=None,
                spend_to_first_write=None,
                first_write_complete=True,
                total_spend=spend,
                total_spend_complete=True,
                readable=True,
            )
        original = worker_run_metrics._pi_session_info
        worker_run_metrics._pi_session_info = fake
        try:
            rows = worker_run_metrics.compute_report(launches, items, {})
        finally:
            worker_run_metrics._pi_session_info = original
        by_model = {r["model"]: r for r in rows}
        self.assertEqual(by_model["model-A"]["launched"], 1)
        self.assertEqual(by_model["model-A"]["landed"], 0)
        self.assertIsNone(by_model["model-A"]["spend_per_landed"]["value"])
        self.assertEqual(by_model["model-B"]["launched"], 1)
        self.assertEqual(by_model["model-B"]["landed"], 1)
        self.assertAlmostEqual(by_model["model-B"]["spend_per_landed"]["value"], 0.30)

    # ── end-to-end sandbox tests ──────────────────────────────────────────

    def _write_file(self, rel: str, text: str) -> None:
        path = self.sandbox / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_end_to_end_sandbox_resolution(self) -> None:
        session_dir = self.sandbox / ".pi" / "agent" / "sessions" / "x"
        session_dir.mkdir(parents=True, exist_ok=True)
        session_path = session_dir / "abc.jsonl"
        session_path.write_text(
            "\n".join(
                json.dumps(line)
                for line in _pi_session_lines(
                    "abc",
                    str(self.sandbox / "repo"),
                    "deepseek-v4-pro",
                    write_path=str(self.sandbox / "repo" / "f.py"),
                    costs=[0.05, 0.05],
                )
            )
            + "\n"
        )
        self._write_file(
            ".agent-toolkit/data/launch_log.jsonl",
            json.dumps(
                {
                    "kind": "worker",
                    "slug": "slug-f",
                    "ts": "2026-01-01T00:00:00Z",
                    "model": None,
                    "worker_session": str(session_path),
                }
            )
            + "\n",
        )
        self._write_file(
            ".agent-toolkit/data/backlog/items.json",
            json.dumps(
                {
                    "schema_version": 2,
                    "items": [
                        {
                            "id": "slug-f",
                            "status": "done",
                            "completed_at": "2026-01-01T00:10:00Z",
                        }
                    ],
                }
            ),
        )
        out = json.loads(self._run(["--json"]))
        self.assertEqual(len(out), 1)
        row = out[0]
        self.assertEqual(row["harness"], "pi")
        self.assertEqual(row["model"], "deepseek-v4-pro")
        self.assertEqual(row["launched"], 1)
        self.assertEqual(row["landed"], 1)
        self.assertIsNotNone(row["first_write"]["median_minutes"])
        self.assertEqual(row["spend_per_landed"]["unit"], "USD")
        self.assertAlmostEqual(row["spend_per_landed"]["value"], 0.10)

    # ── analyze_sessions supporting change ────────────────────────────────

    def test_strict_read_only_never_creates_db(self) -> None:
        db = self.sandbox / ".gemini" / "antigravity-cli" / "conversations" / "nope.db"
        self.assertFalse(db.exists())
        result = analyze_sessions.read_agy_session_calls(db, strict_read_only=True)
        self.assertTrue(result.unreadable)
        self.assertIsNone(result.calls)
        self.assertFalse(db.exists())  # never created

    def test_strict_read_only_no_write_on_corrupt_db(self) -> None:
        db = self.sandbox / ".gemini" / "antigravity-cli" / "conversations" / "corrupt.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        db.write_bytes(b"not a sqlite database")
        before = db.read_bytes()
        result = analyze_sessions.read_agy_session_calls(db, strict_read_only=True)
        self.assertTrue(result.unreadable)
        self.assertEqual(db.read_bytes(), before)  # unchanged, no fallback write

    def test_agy_measured_calls_end_to_end(self) -> None:
        conv = "11111111-2222-3333-4444-555555555555"
        _agy_db(
            self.sandbox / ".gemini" / "antigravity-cli" / "conversations" / f"{conv}.db",
            ["req-1", "req-2"],
        )
        self._write_file(
            ".agent-toolkit/data/launch_log.jsonl",
            json.dumps(
                {
                    "kind": "worker",
                    "slug": "slug-agy",
                    "ts": "2026-01-01T00:00:00Z",
                    "worker_session": conv,
                    "worker_harness": "agy",
                }
            )
            + "\n",
        )
        self._write_file(
            ".agent-toolkit/data/backlog/items.json",
            json.dumps(
                {
                    "schema_version": 2,
                    "items": [
                        {"id": "slug-agy", "status": "done", "completed_at": "2026-01-01T00:10:00Z"}
                    ],
                }
            ),
        )
        rows = json.loads(self._run(["--json"]))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["harness"], "agy")
        self.assertEqual(rows[0]["model"], "unknown")
        self.assertEqual(rows[0]["spend_per_landed"]["unit"], "calls")
        self.assertAlmostEqual(rows[0]["spend_per_landed"]["value"], 2.0)
        self.assertTrue(rows[0]["spend_per_landed"]["complete"])

    def test_agy_uuid_and_db_path_alias_to_one_session(self) -> None:
        conv = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        db_path = self.sandbox / ".gemini" / "antigravity-cli" / "conversations" / f"{conv}.db"
        _agy_db(db_path, ["req-1"])
        items = {"slug-alias": {"id": "slug-alias", "status": "done", "completed_at": "2026-01-01T00:10:00Z"}}
        launches = [
            self._launch("slug-alias", ts="2026-01-01T00:00:00Z", worker_session=conv),
            self._launch(
                "slug-alias",
                ts="2026-01-01T00:01:00Z",
                worker_session=str(db_path),
                worker_harness="agy",
            ),
        ]
        rows = worker_run_metrics.compute_report(launches, items, {})
        self.assertEqual(len(rows), 1)
        # one session, counted once -> spend_per_landed is 1 call, not 2
        self.assertAlmostEqual(rows[0]["spend_per_landed"]["value"], 1.0)

    # ── review-finding regressions ───────────────────────────────────────

    def test_missing_session_marks_spend_incomplete(self) -> None:
        s_ok = "/sandbox/.pi/agent/sessions/ok.jsonl"
        s_missing = "/sandbox/.pi/agent/sessions/missing.jsonl"
        items = {
            "slug-m": {"id": "slug-m", "status": "done", "completed_at": "2026-01-01T00:20:00Z"}
        }
        launches = [
            self._launch("slug-m", ts="2026-01-01T00:00:00Z", model="m", worker_session=s_ok),
            self._launch("slug-m", ts="2026-01-01T00:10:00Z", model="m", worker_session=s_missing),
        ]

        def fake(path: Path) -> worker_run_metrics.SessionInfo:
            if str(path).endswith("ok.jsonl"):
                return worker_run_metrics.SessionInfo(
                    "pi", "m", None, None, True, 1.0, True, True
                )
            return worker_run_metrics.SessionInfo(
                "pi", "m", None, None, True, None, True, False
            )

        original = worker_run_metrics._pi_session_info
        worker_run_metrics._pi_session_info = fake
        try:
            rows = worker_run_metrics.compute_report(launches, items, {})
        finally:
            worker_run_metrics._pi_session_info = original
        row = rows[0]
        self.assertEqual(row["unjoined"], 1)
        self.assertAlmostEqual(row["spend_per_landed"]["value"], 1.0)
        self.assertEqual(row["spend_per_landed"]["covered"], 1)
        self.assertEqual(row["spend_per_landed"]["of"], 1)
        self.assertFalse(row["spend_per_landed"]["complete"])

    def test_external_db_path_measured(self) -> None:
        db = self.sandbox / "external" / "conversation.db"
        _agy_db(db, ["req-1", "req-2"])
        items = {
            "slug-x": {"id": "slug-x", "status": "done", "completed_at": "2026-01-01T00:10:00Z"}
        }
        launches = [
            self._launch("slug-x", ts="2026-01-01T00:00:00Z", worker_session=str(db))
        ]
        rows = worker_run_metrics.compute_report(launches, items, {})
        self.assertEqual(rows[0]["harness"], "agy")
        self.assertEqual(rows[0]["spend_per_landed"]["unit"], "calls")
        self.assertAlmostEqual(rows[0]["spend_per_landed"]["value"], 2.0)

    def test_zero_spend_is_measured_not_unmeasured(self) -> None:
        session = "/sandbox/.pi/agent/sessions/zero.jsonl"
        items = {
            "slug-z": {"id": "slug-z", "status": "done", "completed_at": "2026-01-01T00:10:00Z"}
        }
        launches = [
            self._launch("slug-z", ts="2026-01-01T00:00:00Z", worker_session=session)
        ]
        original = worker_run_metrics._pi_session_info
        worker_run_metrics._pi_session_info = lambda p: worker_run_metrics.SessionInfo(
            "pi", "m", None, None, True, 0.0, True, True
        )
        try:
            rows = worker_run_metrics.compute_report(launches, items, {})
        finally:
            worker_run_metrics._pi_session_info = original
        self.assertEqual(rows[0]["spend_per_landed"]["value"], 0.0)
        self.assertTrue(rows[0]["spend_per_landed"]["complete"])

    def test_partial_session_cost_keeps_known_floor(self) -> None:
        session = "/sandbox/.pi/agent/sessions/partial.jsonl"
        items = {
            "slug-p": {"id": "slug-p", "status": "done", "completed_at": "2026-01-01T00:10:00Z"}
        }
        launches = [
            self._launch("slug-p", ts="2026-01-01T00:00:00Z", worker_session=session)
        ]
        original = worker_run_metrics._pi_session_info
        worker_run_metrics._pi_session_info = lambda p: worker_run_metrics.SessionInfo(
            "pi", "m", None, None, True, 0.50, False, True
        )
        try:
            rows = worker_run_metrics.compute_report(launches, items, {})
        finally:
            worker_run_metrics._pi_session_info = original
        row = rows[0]
        # known partial spend is summed (a floor), but flagged incomplete
        self.assertAlmostEqual(row["spend_per_landed"]["value"], 0.50)
        self.assertFalse(row["spend_per_landed"]["complete"])

    def test_post_completion_launch_excluded_from_spend(self) -> None:
        s1 = "/sandbox/.pi/agent/sessions/s1.jsonl"
        s2 = "/sandbox/.pi/agent/sessions/s2.jsonl"
        items = {
            "slug-l": {"id": "slug-l", "status": "done", "completed_at": "2026-01-01T00:10:00Z"}
        }
        launches = [
            self._launch("slug-l", ts="2026-01-01T00:00:00Z", model="m", worker_session=s1),
            self._launch("slug-l", ts="2026-01-01T00:20:00Z", model="m", worker_session=s2),
        ]

        def fake(path: Path) -> worker_run_metrics.SessionInfo:
            spend = 1.0 if str(path).endswith("s1.jsonl") else 9.0
            return worker_run_metrics.SessionInfo(
                "pi", "m", None, None, True, spend, True, True
            )

        original = worker_run_metrics._pi_session_info
        worker_run_metrics._pi_session_info = fake
        try:
            rows = worker_run_metrics.compute_report(launches, items, {})
        finally:
            worker_run_metrics._pi_session_info = original
        row = rows[0]
        self.assertEqual(row["landed"], 1)
        # only the pre-completion session's spend counts
        self.assertAlmostEqual(row["spend_per_landed"]["value"], 1.0)

    def test_write_without_cost_marks_first_write_incomplete(self) -> None:
        session_dir = self.sandbox / ".pi" / "agent" / "sessions" / "y"
        session_dir.mkdir(parents=True, exist_ok=True)
        session_path = session_dir / "nocost.jsonl"
        cwd = str(self.sandbox / "repo")
        lines = [
            {"type": "session", "id": "nocost", "cwd": cwd, "timestamp": "2026-01-01T00:00:00Z"},
            {"type": "model_change", "modelId": "m"},
            {
                "type": "message",
                "timestamp": "2026-01-01T00:00:01Z",
                "message": {"role": "user", "content": [{"type": "text", "text": "go"}]},
            },
            {
                "type": "message",
                "timestamp": "2026-01-01T00:00:02Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "toolCall",
                            "name": "write",
                            "arguments": {"path": f"{cwd}/f.py"},
                        }
                    ],
                    "usage": {"input": 100, "output": 50},
                },
            },
        ]
        session_path.write_text(
            "\n".join(json.dumps(line) for line in lines) + "\n"
        )
        info = worker_run_metrics._pi_session_info(session_path)
        self.assertTrue(info.readable)
        self.assertIsNotNone(info.minutes_to_first_write)
        self.assertIsNone(info.spend_to_first_write)
        self.assertFalse(info.first_write_complete)

    def test_first_write_outside_cwd_is_counted(self) -> None:
        # A worker writes to a sibling path / the grill dir, not under its
        # launch cwd. The first write must still be the earliest write
        # anywhere (matching `milestones --repo /`), not the first under cwd.
        session_dir = self.sandbox / ".pi" / "agent" / "sessions" / "w"
        session_dir.mkdir(parents=True, exist_ok=True)
        session_path = session_dir / "outside.jsonl"
        cwd = str(self.sandbox / "repo" / "worktree")
        outside = str(self.sandbox / "elsewhere" / "f.py")
        lines = [
            {"type": "session", "id": "outside", "cwd": cwd, "timestamp": "2026-01-01T00:00:00Z"},
            {"type": "model_change", "modelId": "m"},
            {
                "type": "message",
                "timestamp": "2026-01-01T00:00:01Z",
                "message": {"role": "user", "content": [{"type": "text", "text": "go"}]},
            },
            {
                "type": "message",
                "timestamp": "2026-01-01T00:00:02Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "toolCall", "name": "write", "arguments": {"path": outside}}
                    ],
                    "usage": {"input": 100, "output": 50, "cost": {"total": 0.05}},
                },
            },
            {
                "type": "message",
                "timestamp": "2026-01-01T00:00:10Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "toolCall",
                            "name": "write",
                            "arguments": {"path": f"{cwd}/g.py"},
                        }
                    ],
                    "usage": {"input": 100, "output": 50, "cost": {"total": 0.05}},
                },
            },
        ]
        session_path.write_text(
            "\n".join(json.dumps(line) for line in lines) + "\n"
        )
        info = worker_run_metrics._pi_session_info(session_path)
        self.assertTrue(info.readable)
        # first write at 2s (the outside write), not the 10s in-cwd write
        self.assertAlmostEqual(info.minutes_to_first_write, 2 / 60, places=4)

    def test_pi_model_label_provider_and_level(self) -> None:
        session_dir = self.sandbox / ".pi" / "agent" / "sessions" / "m"
        session_dir.mkdir(parents=True, exist_ok=True)
        session_path = session_dir / "m.jsonl"
        session_path.write_text(
            "\n".join(
                json.dumps(line)
                for line in [
                    {"type": "model_change", "provider": "opencode-go", "modelId": "mimo-v2.6-pro"},
                    {"type": "thinking_level_change", "thinkingLevel": "high"},
                ]
            )
            + "\n"
        )
        self.assertEqual(
            worker_run_metrics._pi_model_label(session_path),
            "opencode-go/mimo-v2.6-pro:high",
        )


    @pytest.mark.regression(
        "copilot-aic-drift-drops-valid-first-write",
        "AssertionError: True is not false",
    )
    def test_copilot_drift_keeps_first_write_readability(self) -> None:
        session_id = "123e4567-e89b-12d3-a456-426614174019"
        events = (
            Path.home() / ".copilot" / "session-state" / session_id / "events.jsonl"
        )
        events.parent.mkdir(parents=True)
        events.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session.start",
                            "data": {"startTime": "2026-01-01T00:00:00Z"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "tool.execution_start",
                            "timestamp": "2026-01-01T00:05:00Z",
                            "data": {
                                "toolName": "edit",
                                "arguments": {"path": "/tmp/file"},
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant.message",
                            "data": {"content": "working"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "session.usage_record_v2",
                            "data": {
                                "usage": {
                                    "aiCreditsStatus": "complete",
                                    "copilotUsage": {"totalNanoAiu": 500000000},
                                }
                            },
                        }
                    ),
                ]
            )
            + "\n"
        )

        info = worker_run_metrics._copilot_session_info(session_id)

        self.assertTrue(info.readable)
        self.assertTrue(info.first_write_complete)
        self.assertIsNone(info.total_spend)
        self.assertFalse(info.total_spend_complete)
        self.assertAlmostEqual(info.minutes_to_first_write, 5.0)

        # Control: a recognised usage record in the same shape stays complete.
        control_id = "123e4567-e89b-12d3-a456-426614174020"
        control_events = (
            Path.home() / ".copilot" / "session-state" / control_id / "events.jsonl"
        )
        control_events.parent.mkdir(parents=True)
        control_events.write_text(
            json.dumps(
                {
                    "type": "session.usage_record",
                    "data": {
                        "usage": {
                            "aiCreditsStatus": "complete",
                            "copilotUsage": {"totalNanoAiu": 500000000},
                        }
                    },
                }
            )
            + "\n"
        )
        control = worker_run_metrics._copilot_session_info(control_id)
        self.assertTrue(control.total_spend_complete)


class TestCopilotFirstWrite(unittest.TestCase):
    """Copilot workers' time to first write, read from events.jsonl."""

    def setUp(self) -> None:
        self.sandbox = test_bootstrap.install_sandbox_home()

    def _events(
        self, session_id: str, records: list[dict[str, object]], *, newline: bool = True
    ) -> Path:
        events = (
            Path.home() / ".copilot" / "session-state" / session_id / "events.jsonl"
        )
        events.parent.mkdir(parents=True, exist_ok=True)
        text = "\n".join(json.dumps(record) for record in records)
        events.write_text(text + "\n" if newline else text)
        return events

    @staticmethod
    def _start(session_id: str, *, start_time: object = "default") -> dict[str, object]:
        data: dict[str, object] = {"sessionId": session_id}
        if start_time is not None:
            data["startTime"] = (
                "2026-01-01T00:00:00Z" if start_time == "default" else start_time
            )
        return {"type": "session.start", "timestamp": "2026-01-01T00:00:00Z", "data": data}

    @staticmethod
    def _tool(
        name: object, ts: str | None, arguments: object, *, nested: bool = True
    ) -> dict[str, object]:
        fields: dict[str, object] = {"toolName": name, "arguments": arguments}
        record: dict[str, object] = {"type": "tool.execution_start"}
        if ts is not None:
            record["timestamp"] = ts
        if nested:
            record["data"] = fields
        else:
            record.update(fields)
        return record

    def _row(self, session_ids: list[str]) -> dict[str, object]:
        launches = [
            {
                "kind": "worker",
                "slug": "copilot-ttfw",
                "ts": "2026-01-01T00:00:00Z",
                "worker_session": session_id,
                "worker_harness": "copilot",
            }
            for session_id in session_ids
        ]
        items = {
            "copilot-ttfw": {
                "id": "copilot-ttfw",
                "status": "done",
                "completed_at": "2026-01-01T00:30:00Z",
            }
        }
        rows = worker_run_metrics.compute_report(launches, items, {})
        self.assertEqual(len(rows), 1)
        return rows[0]

    @staticmethod
    def _ttfw_cell(rows: list[dict[str, object]]) -> str:
        buf = io.StringIO()
        worker_run_metrics._render_text(rows, quiet=False, file=buf)
        lines = buf.getvalue().splitlines()
        self_header = lines[0].split()
        # MedTTFW is the seventh header and its cell never contains a space, so
        # token position is stable even though later cells ("unmeasured (AIC)")
        # do.
        return lines[2].split()[self_header.index("MedTTFW")]

    def test_copilot_first_write_is_joined_from_events_jsonl(self) -> None:
        session_id = "123e4567-e89b-12d3-a456-426614174100"
        self._events(
            session_id,
            [
                self._start(session_id),
                self._tool("view", "2026-01-01T00:01:00Z", {"path": "/x/a.ts"}),
                self._tool("create", "2026-01-01T00:15:30Z", {"path": "a.ts"}),
            ],
        )

        row = self._row([session_id])

        self.assertEqual(row["first_write"]["median_minutes"], 15.5)
        self.assertEqual(row["first_write"]["minutes_measured_sessions"], 1)
        self.assertEqual(row["first_write"]["unmeasured_sessions"], 0)
        self.assertTrue(row["first_write"]["minutes_complete"])

    def test_copilot_apply_patch_counts_only_with_a_path_header(self) -> None:
        no_path = "123e4567-e89b-12d3-a456-426614174101"
        self._events(
            no_path,
            [
                self._start(no_path),
                self._tool(
                    "apply_patch",
                    "2026-01-01T00:05:00Z",
                    "*** Begin Patch\n*** Update File:   \n*** End Patch\n",
                ),
                self._tool("edit", "2026-01-01T00:20:00Z", {"path": "b.ts"}),
            ],
        )
        missing = herdr_queue_runner.copilot_first_write(no_path)
        self.assertIsNone(missing.minutes)
        self.assertFalse(missing.complete)
        self.assertEqual(missing.problems, ("unrecognised-write-args",))

        padded = "123e4567-e89b-12d3-a456-426614174102"
        self._events(
            padded,
            [
                self._start(padded),
                self._tool(
                    "apply_patch",
                    "2026-01-01T00:05:00Z",
                    "*** Begin Patch\n*** Update File:   /repo/c.ts\n*** End Patch\n",
                ),
            ],
        )
        measured = herdr_queue_runner.copilot_first_write(padded)
        self.assertEqual(measured.minutes, 5.0)
        self.assertTrue(measured.complete)
        self.assertEqual(measured.problems, ())

    def test_copilot_missing_events_renders_unmeasured(self) -> None:
        session_id = "123e4567-e89b-12d3-a456-426614174103"

        row = self._row([session_id])

        self.assertIsNone(row["first_write"]["median_minutes"])
        self.assertEqual(row["first_write"]["unmeasured_sessions"], 1)
        self.assertFalse(row["first_write"]["minutes_complete"])
        self.assertEqual(self._ttfw_cell([row]), "unmeasured")
        self.assertEqual(
            herdr_queue_runner.copilot_first_write(session_id).problems, ("missing",)
        )

    def test_copilot_events_without_session_start_is_unmeasured(self) -> None:
        session_id = "123e4567-e89b-12d3-a456-426614174104"
        self._events(
            session_id,
            [self._tool("create", "2026-01-01T00:05:00Z", {"path": "a.ts"})],
        )

        row = self._row([session_id])

        self.assertIsNone(row["first_write"]["median_minutes"])
        self.assertEqual(row["first_write"]["unmeasured_sessions"], 1)
        self.assertEqual(
            herdr_queue_runner.copilot_first_write(session_id).problems, ("no-start",)
        )

    @pytest.mark.regression(
        "copilot-first-write-deeply-nested-record",
        "RecursionError: Stack overflow (used 8152 kB) while decoding a JSON array from a unicode string",
    )
    def test_copilot_first_write_names_a_deeply_nested_record(self) -> None:
        session_id = "123e4567-e89b-12d3-a456-426614174105"
        self._raw_events(session_id, "[" * 100_000 + "]" * 100_000 + "\n")

        measured = herdr_queue_runner.copilot_first_write(session_id)

        self.assertIsNone(measured.minutes)
        self.assertFalse(measured.complete)
        self.assertFalse(measured.unreadable)
        self.assertEqual(measured.problems, ("malformed-json@line:1",))

    def _raw_events(self, session_id: str, text: str) -> None:
        events = (
            Path.home() / ".copilot" / "session-state" / session_id / "events.jsonl"
        )
        events.parent.mkdir(parents=True, exist_ok=True)
        events.write_text(text)

    @staticmethod
    def _usage(nano: int = 0) -> dict[str, object]:
        return {
            "type": "session.usage_record",
            "data": {
                "usage": {
                    "aiCreditsStatus": "complete",
                    "copilotUsage": {"totalNanoAiu": nano},
                }
            },
        }

    def test_copilot_first_write_edge_cases(self) -> None:
        tail = json.dumps(self._tool("create", "2026-01-01T00:05:00Z", {"path": "a.ts"}))
        write_prefixed = json.dumps(
            self._tool("create", None, {"path": "a.ts"})
        ) + "\n" + json.dumps(
            self._tool("edit", "2026-01-01T00:20:00Z", {"path": "b.ts"})
        )
        cases: list[tuple[str, str, float | None, bool, tuple[str, ...]]] = [
            (
                "start-time-falls-back-to-record-timestamp",
                json.dumps(self._start("case-a", start_time=None))
                + "\n"
                + tail
                + "\n",
                5.0,
                True,
                (),
            ),
            (
                "tool-fields-at-top-level",
                json.dumps(self._start("case-b"))
                + "\n"
                + json.dumps(
                    self._tool(
                        "create", "2026-01-01T00:05:00Z", {"path": "a.ts"}, nested=False
                    )
                )
                + "\n",
                5.0,
                True,
                (),
            ),
            (
                "tool-name-unnamed",
                json.dumps(self._start("case-c"))
                + "\n"
                + json.dumps(
                    {
                        "type": "tool.execution_start",
                        "timestamp": "2026-01-01T00:05:00Z",
                        "toolName": None,
                        "data": {"toolName": "create", "arguments": {"path": "a.ts"}},
                    }
                )
                + "\n",
                None,
                False,
                ("unparseable-tool-name",),
            ),
            (
                "non-dict-data-does-not-raise",
                json.dumps(self._start("case-d"))
                + "\n"
                + json.dumps(
                    {
                        "type": "tool.execution_start",
                        "timestamp": "2026-01-01T00:05:00Z",
                        "data": "not-a-mapping",
                    }
                )
                + "\n",
                None,
                False,
                ("unparseable-tool-name",),
            ),
            (
                "unparseable-write-timestamp-does-not-fall-through",
                json.dumps(self._start("case-e")) + "\n" + write_prefixed + "\n",
                None,
                False,
                ("write-timestamp-unparseable",),
            ),
            (
                "write-before-start",
                json.dumps(self._start("case-f"))
                + "\n"
                + json.dumps(
                    self._tool("create", "2025-12-31T23:59:00Z", {"path": "a.ts"})
                )
                + "\n",
                None,
                False,
                ("write-before-start",),
            ),
            (
                "malformed-line-before-write",
                json.dumps(self._start("case-g"))
                + "\n"
                + "{not json\n"
                + tail
                + "\n",
                None,
                False,
                ("malformed-json@line:2",),
            ),
            (
                "malformed-line-after-write",
                json.dumps(self._start("case-h"))
                + "\n"
                + tail
                + "\n"
                + "{not json\n",
                5.0,
                True,
                (),
            ),
            (
                "unterminated-tail-ignored",
                # The write record itself is the unterminated tail: a live
                # appender's partial line is skipped, never counted as a write.
                json.dumps(self._start("case-i")) + "\n" + tail,
                None,
                True,
                (),
            ),
            (
                "first-start-wins-on-resume",
                json.dumps(self._start("case-j"))
                + "\n"
                + json.dumps(
                    {
                        "type": "session.start",
                        "timestamp": "2026-01-01T00:40:00Z",
                        "data": {
                            "sessionId": "case-j",
                            "startTime": "2026-01-01T00:40:00Z",
                        },
                    }
                )
                + "\n"
                + json.dumps(
                    self._tool("create", "2026-01-01T00:45:00Z", {"path": "a.ts"})
                )
                + "\n",
                45.0,
                True,
                (),
            ),
            (
                "boolean-write-timestamp",
                # A JSON ``false`` is an int subclass: reading it as epoch 0
                # would report clock skew instead of an unparseable timestamp.
                json.dumps(self._start("case-k"))
                + "\n"
                + json.dumps(
                    {
                        "type": "tool.execution_start",
                        "timestamp": False,
                        "data": {"toolName": "create", "arguments": {"path": "a.ts"}},
                    }
                )
                + "\n",
                None,
                False,
                ("write-timestamp-unparseable",),
            ),
            (
                "huge-numeric-write-timestamp",
                json.dumps(self._start("case-l"))
                + "\n"
                + json.dumps(
                    {
                        "type": "tool.execution_start",
                        "timestamp": 1e300,
                        "data": {"toolName": "create", "arguments": {"path": "a.ts"}},
                    }
                )
                + "\n",
                None,
                False,
                ("write-timestamp-unparseable",),
            ),
            (
                "unparseable-start",
                json.dumps(
                    {
                        "type": "session.start",
                        "timestamp": "bad",
                        "data": {"sessionId": "case-m", "startTime": "bad"},
                    }
                )
                + "\n"
                + tail
                + "\n",
                None,
                False,
                ("unparseable-start",),
            ),
            (
                "non-object-line-before-write",
                json.dumps(self._start("case-n"))
                + "\n"
                + "[1, 2]\n"
                + tail
                + "\n",
                None,
                False,
                ("non-object@line:2",),
            ),
            (
                "edit-without-a-path",
                json.dumps(self._start("case-o"))
                + "\n"
                + json.dumps(self._tool("edit", "2026-01-01T00:05:00Z", {}))
                + "\n",
                None,
                False,
                ("unrecognised-write-args",),
            ),
            (
                "create-arguments-as-a-string",
                json.dumps(self._start("case-p"))
                + "\n"
                + json.dumps(
                    self._tool("create", "2026-01-01T00:05:00Z", '{"path": "a.ts"}')
                )
                + "\n",
                None,
                False,
                ("unrecognised-write-args",),
            ),
            (
                "apply-patch-arguments-as-an-object",
                json.dumps(self._start("case-q"))
                + "\n"
                + json.dumps(
                    self._tool(
                        "apply_patch",
                        "2026-01-01T00:05:00Z",
                        {"patch": "*** Begin Patch\n*** Add File: /x.ts\n*** End Patch"},
                    )
                )
                + "\n",
                None,
                False,
                ("unrecognised-write-args",),
            ),
        ]

        for index, (name, text, minutes, complete, problems) in enumerate(cases):
            with self.subTest(case=name):
                session_id = f"123e4567-e89b-12d3-a456-4266141743{index:02d}"
                self._raw_events(session_id, text)
                result = herdr_queue_runner.copilot_first_write(session_id)
                self.assertEqual(result.minutes, minutes, name)
                self.assertEqual(result.complete, complete, name)
                self.assertEqual(result.problems, problems, name)

    def test_copilot_invalid_utf8_before_write(self) -> None:
        session_id = "123e4567-e89b-12d3-a456-426614174400"
        events = (
            Path.home() / ".copilot" / "session-state" / session_id / "events.jsonl"
        )
        events.parent.mkdir(parents=True, exist_ok=True)
        events.write_bytes(
            json.dumps(self._start(session_id)).encode("utf-8")
            + b"\n\xff\xfe not utf-8\n"
            + json.dumps(
                self._tool("create", "2026-01-01T00:05:00Z", {"path": "a.ts"})
            ).encode("utf-8")
            + b"\n"
        )

        result = herdr_queue_runner.copilot_first_write(session_id)

        self.assertIsNone(result.minutes)
        self.assertFalse(result.complete)
        self.assertEqual(result.problems, ("invalid-utf8@line:2",))

    def test_copilot_unreadable_events_counts_as_unmeasured(self) -> None:
        session_id = "123e4567-e89b-12d3-a456-426614174401"
        # A directory where the log should be: the path exists, the open fails
        # with a non-missing OSError.
        (Path.home() / ".copilot" / "session-state" / session_id / "events.jsonl").mkdir(
            parents=True
        )

        result = herdr_queue_runner.copilot_first_write(session_id)
        self.assertTrue(result.unreadable)
        self.assertFalse(result.complete)
        self.assertEqual(result.problems, ("unreadable",))

        row = self._row([session_id])
        self.assertIsNone(row["first_write"]["median_minutes"])
        self.assertEqual(row["first_write"]["unmeasured_sessions"], 1)

    def test_sessionless_launches_count_only_for_ttfw_harnesses(self) -> None:
        rows = worker_run_metrics.compute_report(
            [
                {
                    "kind": "worker",
                    "slug": "no-session",
                    "ts": "2026-01-01T00:00:00Z",
                    "worker_harness": harness,
                }
                for harness in ("copilot", "agy")
            ],
            {"no-session": {"id": "no-session", "status": "open"}},
            {},
        )
        by_harness = {row["harness"]: row for row in rows}

        self.assertEqual(by_harness["copilot"]["first_write"]["unmeasured_sessions"], 1)
        self.assertFalse(by_harness["copilot"]["first_write"]["minutes_complete"])
        self.assertEqual(
            self._ttfw_cell([by_harness["copilot"]]), "unmeasured"
        )
        self.assertEqual(by_harness["agy"]["first_write"]["unmeasured_sessions"], 0)
        # A harness that does not measure TTFW reports no verdict at all, not a
        # clean one: JSON consumers must be able to tell it from "measured, no
        # write yet".
        self.assertIsNone(by_harness["agy"]["first_write"]["minutes_complete"])
        self.assertEqual(self._ttfw_cell([by_harness["agy"]]), "-")

    def test_partial_median_footnote_printed(self) -> None:
        measured = "123e4567-e89b-12d3-a456-426614174402"
        unmeasured = "123e4567-e89b-12d3-a456-426614174403"
        self._events(
            measured,
            [
                self._start(measured),
                self._tool("create", "2026-01-01T00:05:00Z", {"path": "a.ts"}),
                self._usage(),
            ],
        )
        self._events(
            unmeasured,
            [self._tool("create", "2026-01-01T00:05:00Z", {"path": "b.ts"}), self._usage()],
        )

        row = self._row([measured, unmeasured])
        rendered = io.StringIO()
        worker_run_metrics._render_text([row], quiet=False, file=rendered)
        lines = rendered.getvalue().splitlines()

        # Spend is complete, so the footnote can only be explaining the `*`
        # that marks a median of the measured subset.
        self.assertTrue(row["first_write"]["spend_complete"])
        self.assertEqual(self._ttfw_cell([row]), "5.0m*")
        self.assertTrue(lines[-1].startswith("*"))

    def test_all_unmeasured_cell_needs_no_footnote(self) -> None:
        session_id = "123e4567-e89b-12d3-a456-426614174404"
        self._events(
            session_id,
            [
                self._usage(),
                self._tool("create", "2026-01-01T00:05:00Z", {"path": "a.ts"}),
            ],
        )

        row = self._row([session_id])
        rendered = io.StringIO()
        worker_run_metrics._render_text([row], quiet=False, file=rendered)
        lines = rendered.getvalue().splitlines()

        self.assertTrue(row["first_write"]["spend_complete"])
        self.assertEqual(self._ttfw_cell([row]), "unmeasured")
        # No glyph on the table needs explaining.
        self.assertEqual(lines[-1].split()[0], "copilot")

    def test_copilot_first_write_counts_a_write_outside_cwd(self) -> None:
        # Mirrors pi's worker rule (worker_run_metrics passes repo="/" to the pi
        # milestone): a worker writes its spec file to the grill dir, or edits a
        # sibling worktree, before touching the launch cwd. The first write is
        # the first one anywhere -- filtering Copilot to its own root would make
        # the two harnesses' medians incomparable.
        session_id = "123e4567-e89b-12d3-a456-426614174500"
        self._events(
            session_id,
            [
                self._start(session_id),
                self._tool(
                    "apply_patch",
                    "2026-01-01T00:02:00Z",
                    "*** Begin Patch\n"
                    "*** Add File: /home/yanil/.agent-toolkit/data/grill/spec.md\n"
                    "*** End Patch\n",
                ),
                self._tool(
                    "create", "2026-01-01T00:15:00Z", {"path": "/repo/test/x.py"}
                ),
            ],
        )

        result = herdr_queue_runner.copilot_first_write(session_id)

        self.assertEqual(result.minutes, 2.0)
        self.assertTrue(result.complete)

    def test_copilot_mixed_row_marks_partial_median(self) -> None:
        measured = "123e4567-e89b-12d3-a456-426614174105"
        self._events(
            measured,
            [
                self._start(measured),
                self._tool("create", "2026-01-01T00:05:00Z", {"path": "a.ts"}),
            ],
        )
        unmeasured = "123e4567-e89b-12d3-a456-426614174106"
        self._events(
            unmeasured,
            [self._tool("create", "2026-01-01T00:05:00Z", {"path": "b.ts"})],
        )

        row = self._row([measured, unmeasured])

        self.assertEqual(row["first_write"]["median_minutes"], 5.0)
        self.assertEqual(row["first_write"]["minutes_measured_sessions"], 1)
        self.assertEqual(row["first_write"]["unmeasured_sessions"], 1)
        self.assertEqual(self._ttfw_cell([row]), "5.0m*")

    def _pi_row(self, info_by_session: dict[str, object]) -> list[dict[str, object]]:
        launches = [
            {
                "kind": "worker",
                "slug": "pi-ttfw",
                "ts": "2026-01-01T00:00:00Z",
                "worker_session": session,
                "worker_harness": "pi",
            }
            for session in info_by_session
            if session.endswith(".jsonl")
        ]
        items = {
            "pi-ttfw": {
                "id": "pi-ttfw",
                "status": "done",
                "completed_at": "2026-01-01T00:30:00Z",
            }
        }
        original = worker_run_metrics._pi_session_info
        worker_run_metrics._pi_session_info = lambda path: info_by_session[str(path)]
        try:
            return worker_run_metrics.compute_report(launches, items, {})
        finally:
            worker_run_metrics._pi_session_info = original

    @staticmethod
    def _pi_info(**overrides: object) -> object:
        fields: dict[str, object] = {
            "harness": "pi",
            "session_model": "m",
            "minutes_to_first_write": 5.0,
            "spend_to_first_write": None,
            "first_write_complete": True,
            "total_spend": 1.0,
            "total_spend_complete": True,
            "readable": True,
            "first_write_minutes_complete": True,
        }
        fields.update(overrides)
        return worker_run_metrics.SessionInfo(**fields)  # type: ignore[arg-type]

    def test_pi_no_write_row_renders_dash(self) -> None:
        session = "/sandbox/.pi/agent/sessions/x/no-write.jsonl"
        rows = self._pi_row(
            {session: self._pi_info(minutes_to_first_write=None)}
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["first_write"]["unmeasured_sessions"], 0)
        self.assertEqual(self._ttfw_cell(rows), "-")

    def test_pi_costless_write_keeps_the_median(self) -> None:
        session = "/sandbox/.pi/agent/sessions/x/no-cost.jsonl"
        rows = self._pi_row(
            {
                session: self._pi_info(
                    spend_to_first_write=None, first_write_complete=False
                )
            }
        )

        self.assertEqual(rows[0]["first_write"]["median_minutes"], 5.0)
        self.assertEqual(rows[0]["first_write"]["unmeasured_sessions"], 0)
        # A missing native cost is a spend question, not a time question.
        self.assertFalse(rows[0]["first_write"]["spend_complete"])

    def test_ttfw_harness_set_matches_each_session_reader(self) -> None:
        self.assertEqual(
            worker_run_metrics._TTFW_HARNESSES, frozenset({"pi", "copilot"})
        )

        unreadable_pi = worker_run_metrics._pi_session_info(
            Path("/sandbox/.pi/agent/sessions/x/missing.jsonl")
        )
        self.assertFalse(unreadable_pi.readable)
        self.assertIs(unreadable_pi.first_write_minutes_complete, False)

        db = self.sandbox / "agy" / "conv.db"
        _agy_db(db, ["req-1"])
        agy = worker_run_metrics._agy_session_info(str(db))
        self.assertIs(agy.first_write_minutes_complete, None)

if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
