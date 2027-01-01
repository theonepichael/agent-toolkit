#!/usr/bin/env python3
"""Tests for decision_registry.py. Run with: python3 test_decision_registry.py"""

import copy
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402
from pytest_shim import pytest
import decision_registry as vp


def make_decision(
    decision_id: str,
    *,
    decision: str | None = "some decision text",
    reasoning: str = "some reasoning",
    source: str | None = "user",
    verdict: dict | None = None,
    question: str = "some question?",
) -> dict:
    return {
        "id": decision_id,
        "question": question,
        "reasoning": reasoning,
        "decision": decision,
        "source": source,
        "verdict": verdict,
    }


def make_session(
    slug: str, decisions: list[dict], backlog_slug: str | None = None
) -> dict:
    return {
        "schema_version": 1,
        "slug": slug,
        "topic": "topic",
        "created": "2026-08-01",
        "updated": "2026-08-01",
        "plan_path": None,
        "pending_execution": False,
        "backlog_slug": backlog_slug,
        "decisions": decisions,
    }


def promoted(session_slug: str = "s1", decision_id: str = "d1", **overrides) -> dict:
    """A make_decision() that classifies as AUTO_PROMOTE."""
    base = dict(
        decision="do the thing",
        reasoning="because reasons",
        source="user",
        verdict={"result": "VERIFIED", "evidence": "e", "date": "2026-08-01"},
    )
    base.update(overrides)
    return make_session(
        session_slug, [make_decision(decision_id, **base)]
    )


class TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp())
        self.data_dir = self.tmpdir / "grill"
        self.data_dir.mkdir()
        self.registry_dir = self.data_dir / "decision_registry"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def write_session(self, session: dict) -> None:
        """Write a session file to the data dir (only for CLI-level tests)."""
        path = self.data_dir / f"{session['slug']}.json"
        path.write_text(json.dumps(session))

    def registry_file(self, backlog_slug: str | None) -> Path:
        name = backlog_slug or "_global"
        return self.registry_dir / f"{name}.json"

    def write_registry(self, backlog_slug: str | None, records: list[dict]) -> None:
        path = self.registry_file(backlog_slug)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(records))


# ── pure classification ──────────────────────────────────────────────────


class ClassificationTests(TempDirTestCase):
    def test_open_decision_not_classified(self) -> None:
        d = make_decision("open-one", decision=None, source=None)
        self.assertTrue(vp.is_open(d))

    def test_user_verified_is_auto_promote(self) -> None:
        d = make_decision(
            "d1",
            source="user",
            verdict={"result": "VERIFIED", "evidence": "e", "date": "2026-08-01"},
        )
        self.assertEqual(vp.classify_decision(d), vp.AUTO_PROMOTE)

    def test_assumed_source_is_needs_review(self) -> None:
        d = make_decision("d2", source="assumed", verdict=None)
        self.assertEqual(vp.classify_decision(d), vp.NEEDS_REVIEW)
        self.assertEqual(vp.needs_review_reason(d), "assumed_defaulted")

    def test_defaulted_source_is_needs_review(self) -> None:
        d = make_decision("d3", source="defaulted", verdict=None)
        self.assertEqual(vp.classify_decision(d), vp.NEEDS_REVIEW)

    def test_disputed_verdict_is_needs_review(self) -> None:
        d = make_decision(
            "d4",
            source="user",
            verdict={"result": "DISPUTED", "evidence": "e", "date": "2026-08-01"},
        )
        self.assertEqual(vp.classify_decision(d), vp.NEEDS_REVIEW)
        self.assertEqual(vp.needs_review_reason(d), "disputed_unverifiable")

    def test_unverifiable_verdict_is_needs_review(self) -> None:
        d = make_decision(
            "d5",
            source="user",
            verdict={"result": "UNVERIFIABLE", "evidence": "e", "date": "2026-08-01"},
        )
        self.assertEqual(vp.classify_decision(d), vp.NEEDS_REVIEW)

    def test_tested_with_no_verdict_is_needs_review(self) -> None:
        d = make_decision("d6", source="tested", verdict=None)
        self.assertEqual(vp.classify_decision(d), vp.NEEDS_REVIEW)
        self.assertEqual(vp.needs_review_reason(d), "tested_no_verdict")

    def test_tested_with_verified_verdict_is_auto_promote(self) -> None:
        d = make_decision(
            "d7",
            source="tested",
            verdict={"result": "VERIFIED", "evidence": "e", "date": "2026-08-01"},
        )
        self.assertEqual(vp.classify_decision(d), vp.AUTO_PROMOTE)

    def test_non_promotable_boundary_cases_stay_needs_review(self) -> None:
        for source, result in (
            ("assumed", "VERIFIED"),
            ("defaulted", "VERIFIED"),
            ("tested", "DISPUTED"),
            ("tested", "UNVERIFIABLE"),
        ):
            d = make_decision(
                f"b-{source}-{result}",
                source=source,
                verdict={"result": result, "evidence": "e", "date": "2026-08-01"},
            )
            self.assertEqual(vp.classify_decision(d), vp.NEEDS_REVIEW)

    def test_user_with_no_verdict_is_pending_verification(self) -> None:
        d = make_decision("d8", source="user", verdict=None)
        self.assertEqual(vp.classify_decision(d), vp.PENDING_VERIFICATION)

    def test_invalid_source_is_schema_anomaly(self) -> None:
        d = make_decision("d9", source="bogus", verdict=None)
        self.assertEqual(vp.classify_decision(d), vp.SCHEMA_ANOMALY)
        self.assertIn("invalid source", vp.anomaly_reason(d))

    def test_invalid_verdict_result_is_schema_anomaly(self) -> None:
        d = make_decision(
            "d10",
            source="user",
            verdict={"result": "BOGUS", "evidence": "e", "date": "2026-08-01"},
        )
        self.assertEqual(vp.classify_decision(d), vp.SCHEMA_ANOMALY)
        self.assertIn("invalid verdict.result", vp.anomaly_reason(d))


