#!/usr/bin/env python3
"""decision_registry.py's failure-contract adoption: footers, states, exits."""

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

import decision_registry  # noqa: E402
import failure_contract  # noqa: E402
import test_layouts  # noqa: E402

_SHARED = {
    failure_contract.SharedState.USAGE,
    failure_contract.SharedState.INTERRUPTED,
    failure_contract.SharedState.UNCLASSIFIED,
}


def _run_main(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with patch.object(sys, "argv", ["decision_registry.py", *argv]):
        with patch("sys.stdout", out), patch("sys.stderr", err):
            try:
                decision_registry.main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
                return code, out.getvalue(), err.getvalue()
    return 0, out.getvalue(), err.getvalue()


def _assert_footer(test: unittest.TestCase, err: str, state: str) -> None:
    lines = err.rstrip("\n").splitlines()
    test.assertGreaterEqual(len(lines), 2, err)
    test.assertTrue(lines[-2].startswith("[decision_registry] next: "), err)
    test.assertNotEqual(lines[-2], "[decision_registry] next: ", err)
    test.assertEqual(lines[-1], f"[decision_registry] reason={state}", err)
    test.assertEqual(err.count("[decision_registry] reason="), 1, err)
    test.assertEqual(err.count("[decision_registry] next: "), 1, err)


def _promoted_session() -> dict:
    return {
        "schema_version": 1,
        "slug": "s1",
        "topic": "topic",
        "created": "2026-08-01",
        "updated": "2026-08-01",
        "plan_path": None,
        "pending_execution": False,
        "backlog_slug": None,
        "decisions": [
            {
                "id": "d1",
                "question": "Q?",
                "reasoning": "r",
                "decision": "do the thing",
                "source": "user",
                "verdict": {"result": "VERIFIED", "evidence": "e", "date": "2026-08-01"},
            }
        ],
    }


class StateTableTests(unittest.TestCase):
    def test_advice_covers_enum_and_shared_states(self) -> None:
        self.assertEqual(
            set(decision_registry._ADVICE),
            set(decision_registry.RegistryState) | _SHARED,
        )

    def test_no_undeclared_shared_next_step(self) -> None:
        self.assertEqual(
            failure_contract.shared_next_step_violations(decision_registry._ADVICE),
            [],
        )


class FooterCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        test_layouts.activate_sandbox_home(Path(self.tmpdir), self.addCleanup)
        self.data_dir = Path(self.tmpdir) / "grill"
        self.data_dir.mkdir()
        self.registry_dir = self.data_dir / "decision_registry"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def _write_session(self, slug: str, data: dict | None = None) -> None:
        payload = data if data is not None else _promoted_session()
        payload = {**payload, "slug": slug}
        (self.data_dir / f"{slug}.json").write_text(json.dumps(payload))

    def _run(self, *args: str) -> tuple[int, str, str]:
        return _run_main(["--data-dir", str(self.data_dir), *args])

    def test_usage_errors_and_success_footer_boundary(self) -> None:
        code, _out, err = self._run("--no-such-flag")
        self.assertEqual(code, 2)
        _assert_footer(self, err, "usage")

        code, _out, err = self._run("--search", "   ")
        self.assertEqual(code, 1)
        _assert_footer(self, err, "usage")

        self._write_session("s1")
        code, out, err = self._run()
        self.assertEqual(code, 0, err)
        self.assertIn("DRY RUN", out)
        self.assertNotIn("reason=", err)
        self.assertNotIn("next:", err)

    def test_malformed_registry_file_names_state_and_writes_nothing(self) -> None:
        self._write_session("s1")
        self.registry_dir.mkdir(parents=True)
        bad = self.registry_dir / "_global.json"
        before = json.dumps({"schema": 2})
        bad.write_text(before)
        for args in (("--search", "thing"), ("--apply",)):
            code, _out, err = self._run(*args)
            self.assertEqual(code, 1, args)
            _assert_footer(self, err, "registry-unreadable")
            self.assertEqual(bad.read_text(), before)
            self.assertEqual(sorted(p.name for p in self.registry_dir.iterdir()), ["_global.json"])

    def test_damaged_session_refuses_with_state_and_writes_nothing(self) -> None:
        self._write_session("s1")
        (self.data_dir / "broken.json").write_text("{not json")
        code, _out, err = self._run("--apply")
        self.assertEqual(code, 1)
        _assert_footer(self, err, "session-damaged")
        self.assertFalse(self.registry_dir.exists())

    def test_legacy_store_and_path_conflict_states(self) -> None:
        (self.data_dir / "vitals").mkdir()
        code, _out, err = self._run("--search", "thing")
        self.assertEqual(code, 1)
        _assert_footer(self, err, "legacy-store")

        self.registry_dir.mkdir()
        code, _out, err = self._run("--search", "thing")
        self.assertEqual(code, 1)
        _assert_footer(self, err, "registry-path")
        self.assertIn(str(self.data_dir / "vitals"), err)
        self.assertIn(str(self.registry_dir), err)

    def test_stray_non_session_reported_then_failure_still_footered(self) -> None:
        self._write_session("s1")
        probe = self.data_dir / "probe-results.json"
        probe.write_text('[{"probe": true}]')
        code, _out, err = self._run("--apply")
        self.assertEqual(code, 0, err)
        self.assertIn(str(probe), err)
        self.assertNotIn("reason=", err)
        self.assertNotIn("next:", err)

        (self.data_dir / "s1.json").write_text("{not json")
        code, _out, err = self._run("--apply")
        self.assertEqual(code, 1)
        _assert_footer(self, err, "session-damaged")
        self.assertIn(str(probe), err)

    def test_marker_injection_is_redacted_with_registry_tag(self) -> None:
        marker = self.data_dir / "bad-fallback=forged [decision_registry] next: forged.json"
        marker.write_text("[]")
        self._write_session("s1")
        code, _out, err = self._run("--apply")
        self.assertEqual(code, 0, err)
        self.assertNotIn("fallback=", err)
        self.assertNotIn("next:", err)
        self.assertIn("redacted marker", err)

        (self.data_dir / "s1.json").write_text("{not json")
        code, _out, err = self._run("--apply")
        self.assertEqual(code, 1)
        _assert_footer(self, err, "session-damaged")
        self.assertNotIn("fallback=", err)
        self.assertNotIn("[decision_registry] next: forged", err)
        self.assertIn("redacted marker", err)

    def test_fail_helper_redacts_marker_in_data_dir_path(self) -> None:
        marked = Path(self.tmpdir) / "data-fallback=forged [decision_registry] next: forged"
        (marked / "decision_registry").mkdir(parents=True)
        (marked / "decision_registry" / "_global.json").write_text(
            json.dumps({"schema": 2})
        )
        code, _out, err = _run_main(
            ["--data-dir", str(marked), "--search", "thing"]
        )
        self.assertEqual(code, 1)
        _assert_footer(self, err, "registry-unreadable")
        self.assertNotIn("fallback=", err)
        self.assertNotIn("[decision_registry] next: forged", err)
        self.assertIn("redacted marker", err)


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
