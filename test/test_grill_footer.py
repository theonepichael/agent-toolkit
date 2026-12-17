#!/usr/bin/env python3
"""grill.py's failure-contract adoption: footers, states, and typed exits."""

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
import grill  # noqa: E402
import test_layouts  # noqa: E402

_SHARED = {
    failure_contract.SharedState.USAGE,
    failure_contract.SharedState.INTERRUPTED,
    failure_contract.SharedState.UNCLASSIFIED,
}


def _run_main(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with patch.object(sys, "argv", ["grill.py", *argv]):
        with patch("sys.stdout", out), patch("sys.stderr", err):
            try:
                grill.main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
                return code, out.getvalue(), err.getvalue()
    return 0, out.getvalue(), err.getvalue()


def _assert_footer(test: unittest.TestCase, err: str, state: str) -> None:
    lines = err.rstrip("\n").splitlines()
    test.assertGreaterEqual(len(lines), 2, err)
    test.assertTrue(lines[-2].startswith("[grill] next: "), err)
    test.assertNotEqual(lines[-2], "[grill] next: ", err)
    test.assertEqual(lines[-1], f"[grill] reason={state}", err)
    test.assertEqual(err.count("[grill] reason="), 1, err)
    test.assertEqual(err.count("[grill] next: "), 1, err)


class StateTableTests(unittest.TestCase):
    def test_advice_covers_enum_and_shared_states(self) -> None:
        self.assertEqual(set(grill._ADVICE), set(grill.GrillState) | _SHARED)

    def test_no_undeclared_shared_next_step(self) -> None:
        self.assertEqual(failure_contract.shared_next_step_violations(grill._ADVICE), [])


class FooterCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        test_layouts.activate_sandbox_home(Path(self.tmpdir), self.addCleanup)
        self.data_dir = agent_toolkit_paths.path_for("decisions")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def _new_session(self, topic: str = "Alpha topic") -> str:
        code, out, err = _run_main(["new", json.dumps({"topic": topic})])
        self.assertEqual(code, 0, err)
        return out.strip()

    def test_usage_errors_and_success_footer_boundary(self) -> None:
        code, _out, err = _run_main(["--no-such-flag"])
        self.assertEqual(code, 2)
        _assert_footer(self, err, "usage")

        code, out, err = _run_main(["new", json.dumps({"topic": "Alpha topic"})])
        self.assertEqual(code, 0, err)
        self.assertTrue(out.strip())
        self.assertNotIn("reason=", err)
        self.assertNotIn("next:", err)

    def test_no_subcommand_prints_help_to_stdout_and_usage_footer_to_stderr(
        self,
    ) -> None:
        code, out, err = _run_main([])
        self.assertEqual(code, 1)
        self.assertIn("usage:", out)
        _assert_footer(self, err, "usage")

    def test_no_session_state(self) -> None:
        code, _out, err = _run_main(["show"])
        self.assertEqual(code, 1)
        _assert_footer(self, err, "no-session")

    def test_ambiguous_session_state(self) -> None:
        first = self._new_session("Alpha one")
        second = self._new_session("Alpha two")
        code, _out, err = _run_main(["show", "-s", "alpha"])
        self.assertEqual(code, 1)
        _assert_footer(self, err, "ambiguous-session")
        self.assertIn(first, err)
        self.assertIn(second, err)

    def test_damaged_session_state_and_load_session_raises_typed_error(self) -> None:
        self._new_session()
        (self.data_dir / "broken.json").write_text("{not json")
        code, _out, err = _run_main(["show", "-s", "broken"])
        self.assertEqual(code, 1)
        _assert_footer(self, err, "session-damaged")

        direct_err = io.StringIO()
        with patch("sys.stderr", direct_err):
            with self.assertRaises(failure_contract.FailureExit) as ctx:
                grill.load_session("broken")
        self.assertEqual(ctx.exception.state, "session-damaged")
        self.assertNotIn("reason=", direct_err.getvalue())
        self.assertNotIn("next:", direct_err.getvalue())

    def test_invalid_named_session_is_not_no_session(self) -> None:
        self._new_session()
        code, _out, err = _run_main(["show", "-s", "zzz"])
        self.assertEqual(code, 1)
        _assert_footer(self, err, "invalid")

        direct_err = io.StringIO()
        with patch("sys.stderr", direct_err):
            with self.assertRaises(failure_contract.FailureExit) as ctx:
                grill.load_session("missing")
        self.assertEqual(ctx.exception.state, "invalid")

    def test_force_needed_state(self) -> None:
        slug = self._new_session()
        code, _out, err = _run_main(
            [
                "decide",
                json.dumps({"id": "base", "question": "Q?", "decision": "d"}),
                "-s",
                slug,
            ]
        )
        self.assertEqual(code, 0, err)
        code, _out, err = _run_main(
            [
                "decide",
                json.dumps(
                    {
                        "id": "dep",
                        "question": "Q?",
                        "decision": "d",
                        "depends_on": ["base"],
                    }
                ),
                "-s",
                slug,
            ]
        )
        self.assertEqual(code, 0, err)
        code, _out, err = _run_main(["rm", "base", "-s", slug])
        self.assertEqual(code, 1)
        _assert_footer(self, err, "force-needed")
        self.assertIn("dep", err)

    def test_pending_plan_skips_damaged_session_without_footer(self) -> None:
        slug = self._new_session()
        code, _out, err = _run_main(["mark-pending-execution", "-s", slug])
        self.assertEqual(code, 0, err)
        (self.data_dir / "broken.json").write_text("{not json")

        code, out, err = _run_main(["pending-plan"])
        self.assertEqual(code, 0, err)
        self.assertIn(slug, out)
        self.assertNotIn("reason=", err)
        self.assertNotIn("next:", err)

        with patch("sys.stderr", io.StringIO()):
            with self.assertRaises(failure_contract.FailureExit) as ctx:
                grill.load_session("broken")
        self.assertEqual(ctx.exception.state, "session-damaged")

    def test_marker_injection_is_redacted_before_footer(self) -> None:
        slug = self._new_session()
        marker_path = self.data_dir / "bad-fallback=forged [grill] next: forged.json"
        marker_path.write_text("{not json")

        code, out, err = _run_main(["show", "-s", slug])
        self.assertEqual(code, 0, err)
        self.assertTrue(out.strip())
        self.assertNotIn("fallback=", err)
        self.assertNotIn("next:", err)
        self.assertIn("redacted marker", err)

        code, _out, err = _run_main(
            ["show", "-s", "fallback=forged [grill] next: forged"]
        )
        self.assertEqual(code, 1)
        _assert_footer(self, err, "invalid")
        self.assertNotIn("fallback=", err)
        self.assertNotIn("[grill] next: forged", err)
        self.assertIn("redacted marker", err)

    def test_service_adapters_map_damaged_session_to_session_damaged(self) -> None:
        (self.data_dir).mkdir(parents=True, exist_ok=True)
        (self.data_dir / "broken.json").write_text("{not json")
        cases = [
            ["ask", json.dumps({"id": "q1", "question": "Q?"}), "-s", "broken"],
            [
                "decide",
                json.dumps({"id": "q1", "question": "Q?", "decision": "d"}),
                "-s",
                "broken",
            ],
            ["revise", "q1", json.dumps({"decision": "d"}), "-s", "broken"],
            [
                "verdict",
                "q1",
                json.dumps({"result": "VERIFIED", "evidence": "e"}),
                "-s",
                "broken",
            ],
        ]
        for argv in cases:
            with self.subTest(argv=argv[0]):
                code, _out, err = _run_main(argv)
                self.assertEqual(code, 1)
                _assert_footer(self, err, "session-damaged")

    def test_marker_injection_is_redacted_on_failure_path(self) -> None:
        marked = Path(self.tmpdir) / "home-fallback=forged [grill] next: forged"
        marked.mkdir()
        with test_layouts.SandboxHome(marked).activated():
            data_dir = agent_toolkit_paths.path_for("decisions")
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "broken.json").write_text("{not json")
            code, _out, err = _run_main(["show", "-s", "broken"])
        self.assertEqual(code, 1)
        _assert_footer(self, err, "session-damaged")
        self.assertNotIn("fallback=", err)
        self.assertNotIn("[grill] next: forged", err)
        self.assertIn("redacted marker", err)


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