# ── classify(): read-only pass ───────────────────────────────────────────────


class ClassifyTests(TempDirTestCase):
    def test_classify_writes_nothing(self) -> None:
        """The headline read-only guarantee: pending promotions AND supersedes
        previewed, nothing on disk — not even the registry directory."""
        sessions = [promoted()]
        report = vp.classify(sessions, registry_dir=self.registry_dir)
        self.assertEqual(report["promoted_count"], 1)
        self.assertFalse(self.registry_dir.exists())
        self.assertFalse((self.data_dir / "needs-review").exists())

    def test_open_decisions_excluded_from_totals(self) -> None:
        sessions = [
            make_session(
                "s1",
                [
                    make_decision("open1", decision=None, source=None, verdict=None),
                    make_decision("d1"),
                ],
            )
        ]
        report = vp.classify(sessions, registry_dir=self.registry_dir)
        self.assertEqual(report["total_decisions"], 2)
        self.assertEqual(report["open_decisions"], 1)
        self.assertEqual(sum(report["bucket_counts"].values()), 1)

    def test_classify_previews_pending_supersede_without_writing(self) -> None:
        """A promoted record whose decision later vanished must be *reported* as
        superseded by classify, while the on-disk record stays active."""
        self.write_registry(
            None,
            [
                make_registry_record(
                    text="gone", source_slug="s1", source_decision_id="d1"
                )
            ],
        )
        before = self.registry_file(None).read_bytes()
        report = vp.classify([], registry_dir=self.registry_dir)
        self.assertEqual(report["superseded_count"], 1)
        self.assertEqual(self.registry_file(None).read_bytes(), before)

    def test_anomaly_entries_reported(self) -> None:
        sessions = [make_session("s1", [make_decision("d1", source="bogus")])]
        report = vp.classify(sessions, registry_dir=self.registry_dir)
        self.assertEqual(len(report["anomaly_entries"]), 1)
        slug, decision_id, reason = report["anomaly_entries"][0]
        self.assertEqual((slug, decision_id), ("s1", "d1"))
        self.assertIn("invalid source", reason)

    def test_classify_does_not_mutate_input_sessions(self) -> None:
        sessions = [promoted()]
        snapshot = copy.deepcopy(sessions)
        vp.classify(sessions, registry_dir=self.registry_dir)
        self.assertEqual(sessions, snapshot)

    def test_registry_dir_required_keyword_only(self) -> None:
        with self.assertRaises(TypeError):
            vp.classify([promoted()])  # type: ignore[call-arg]


# ── promote(): the only write path ──────────────────────────────────────────


class PromoteTests(TempDirTestCase):
    def test_promote_writes_registry_record(self) -> None:
        sessions = [
            make_session(
                "s1",
                [
                    make_decision(
                        "d1",
                        decision="do the thing",
                        reasoning="because reasons",
                        source="user",
                        verdict={
                            "result": "VERIFIED",
                            "evidence": "e",
                            "date": "2026-08-01",
                        },
                    )
                ],
                backlog_slug="proj-x",
            )
        ]
        report = vp.promote(sessions, registry_dir=self.registry_dir)
        self.assertEqual(report["promoted_count"], 1)

        records = json.loads(self.registry_file("proj-x").read_text())
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["text"], "do the thing")
        self.assertEqual(rec["reasoning"], "because reasons")
        self.assertEqual(rec["source_slug"], "s1")
        self.assertEqual(rec["source_decision_id"], "d1")
        self.assertEqual(rec["backlog_slug"], "proj-x")
        self.assertEqual(rec["confidence"], "verified")
        self.assertEqual(rec["status"], "active")
        self.assertIn("promoted_at", rec)

    def test_tested_verified_decision_is_promoted(self) -> None:
        sessions = [promoted(decision="tested fact", source="tested")]
        report = vp.promote(sessions, registry_dir=self.registry_dir)
        self.assertEqual(report["promoted_count"], 1)
        records = json.loads(self.registry_file(None).read_text())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["text"], "tested fact")
        self.assertEqual(records[0]["status"], "active")

    def test_nothing_dirty_writes_no_directory(self) -> None:
        """A NEEDS_REVIEW decision touches nothing at all."""
        sessions = [make_session("s1", [make_decision("d1", source="assumed")])]
        vp.promote(sessions, registry_dir=self.registry_dir)
        self.assertFalse(self.registry_dir.exists())
        self.assertFalse((self.data_dir / "needs-review").exists())

    def test_global_backlog_slug_uses_underscore_global_file(self) -> None:
        sessions = [promoted()]
        vp.promote(sessions, registry_dir=self.registry_dir)
        self.assertTrue(self.registry_file(None).exists())

    def test_rerun_is_idempotent_no_duplicate_promotion(self) -> None:
        sessions = [promoted()]
        first = vp.promote(sessions, registry_dir=self.registry_dir)
        second = vp.promote(sessions, registry_dir=self.registry_dir)
        self.assertEqual(first["promoted_count"], 1)
        self.assertEqual(second["promoted_count"], 0)
        records = json.loads(self.registry_file(None).read_text())
        self.assertEqual(len(records), 1)

    def test_classify_then_promote_matches_promote_alone(self) -> None:
        """The no-caller-visible-mutation contract: a dry run followed by the
        write on the *same list object* reports exactly what the write alone
        reports."""
        sessions = [promoted()]
        dry = vp.classify(sessions, registry_dir=self.registry_dir)
        applied_after_dry = vp.promote(sessions, registry_dir=self.registry_dir)
        fresh_dir = self.tmpdir / "grill2" / "decision_registry"
        applied_fresh = vp.promote([promoted()], registry_dir=fresh_dir)
        for key in ("promoted_count", "superseded_count", "total_decisions"):
            self.assertEqual(dry[key], applied_fresh[key])
            self.assertEqual(applied_after_dry[key], applied_fresh[key])

    def test_registry_dir_required_keyword_only(self) -> None:
        with self.assertRaises(TypeError):
            vp.promote([promoted()])  # type: ignore[call-arg]


# ── load_registry_file schema enforcement (criterion 6) ──────────────────────


class LoadRegistryFileSchemaTests(TempDirTestCase):
    """load_registry_file enforces the version-1 container shape and version."""

    def _write(self, name: str, text: str) -> Path:
        self.registry_dir.mkdir(parents=True, exist_ok=True)
        path = self.registry_dir / name
        path.write_text(text)
        return path

    def test_valid_list_accepted_unchanged(self) -> None:
        records = [make_registry_record(text="settled"), make_registry_record(text="other")]
        path = self._write("_global.json", json.dumps(records))
        self.assertEqual(vp.load_registry_file(path), records)

    def test_missing_file_returns_empty(self) -> None:
        self.assertEqual(vp.load_registry_file(self.registry_dir / "absent.json"), [])

    def test_schema_version_constant_is_one(self) -> None:
        self.assertEqual(vp.REGISTRY_SCHEMA_VERSION, 1)

    def test_unreadable_file_raises_with_path(self) -> None:
        path = self._write("ro.json", json.dumps([make_registry_record()]))
        os.chmod(path, 0o000)
        try:
            with self.assertRaises(vp.RegistrySchemaError) as ctx:
                vp.load_registry_file(path)
            self.assertEqual(ctx.exception.path, path)
            self.assertIn("cannot read", str(ctx.exception))
        finally:
            os.chmod(path, 0o644)

    def test_non_utf8_bytes_raise_with_path(self) -> None:
        self.registry_dir.mkdir(parents=True, exist_ok=True)
        path = self.registry_dir / "bad.json"
        path.write_bytes(b"\xff\xff")  # invalid UTF-8
        with self.assertRaises(vp.RegistrySchemaError) as ctx:
            vp.load_registry_file(path)
        self.assertEqual(ctx.exception.path, path)
        self.assertIn("cannot read", str(ctx.exception))

    def test_invalid_json_raises_with_path(self) -> None:
        path = self._write("broken.json", "{not json")
        with self.assertRaises(vp.RegistrySchemaError) as ctx:
            vp.load_registry_file(path)
        self.assertEqual(ctx.exception.path, path)
        self.assertIn("invalid JSON", str(ctx.exception))

    def test_schema_1_object_raises(self) -> None:
        path = self._write("_global.json", json.dumps({"schema": 1}))
        with self.assertRaises(vp.RegistrySchemaError) as ctx:
            vp.load_registry_file(path)
        self.assertEqual(ctx.exception.path, path)
        self.assertIn("top-level JSON list", str(ctx.exception))

    def test_schema_2_object_raises(self) -> None:
        path = self._write("_global.json", json.dumps({"schema": 2}))
        with self.assertRaises(vp.RegistrySchemaError) as ctx:
            vp.load_registry_file(path)
        self.assertEqual(ctx.exception.path, path)
        self.assertIn("unsupported registry schema 2", str(ctx.exception))

    def test_non_integer_schema_raises(self) -> None:
        path = self._write("_global.json", json.dumps({"schema": "2"}))
        with self.assertRaises(vp.RegistrySchemaError) as ctx:
            vp.load_registry_file(path)
        self.assertEqual(ctx.exception.path, path)
        self.assertIn("invalid schema value", str(ctx.exception))

    def test_object_without_schema_raises(self) -> None:
        path = self._write("_global.json", json.dumps({"not": "schema"}))
        with self.assertRaises(vp.RegistrySchemaError) as ctx:
            vp.load_registry_file(path)
        self.assertEqual(ctx.exception.path, path)

    def test_scalar_raises(self) -> None:
        path = self._write("_global.json", json.dumps(42))
        with self.assertRaises(vp.RegistrySchemaError) as ctx:
            vp.load_registry_file(path)
        self.assertEqual(ctx.exception.path, path)

    def test_list_with_non_object_item_raises(self) -> None:
        path = self._write(
            "_global.json", json.dumps([make_registry_record(), "not an object"])
        )
        with self.assertRaises(vp.RegistrySchemaError) as ctx:
            vp.load_registry_file(path)
        self.assertEqual(ctx.exception.path, path)


# ── supersede pass (via promote) ─────────────────────────────────────────────


class SupersedeTests(TempDirTestCase):
    def _promote_one(self) -> None:
        vp.promote([promoted()], registry_dir=self.registry_dir)

    def test_removed_decision_supersedes_record(self) -> None:
        self._promote_one()
        report = vp.promote([make_session("s1", [])], registry_dir=self.registry_dir)
        self.assertEqual(report["superseded_count"], 1)
        records = json.loads(self.registry_file(None).read_text())
        self.assertEqual(records[0]["status"], "superseded")
        self.assertIn("no longer exists", records[0]["reason"])

    def test_reopened_decision_supersedes_record(self) -> None:
        self._promote_one()
        sessions = [
            make_session(
                "s1", [make_decision("d1", decision=None, source=None, verdict=None)]
            )
        ]
        report = vp.promote(sessions, registry_dir=self.registry_dir)
        self.assertEqual(report["superseded_count"], 1)
        records = json.loads(self.registry_file(None).read_text())
        self.assertEqual(records[0]["status"], "superseded")
        self.assertIn("open again", records[0]["reason"])

    def test_revised_text_supersedes_and_repromotes(self) -> None:
        self._promote_one()
        sessions = [
            make_session(
                "s1",
                [
                    make_decision(
                        "d1",
                        decision="revised text",
                        source="user",
                        verdict={
                            "result": "VERIFIED",
                            "evidence": "e2",
                            "date": "2026-08-02",
                        },
                    )
                ],
            )
        ]
        report = vp.promote(sessions, registry_dir=self.registry_dir)
        self.assertEqual(report["superseded_count"], 1)
        self.assertEqual(report["promoted_count"], 1)
        records = json.loads(self.registry_file(None).read_text())
        self.assertEqual(len(records), 2)
        statuses = {r["status"] for r in records}
        self.assertEqual(statuses, {"superseded", "active"})
        active = next(r for r in records if r["status"] == "active")
        self.assertEqual(active["text"], "revised text")

    def test_verdict_flip_without_text_change_supersedes(self) -> None:
        self._promote_one()
        sessions = [
            make_session(
                "s1",
                [
                    make_decision(
                        "d1",
                        decision="do the thing",
                        source="user",
                        verdict={
                            "result": "DISPUTED",
                            "evidence": "e2",
                            "date": "2026-08-02",
                        },
                    )
                ],
            )
        ]
        report = vp.promote(sessions, registry_dir=self.registry_dir)
        self.assertEqual(report["superseded_count"], 1)
        self.assertEqual(report["promoted_count"], 0)
        records = json.loads(self.registry_file(None).read_text())
        self.assertEqual(records[0]["status"], "superseded")
        self.assertIn("no longer meets auto-promote criteria", records[0]["reason"])

    def test_verdict_reset_to_null_supersedes(self) -> None:
        self._promote_one()
        sessions = [
            make_session(
                "s1", [make_decision("d1", decision="do the thing", verdict=None)]
            )
        ]
        report = vp.promote(sessions, registry_dir=self.registry_dir)
        self.assertEqual(report["superseded_count"], 1)
        records = json.loads(self.registry_file(None).read_text())
        self.assertEqual(records[0]["status"], "superseded")

    def test_unchanged_decision_not_superseded(self) -> None:
        self._promote_one()
        report = vp.promote([promoted()], registry_dir=self.registry_dir)
        self.assertEqual(report["superseded_count"], 0)
        self.assertEqual(report["promoted_count"], 0)

    def test_supersede_pass_acts_on_every_registry_file_in_the_store(self) -> None:
        """The store-wide glob reaches backlog-scoped files search() never loads."""
        self.write_registry(
            "proj-other",
            [
                make_registry_record(
                    text="other fact", source_slug="s1", source_decision_id="d1"
                )
            ],
        )
        report = vp.promote([], registry_dir=self.registry_dir)
        self.assertEqual(report["superseded_count"], 1)
        records = json.loads(self.registry_file("proj-other").read_text())
        self.assertEqual(records[0]["status"], "superseded")

    def test_malformed_registry_file_writes_nothing(self) -> None:
        """All loads precede all writes: an unparsable store file aborts the
        write pass with zero files rewritten. Raising changes from
        json.JSONDecodeError to RegistrySchemaError."""
        self.write_registry("proj-x", [make_registry_record(text="good file")])
        self.registry_dir.joinpath("broken.json").write_text("{not json")
        sessions = [promoted()]
        with self.assertRaises(vp.RegistrySchemaError) as ctx:
            vp.promote(sessions, registry_dir=self.registry_dir)
        self.assertEqual(ctx.exception.path, self.registry_dir / "broken.json")
        # the untouched sibling file proves no partial application happened
        records = json.loads(self.registry_file("proj-x").read_text())
        self.assertEqual(records[0]["status"], "active")


# ── search side (pure, unchanged) ────────────────────────────────────────────


def make_registry_record(**overrides: object) -> dict:
    base: dict = {
        "text": "some settled fact about the topic",
        "reasoning": "because reasons that mention the topic too",
        "source_slug": "2026-09-09-some-session",
        "source_decision_id": "d1",
        "backlog_slug": None,
        "confidence": "verified",
        "promoted_at": "2026-09-09T00:00:00",
        "status": "active",
    }
    base.update(overrides)
    return base


class MatchesQueryTests(unittest.TestCase):
    def test_and_combination_requires_every_keyword(self) -> None:
        rec = make_registry_record(text="fix the registry query interface", reasoning="")
        self.assertTrue(vp.matches_query(rec, ["registry", "query"]))
        self.assertFalse(vp.matches_query(rec, ["registry", "missing"]))

    def test_case_insensitive(self) -> None:
        rec = make_registry_record(text="Fix CLI Output", reasoning="")
        self.assertTrue(vp.matches_query(rec, ["cli"]))

    def test_matches_reasoning_field_too(self) -> None:
        rec = make_registry_record(text="unrelated", reasoning="mentions ci pipeline")
        self.assertTrue(vp.matches_query(rec, ["ci"]))

    def test_short_domain_term_keywords_are_not_filtered(self) -> None:
        rec = make_registry_record(text="set up ci and cd pipelines", reasoning="")
        self.assertTrue(vp.matches_query(rec, ["ci", "cd"]))

    def test_raises_on_empty_keywords(self) -> None:
        rec = make_registry_record()
        with self.assertRaises(ValueError):
            vp.matches_query(rec, [])


class SearchRegistryTests(TempDirTestCase):
    def ids(self, keywords: list[str]) -> list[str]:
        return [
            r["source_decision_id"]
            for r in vp.search_registry(
                self.registry_dir, keywords, include_superseded=False
            )
        ]

    def test_raises_on_empty_keywords(self) -> None:
        self.write_registry(None, [make_registry_record()])
        with self.assertRaises(ValueError):
            vp.search_registry(self.registry_dir, [], include_superseded=False)

    def test_defaults_to_global_only(self) -> None:
        self.write_registry(None, [make_registry_record(text="global registry query fact")])
        self.write_registry(
            "proj-x",
            [
                make_registry_record(
                    text="proj-x registry query fact", backlog_slug="proj-x"
                )
            ],
        )
        results = vp.search_registry(
            self.registry_dir, ["registry", "query"], include_superseded=False
        )
        self.assertEqual(len(results), 1)
        self.assertIsNone(results[0]["backlog_slug"])

    def test_backlog_slug_includes_both_files_global_first(self) -> None:
        self.write_registry(None, [make_registry_record(text="global registry query fact")])
        self.write_registry(
            "proj-x",
            [
                make_registry_record(
                    text="proj-x registry query fact", backlog_slug="proj-x"
                )
            ],
        )
        results = vp.search_registry(
            self.registry_dir,
            ["registry", "query"],
            include_superseded=False,
            backlog_slug="proj-x",
        )
        self.assertEqual(len(results), 2)
        self.assertIsNone(results[0]["backlog_slug"])
        self.assertEqual(results[1]["backlog_slug"], "proj-x")

    def test_backlog_slug_global_is_not_a_duplicate_load(self) -> None:
        self.write_registry(None, [make_registry_record(text="global registry query fact")])
        results = vp.search_registry(
            self.registry_dir,
            ["registry", "query"],
            include_superseded=False,
            backlog_slug="_global",
        )
        self.assertEqual(len(results), 1)

    def test_excludes_superseded_by_default(self) -> None:
        self.write_registry(
            None,
            [
                make_registry_record(text="active registry query fact", status="active"),
                make_registry_record(
                    text="superseded registry query fact", status="superseded"
                ),
            ],
        )
        results = vp.search_registry(
            self.registry_dir, ["registry", "query"], include_superseded=False
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "active")

    def test_include_superseded(self) -> None:
        self.write_registry(
            None,
            [
                make_registry_record(text="active registry query fact", status="active"),
                make_registry_record(
                    text="superseded registry query fact", status="superseded"
                ),
            ],
        )
        results = vp.search_registry(
            self.registry_dir, ["registry", "query"], include_superseded=True
        )
        self.assertEqual(len(results), 2)

    def test_missing_backlog_file_returns_global_only(self) -> None:
        self.write_registry(None, [make_registry_record(text="global registry query fact")])
        results = vp.search_registry(
            self.registry_dir,
            ["registry", "query"],
            include_superseded=False,
            backlog_slug="nonexistent",
        )
        self.assertEqual(len(results), 1)

    def test_no_matches_returns_empty_list(self) -> None:
        self.write_registry(None, [make_registry_record(text="unrelated fact")])
        results = vp.search_registry(self.registry_dir, ["zzznomatch"], include_superseded=False)
        self.assertEqual(results, [])

    def test_search_does_not_see_unrelated_backlog_files(self) -> None:
        """Counterpart to the supersede-pass store-wide glob: search loads only
        _global.json plus the one named backlog file."""
        self.write_registry(
            "proj-secret",
            [
                make_registry_record(
                    text="vitables query fact from another project",
                    backlog_slug="proj-secret",
                )
            ],
        )
        results = vp.search_registry(
            self.registry_dir, ["vitables", "query"], include_superseded=False
        )
        self.assertEqual(results, [])

    def test_current_name_matches_former_spellings(self) -> None:
        self.write_registry(
            None,
            [
                make_registry_record(source_decision_id="dep", text="depart.py x"),
                make_registry_record(
                    source_decision_id="impl", text="dev_status_impl x"
                ),
                make_registry_record(
                    source_decision_id="gen", text="gen_second_opinion x"
                ),
                make_registry_record(
                    source_decision_id="rg", text="refresh-guidance x"
                ),
                make_registry_record(
                    source_decision_id="case",
                    text="x",
                    reasoning="Dev_Status note",
                ),
                make_registry_record(source_decision_id="nosep", text="devstatus x"),
                make_registry_record(
                    source_decision_id="vp", text="vitals_promotion.py x"
                ),
            ],
        )
        self.assertEqual(self.ids(["uninstall_state.py"]), ["dep"])
        self.assertEqual(self.ids(["work_tracker_impl"]), ["impl"])
        self.assertEqual(self.ids(["gen_adversarial_review"]), ["gen"])
        self.assertEqual(self.ids(["Guidance-Audit"]), ["rg"])
        self.assertEqual(self.ids(["decision_registry.py"]), ["vp"])
        self.assertEqual(self.ids(["Work_Tracker"]), ["impl", "case", "nosep"])

    def test_alias_match_still_requires_all_keywords(self) -> None:
        self.write_registry(
            None,
            [
                make_registry_record(source_decision_id="both", text="dev_status registry x"),
                make_registry_record(source_decision_id="only", text="dev_status x"),
                make_registry_record(source_decision_id="lit", text="work_tracker registry x"),
            ],
        )

        self.assertEqual(self.ids(["work_tracker"]), ["both", "only", "lit"])
        self.assertEqual(self.ids(["work_tracker", "registry"]), ["both", "lit"])
        self.assertEqual(self.ids(["work_tracker", "missing"]), [])

    def test_changelog_clean_break_renames_are_covered(self) -> None:
        changelog = (
            Path(__file__).resolve().parent.parent / "CHANGELOG.md"
        ).read_text(encoding="utf-8")
        pairs = []
        for line in changelog.splitlines():
            if "Clean-break rename" not in line:
                continue
            match = re.search(
                r"Clean-break rename \d+ \(`([^`]+)` → `([^`]+)`\)", line
            )
            if match is None:
                self.fail(line)
            pairs.append((match.group(1), match.group(2)))
        self.assertTrue(pairs)
        for old, new in pairs:
            self.write_registry(
                None,
                [make_registry_record(source_decision_id="old", text=f"{old}.py x")],
            )
            self.assertEqual(self.ids([f"{new}.py"]), ["old"], new)
        self.write_registry(
            None,
            [
                make_registry_record(source_decision_id="old", text="dev_status x"),
                make_registry_record(source_decision_id="cur", text="work_tracker x"),
            ],
        )
        self.assertEqual(self.ids(["work_tracker"]), ["old", "cur"])
        self.assertEqual(self.ids(["dev_status"]), ["old"])


class PrintSearchResultsTests(unittest.TestCase):
    def test_plain_text_zero_matches(self) -> None:
        buf = io.StringIO()
        vp.print_search_results([], as_json=False, file=buf)
        self.assertIn("no matching registry records", buf.getvalue())

    def test_json_zero_matches_prints_empty_list(self) -> None:
        buf = io.StringIO()
        vp.print_search_results([], as_json=True, file=buf)
        self.assertEqual(json.loads(buf.getvalue()), [])

    def test_plain_text_includes_backlog_slug_and_citation_fields(self) -> None:
        rec = make_registry_record(
            text="the fact", reasoning="the reasoning", backlog_slug="proj-x"
        )
        buf = io.StringIO()
        vp.print_search_results([rec], as_json=False, file=buf)
        out = buf.getvalue()
        self.assertIn("2026-09-09-some-session", out)
        self.assertIn("d1", out)
        self.assertIn("backlog_slug: proj-x", out)
        self.assertIn("the fact", out)
        self.assertIn("the reasoning", out)

    def test_plain_text_global_record_shown_as_global(self) -> None:
        rec = make_registry_record(backlog_slug=None)
        buf = io.StringIO()
        vp.print_search_results([rec], as_json=False, file=buf)
        self.assertIn("backlog_slug: global", buf.getvalue())

    def test_json_output_round_trips_records(self) -> None:
        rec = make_registry_record()
        buf = io.StringIO()
        vp.print_search_results([rec], as_json=True, file=buf)
        self.assertEqual(json.loads(buf.getvalue()), [rec])


# ── CLI adapter: session loading, strict-input guard, dispatch order ────────


@pytest.mark.allow_real_subprocess  # invokes the real decision_registry.py CLI end to end
class CliPassTests(TempDirTestCase):
    """Disk-level coverage of main(): sessions arrive through
    grill.scan_sessions(), and the strict-input guard is CLI-only behavior. The
    service functions above are tested as a library; these keep the adapter
    itself under real integration test."""

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parent.parent / "agent-scripts" / "decision_registry.py"),
                "--data-dir",
                str(self.data_dir),
                *args,
            ],
            capture_output=True,
            text=True,
        )

    def test_dry_run_then_apply_end_to_end(self) -> None:
        self.write_session(promoted())
        dry = self.run_cli()
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("DRY RUN", dry.stdout)
        self.assertIn("promoted this run:   1", dry.stdout)
        self.assertFalse(self.registry_dir.exists())

        applied = self.run_cli("--apply")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertIn("APPLIED", applied.stdout)
        self.assertTrue(self.registry_file(None).exists())

        second = self.run_cli("--apply")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("promoted this run:   0", second.stdout)

    def test_guard_refuses_unreadable_session_on_both_modes(self) -> None:
        """A corrupt session file must not be silently treated as a deleted one:
        the supersede pass would mark its records 'removed' and persist that."""
        self.write_session(promoted())
        (self.data_dir / "broken.json").write_text("{not json")
        for args in ((), ("--apply",)):
            result = self.run_cli(*args)
            self.assertEqual(result.returncode, 1, f"{args} should be refused")
            self.assertIn("could not be read", result.stderr)
            self.assertFalse(
                self.registry_dir.exists(), f"{args} must not create the store"
            )

    def test_guard_message_names_the_skipped_count(self) -> None:
        self.write_session(promoted())
        (self.data_dir / "broken.json").write_text("{not json")
        result = self.run_cli()
        self.assertIn("1 of 2", result.stderr)

    def test_guard_passes_once_the_corrupt_file_is_removed(self) -> None:
        self.write_session(promoted())
        broken = self.data_dir / "broken.json"
        broken.write_text("{not json")
        self.assertEqual(self.run_cli("--apply").returncode, 1)
        broken.unlink()
        result = self.run_cli("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.registry_file(None).exists())

    def test_non_session_json_list_does_not_block_apply_and_warns(self) -> None:
        self.write_session(promoted())
        probe = self.data_dir / "probe-results.json"
        probe.write_text('[{"probe": true}]')
        result = self.run_cli("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        records = json.loads(self.registry_file(None).read_text())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "active")
        self.assertEqual(records[0]["source_slug"], "s1")
        probe_lines = [line for line in result.stderr.splitlines() if str(probe) in line]
        self.assertEqual(len(probe_lines), 1)
        self.assertIn("non-session", probe_lines[0])

    def test_schema_version_only_object_does_not_block_apply(self) -> None:
        self.write_session(promoted())
        other = self.data_dir / "other-tool.json"
        other.write_text(json.dumps({"schema_version": 1, "rows": []}))
        result = self.run_cli("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        records = json.loads(self.registry_file(None).read_text())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["source_slug"], "s1")
        other_lines = [line for line in result.stderr.splitlines() if str(other) in line]
        self.assertEqual(len(other_lines), 1)
        self.assertIn("non-session", other_lines[0])

    def test_probe_only_store_supersedes_active_records(self) -> None:
        self.write_registry(
            None, [make_registry_record(source_slug="gone", source_decision_id="d1")]
        )
        probe = self.data_dir / "probe-results.json"
        probe.write_text('[{"probe": true}]')
        result = self.run_cli("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        records = json.loads(self.registry_file(None).read_text())
        self.assertEqual(records[0]["status"], "superseded")
        probe_lines = [line for line in result.stderr.splitlines() if str(probe) in line]
        self.assertEqual(len(probe_lines), 1)
        self.assertIn("non-session", probe_lines[0])

    def test_damaged_session_with_existing_registry_and_probe_still_refuses(self) -> None:
        self.write_session(promoted("victim", "v1"))
        self.write_session(promoted("keep", "k1"))
        setup = self.run_cli("--apply")
        self.assertEqual(setup.returncode, 0, setup.stderr)
        registry_bytes = self.registry_file(None).read_bytes()
        victim = self.data_dir / "victim.json"
        victim.write_text(victim.read_text()[: len(victim.read_text()) // 2])
        probe = self.data_dir / "probe-results.json"
        probe.write_text('[{"probe": true}]')
        for args in ((), ("--apply",)):
            result = self.run_cli(*args)
            self.assertEqual(result.returncode, 1, f"{args} should be refused")
            self.assertIn("1 of 2", result.stderr)
            probe_lines = [line for line in result.stderr.splitlines() if str(probe) in line]
            self.assertEqual(len(probe_lines), 1)
            self.assertIn("non-session", probe_lines[0])
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(self.registry_file(None).read_bytes(), registry_bytes)

    def test_help_description_matches_docstring_first_line(self) -> None:
        """The literal argparse description must stay identical to the docstring's
        first line -- it is the only thing keeping the two from drifting, since
        gen_interfaces.py can't resolve a derived expression."""
        env = {**os.environ, "COLUMNS": "200"}
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parent.parent / "agent-scripts" / "decision_registry.py"), "--help"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        first_line = vp.__doc__.strip().splitlines()[0]
        self.assertIn(first_line, result.stdout)
        # Flags / Service API sections stay out of user-facing help.
        self.assertNotIn("Service API", result.stdout)
        self.assertNotIn("classify(sessions, *, registry_dir)", result.stdout)

    def test_search_dispatches_before_session_load(self) -> None:
        """--search reads only the store; a broken session file must never block
        a cheap lookup."""
        self.write_registry(None, [make_registry_record(text="the registry query design")])
        self.write_session(promoted())
        (self.data_dir / "broken.json").write_text("{not json")
        result = self.run_cli("--search", "registry query")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("the registry query design", result.stdout)

    # rename-transition: remove after the clean-break renames
    MODES = (("--search", "x"), (), ("--apply",))

    def assert_refused(self, *needles: str) -> None:
        for args in self.MODES:
            result = self.run_cli(*args)
            self.assertEqual(result.returncode, 1, f"{args} should be refused")
            for needle in needles:
                self.assertIn(needle, result.stderr)
            self.assertNotIn("Traceback", result.stderr)

    def test_unmigrated_store_refuses_every_mode(self) -> None:
        old = self.data_dir / "vitals"
        old.mkdir()
        (old / "_global.json").write_text("[]")
        self.write_session(promoted())
        self.assert_refused("reason=legacy-store", str(old))
        self.assertFalse(os.path.lexists(self.registry_dir))
        self.assertEqual((old / "_global.json").read_text(), "[]")

    def test_both_stores_present_refuses_every_mode(self) -> None:
        (self.data_dir / "vitals").mkdir()
        self.write_registry(None, [])
        self.write_session(promoted())
        self.assert_refused(
            "reason=registry-path", str(self.data_dir / "vitals"), str(self.registry_dir)
        )
        self.assertEqual(self.registry_file(None).read_text(), "[]")

    def test_old_store_that_is_not_a_directory_refuses(self) -> None:
        (self.data_dir / "vitals").write_text("x")
        self.assert_refused("reason=registry-path", str(self.data_dir / "vitals"))
        self.assertFalse(os.path.lexists(self.registry_dir))

    def test_both_present_names_both_when_the_registry_is_a_dangling_link(self) -> None:
        (self.data_dir / "vitals").mkdir()
        self.registry_dir.symlink_to(self.tmpdir / "nowhere")
        self.assert_refused(
            "reason=registry-path", str(self.data_dir / "vitals"), str(self.registry_dir)
        )

    def test_uninspectable_data_dir_is_not_reported_as_both_present(self) -> None:
        not_a_dir = self.tmpdir / "plain-file"
        not_a_dir.write_text("x")
        self.data_dir = not_a_dir
        result = self.run_cli("--search", "x")
        self.assertEqual(result.returncode, 1)
        self.assertIn("could not inspect", result.stderr)
        self.assertNotIn("both", result.stderr)

    def test_dangling_link_at_the_registry_refuses(self) -> None:
        self.registry_dir.symlink_to(self.tmpdir / "nowhere")
        self.write_session(promoted())
        self.assert_refused("not a directory", str(self.registry_dir))

    def test_search_fails_nonzero_on_malformed_store(self) -> None:
        """Criterion 7: a malformed store makes --search exit nonzero with a
        one-line error and no traceback."""
        self.registry_dir.mkdir(parents=True)
        (self.registry_dir / "_global.json").write_text(json.dumps({"schema": 2}))
        result = self.run_cli("--search", "anything")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("registry schema", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_dry_run_fails_nonzero_on_malformed_store(self) -> None:
        """Criterion 7: a malformed store makes the dry run exit nonzero with a
        one-line error, store untouched."""
        self.write_session(promoted())
        self.registry_dir.mkdir(parents=True)
        (self.registry_dir / "_global.json").write_text(json.dumps({"schema": 2}))
        result = self.run_cli()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("registry schema", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(
            json.loads((self.registry_dir / "_global.json").read_text()), {"schema": 2}
        )

    def test_apply_fails_nonzero_and_writes_nothing_on_malformed_store(self) -> None:
        """Criterion 7: --apply on a malformed store exits nonzero, and writes
        nothing (bytes and mtime of every file unchanged)."""
        self.write_session(promoted())
        self.registry_dir.mkdir(parents=True)
        malformed = self.registry_dir / "_global.json"
        malformed.write_text(json.dumps({"schema": 2}))
        before_mtime = malformed.stat().st_mtime
        result = self.run_cli("--apply")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("registry schema", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        # only the original malformed file exists, unchanged
        self.assertEqual(sorted(p.name for p in self.registry_dir.iterdir()), ["_global.json"])
        self.assertEqual(json.loads(malformed.read_text()), {"schema": 2})
        self.assertEqual(malformed.stat().st_mtime, before_mtime)


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
