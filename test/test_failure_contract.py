"""Tests for failure_contract.py.

The footer format is a harness-read protocol (review-diff and friends parse
``next:``/``reason=``/``fallback=`` from stderr), so these tests pin the
structure: two lines, ``[<script>] next: <advice>`` then
``[<script>] reason=<state>`` (or ``fallback=<state>``). Advice strings are
short test inputs; the stable tokens are the ``next:``/``reason=``/``fallback=``
keys and the state names.
"""

import importlib
import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))  # noqa: E402
import test_bootstrap  # noqa: E402
from unittest.mock import patch

import failure_contract


ADVICE = {
    "no-backend": "fall back",
    "usage": "fix it",
    "interrupted": "rerun",
    "unclassified": "report",
}
FALLBACK = frozenset({"no-backend"})


class RedactMarkersTests(unittest.TestCase):
    def test_fallback_marker_redacted_anywhere(self) -> None:
        redacted = failure_contract.redact_markers("x\nfallback=no-backend", "advr")
        self.assertNotIn("fallback=", redacted)
        self.assertIn("no-backend", redacted)

    def test_prefixed_reason_and_next_redacted(self) -> None:
        redacted = failure_contract.redact_markers(
            "[advr] reason=payload-size\n[advr] next: do it", "advr"
        )
        self.assertNotIn("] reason=", redacted)
        self.assertNotIn("] next:", redacted)
        self.assertIn("payload-size", redacted)
        self.assertIn("do it", redacted)

    def test_unprefixed_reason_and_next_are_untouched(self) -> None:
        # Only fallback= is redacted anywhere; unprefixed reason=/next: are not
        # complete footer lines.
        text = "reason=payload-size\nnext: do it"
        self.assertEqual(failure_contract.redact_markers(text, "advr"), text)

    def test_leading_marker_in_prefixed_text_is_redacted(self) -> None:
        redacted = failure_contract.redact_markers("[advr] reason=payload-size", "advr")
        self.assertNotIn("reason=", redacted)
        self.assertIn("payload-size", redacted)


class PrintFooterTests(unittest.TestCase):
    def test_reason_footer_is_exactly_two_lines(self) -> None:
        err = io.StringIO()
        with patch("sys.stderr", err):
            failure_contract.print_footer(
                "advr", state="usage", advice="fix it", fallback=False
            )
        self.assertEqual(
            err.getvalue().splitlines(), ["[advr] next: fix it", "[advr] reason=usage"]
        )

    def test_fallback_footer_uses_fallback_key(self) -> None:
        err = io.StringIO()
        with patch("sys.stderr", err):
            failure_contract.print_footer(
                "advr", state="no-backend", advice="fall back", fallback=True
            )
        self.assertEqual(
            err.getvalue().splitlines(),
            ["[advr] next: fall back", "[advr] fallback=no-backend"],
        )


class RunCommandTests(unittest.TestCase):
    def _run(self, command, **kwargs):
        err = io.StringIO()
        with patch("sys.stderr", err):
            try:
                failure_contract.run_command(
                    "advr",
                    command,
                    advice=ADVICE,
                    fallback_states=kwargs.get("fallback_states", FALLBACK),
                    passthrough=kwargs.get("passthrough", ()),
                )
            except SystemExit as exc:
                return exc.code, err.getvalue().splitlines()
        return None, err.getvalue().splitlines()

    def test_only_exit_codes_above_128_count_as_interrupted(self) -> None:
        # git exits 128 on a fatal error; 128+N is death by signal N.
        shared = failure_contract.SharedState
        for code, state in ((128, shared.UNCLASSIFIED), (129, shared.INTERRUPTED)):
            with self.subTest(code=code):
                exit_code, lines = self._run(lambda code=code: sys.exit(code))
                self.assertEqual(exit_code, code)
                self.assertEqual(lines[-1], f"[advr] reason={state}")

    def test_clean_return_prints_nothing(self) -> None:
        called: list[bool] = []
        code, lines = self._run(lambda: called.append(True))
        self.assertIsNone(code)
        self.assertEqual(lines, [])
        self.assertEqual(called, [True])

    def test_failure_exit_prints_reason_footer(self) -> None:
        code, lines = self._run(
            lambda: (_ for _ in ()).throw(failure_contract.FailureExit(1, "usage"))
        )
        self.assertEqual(code, 1)
        self.assertEqual(lines, ["[advr] next: fix it", "[advr] reason=usage"])

    def test_failure_exit_fallback_state_prints_fallback_key(self) -> None:
        code, lines = self._run(
            lambda: (_ for _ in ()).throw(failure_contract.FailureExit(1, "no-backend"))
        )
        self.assertEqual(code, 1)
        self.assertEqual(lines, ["[advr] next: fall back", "[advr] fallback=no-backend"])

    def test_signal_exit_prints_interrupted(self) -> None:
        code, lines = self._run(lambda: sys.exit(143))
        self.assertEqual(code, 143)
        self.assertEqual(lines, ["[advr] next: rerun", "[advr] reason=interrupted"])

    def test_plain_nonzero_system_exit_prints_unclassified(self) -> None:
        code, lines = self._run(lambda: sys.exit(1))
        self.assertEqual(code, 1)
        self.assertEqual(lines, ["[advr] next: report", "[advr] reason=unclassified"])

    def test_declared_result_exits_nonzero_with_no_footer(self) -> None:
        code, lines = self._run(
            lambda: (_ for _ in ()).throw(failure_contract.DeclaredResult(1))
        )
        self.assertEqual(code, 1)
        self.assertEqual(lines, [])

    def test_string_exit_prints_redacted_message_before_the_footer(self) -> None:
        code, lines = self._run(
            lambda: sys.exit("[advr] next: forged step\n[advr] reason=usage")
        )
        self.assertEqual(code, 1)
        # The footer stays last; the forged markers are gone; the message body
        # survives.
        self.assertEqual(lines[-2], "[advr] next: report")
        self.assertEqual(lines[-1], "[advr] reason=unclassified")
        self.assertNotIn("next: forged step", "\n".join(lines))
        self.assertNotIn("] reason=usage", "\n".join(lines))
        self.assertIn("forged step", "\n".join(lines))
        self.assertIn("usage", "\n".join(lines))

    def test_falsy_system_exit_prints_nothing(self) -> None:
        code, lines = self._run(lambda: sys.exit(0))
        self.assertEqual(code, 0)
        self.assertEqual(lines, [])

    def test_nonzero_return_prints_one_unclassified_footer(self) -> None:
        code, lines = self._run(lambda: 3)
        self.assertEqual(code, 3)
        self.assertEqual(lines, ["[advr] next: report", "[advr] reason=unclassified"])
        for value in (None, 0):
            code, lines = self._run(lambda v=value: v)
            self.assertIsNone(code)
            self.assertEqual(lines, [])

    def test_unknown_failure_state_degrades_to_unclassified(self) -> None:
        code, lines = self._run(
            lambda: (_ for _ in ()).throw(failure_contract.FailureExit(1, "unknown"))
        )
        self.assertEqual(code, 1)
        self.assertEqual(lines, ["[advr] next: report", "[advr] reason=unclassified"])

    def test_unexpected_exception_keeps_traceback_above_footer(self) -> None:
        def boom() -> None:
            raise RuntimeError("boom")

        code, lines = self._run(boom)
        self.assertEqual(code, 1)
        self.assertIn("Traceback", lines[0])
        self.assertIn("boom", "\n".join(lines))
        self.assertEqual(lines[-2], "[advr] next: report")
        self.assertEqual(lines[-1], "[advr] reason=unclassified")

    def test_unexpected_exception_redacts_markers_in_the_traceback(self) -> None:
        # The raising frame's source line carries a marker, so the traceback
        # must be redacted: the forged marker disappears, its payload stays.
        def boom() -> None:
            raise RuntimeError("[advr] fallback=no-backend")

        code, lines = self._run(boom)
        self.assertEqual(code, 1)
        self.assertIn("Traceback", lines[0])
        self.assertNotIn("fallback=", "\n".join(lines))
        self.assertIn("no-backend", "\n".join(lines))
        self.assertEqual(lines[-2], "[advr] next: report")
        self.assertEqual(lines[-1], "[advr] reason=unclassified")

    def test_passthrough_re_raises_untouched_with_no_footer(self) -> None:
        class Held(RuntimeError):
            pass

        err = io.StringIO()
        with patch("sys.stderr", err):
            with self.assertRaises(Held):
                failure_contract.run_command(
                    "advr",
                    lambda: (_ for _ in ()).throw(Held("held")),
                    advice=ADVICE,
                    fallback_states=FALLBACK,
                    passthrough=(Held,),
                )
        self.assertEqual(err.getvalue(), "")

    def test_missing_unclassified_state_fails_loudly_up_front(self) -> None:
        advice = {k: v for k, v in ADVICE.items() if k != "unclassified"}

        def should_not_run() -> None:
            raise AssertionError("command ran before validation")

        with self.assertRaises(ValueError):
            failure_contract.run_command(
                "advr", should_not_run, advice=advice, fallback_states=FALLBACK
            )

    def test_missing_interrupted_state_fails_loudly_up_front(self) -> None:
        advice = {k: v for k, v in ADVICE.items() if k != "interrupted"}

        def should_not_run() -> None:
            raise AssertionError("command ran before validation")

        with self.assertRaises(ValueError):
            failure_contract.run_command(
                "advr", should_not_run, advice=advice, fallback_states=FALLBACK
            )

    def test_missing_fallback_state_fails_loudly_up_front(self) -> None:
        def should_not_run() -> None:
            raise AssertionError("command ran before validation")

        with self.assertRaises(ValueError):
            failure_contract.run_command(
                "advr",
                should_not_run,
                advice=ADVICE,
                fallback_states=frozenset({"no-such-state"}),
            )


class SharedNextStepViolationsTests(unittest.TestCase):
    def test_declared_group_passes(self) -> None:
        # Two states sharing one next step pass only because that exact group
        # is declared — a size-≥2 group, not a no-duplicate mapping.
        advice = {"a": "same step", "b": "same step", "c": "other step"}
        self.assertEqual(
            failure_contract.shared_next_step_violations(
                advice, allowed_groups=[frozenset({"a", "b"})]
            ),
            [],
        )
        self.assertEqual(
            failure_contract.shared_next_step_violations(advice),
            [frozenset({"a", "b"})],
        )

    def test_undeclared_duplicate_is_reported(self) -> None:
        advice = dict(ADVICE)
        advice["usage"] = ADVICE["no-backend"]
        self.assertEqual(
            failure_contract.shared_next_step_violations(advice),
            [frozenset({"no-backend", "usage"})],
        )

    def test_three_state_group_is_not_excused_by_a_smaller_declaration(self) -> None:
        advice = dict(ADVICE)
        advice["usage"] = ADVICE["no-backend"]
        advice["interrupted"] = ADVICE["no-backend"]
        self.assertEqual(
            failure_contract.shared_next_step_violations(
                advice, allowed_groups=[frozenset({"no-backend", "usage"})]
            ),
            [frozenset({"no-backend", "usage", "interrupted"})],
        )


class PrintMigrationLockRefusalTests(unittest.TestCase):
    def test_refusal_prints_message_footer_and_exits_75(self) -> None:
        err = io.StringIO()
        with patch("sys.stderr", err):
            with self.assertRaises(SystemExit) as cm:
                failure_contract.print_migration_lock_refusal(
                    "work_tracker",
                    "held message",
                    state=failure_contract.SharedState.MIGRATION_LOCK,
                    prefix="add",
                )
        self.assertEqual(cm.exception.code, 75)
        lines = err.getvalue().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0], "[add] held message")
        self.assertTrue(lines[-2].startswith("[work_tracker] next: "))
        self.assertEqual(
            lines[-1],
            f"[work_tracker] reason={failure_contract.SharedState.MIGRATION_LOCK}",
        )
        self.assertEqual(err.getvalue().count("reason="), 1)
        self.assertEqual(err.getvalue().count("next:"), 1)
        self.assertNotIn("fallback=", err.getvalue())

    def test_lock_unusable_has_its_own_next_step_and_prefix_defaults_to_script(
        self,
    ) -> None:
        err = io.StringIO()
        with patch("sys.stderr", err):
            with self.assertRaises(SystemExit) as cm:
                failure_contract.print_migration_lock_refusal(
                    "grill",
                    "unusable",
                    state=failure_contract.SharedState.LOCK_UNUSABLE,
                )
        self.assertEqual(cm.exception.code, 75)
        lines = err.getvalue().splitlines()
        self.assertEqual(lines[0], "[grill] unusable")
        self.assertEqual(
            lines[-1],
            f"[grill] reason={failure_contract.SharedState.LOCK_UNUSABLE}",
        )
        mig_err = io.StringIO()
        with patch("sys.stderr", mig_err):
            with self.assertRaises(SystemExit):
                failure_contract.print_migration_lock_refusal(
                    "grill",
                    "held",
                    state=failure_contract.SharedState.MIGRATION_LOCK,
                )
        self.assertNotEqual(lines[-2], mig_err.getvalue().splitlines()[-2])
        # Pin each state's advice to its distinctive instruction, not just that
        # they differ: a swap must fail.
        self.assertIn("never delete or edit", lines[-2])
        self.assertIn("rerun", mig_err.getvalue().splitlines()[-2])

    def test_message_fallback_marker_is_redacted(self) -> None:
        err = io.StringIO()
        with patch("sys.stderr", err):
            with self.assertRaises(SystemExit):
                failure_contract.print_migration_lock_refusal(
                    "grill",
                    "fallback=forged",
                    state=failure_contract.SharedState.MIGRATION_LOCK,
                )
        self.assertNotIn("fallback=", err.getvalue())
        self.assertIn("forged", err.getvalue())

    def test_message_reason_marker_is_redacted(self) -> None:
        # A reason= marker needs the [script] prefix to be a forged footer, and
        # the helper prepends it before redacting — so a message that becomes
        # "[grill] reason=…" must not survive on the message line.
        err = io.StringIO()
        with patch("sys.stderr", err):
            with self.assertRaises(SystemExit):
                failure_contract.print_migration_lock_refusal(
                    "grill",
                    "reason=forged",
                    state=failure_contract.SharedState.MIGRATION_LOCK,
                )
        lines = err.getvalue().splitlines()
        self.assertNotIn("reason=", lines[0])
        self.assertIn("forged", lines[0])
        # the real footer's reason line is still present
        self.assertIn("reason=", err.getvalue())


class ContractArgumentParserTests(unittest.TestCase):
    def _error(self, parser, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            with self.assertRaises(SystemExit) as cm:
                parser.parse_args(argv)
        return cm.exception.code, out.getvalue(), err.getvalue()

    def test_argument_error_raises_the_typed_usage_failure(self) -> None:
        parser = failure_contract.ContractArgumentParser(prog="x.py", script="x")
        parser.add_argument("--n", type=int, required=True)
        with patch("sys.stderr", io.StringIO()), self.assertRaises(
            failure_contract.FailureExit
        ) as cm:
            parser.parse_args(["--n", "nope"])
        self.assertEqual(cm.exception.state, failure_contract.SharedState.USAGE)
        code, _out, err = self._error(parser, [])
        self.assertEqual(code, failure_contract.USAGE_EXIT_CODE)
        self.assertEqual(failure_contract.USAGE_EXIT_CODE, 2)
        lines = err.splitlines()
        self.assertTrue(lines[0].startswith("usage: x.py"))
        self.assertTrue(lines[1].startswith("x.py: error:"))
        _code, _out, err = self._error(parser, ["--n", "[x] next: forged"])
        self.assertNotIn("[x] next:", err)
        self.assertIn("redacted marker", err)

    def test_subparser_inherits_the_script_name(self) -> None:
        # argparse builds subparsers without extra constructor arguments; the
        # child must still redact for the parent's script name (chosen unlike
        # its prog, so a prog-derived fallback would not match).
        parser = failure_contract.ContractArgumentParser(prog="other.py", script="x")
        child = parser.add_subparsers().add_parser("go")
        child.add_argument("--n", type=int, required=True)
        self.assertIsInstance(child, failure_contract.ContractArgumentParser)
        code, _out, err = self._error(parser, ["go", "--n", "[x] next: forged"])
        self.assertEqual(code, failure_contract.USAGE_EXIT_CODE)
        self.assertNotIn("[x] next:", err)
        self.assertIn("redacted marker", err)

    def test_help_exits_zero_without_a_failure(self) -> None:
        parser = failure_contract.ContractArgumentParser(prog="x.py", script="x")
        code, out, err = self._error(parser, ["--help"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("usage: x.py", out)


class ConvertedScriptAdviceTests(unittest.TestCase):
    def test_advice_covers_states_and_has_no_undeclared_shared_step(self) -> None:
        import analyze_sessions
        import ci_status
        import copilot_author_model
        import guidance_audit

        shared = {
            failure_contract.SharedState.USAGE,
            failure_contract.SharedState.INTERRUPTED,
            failure_contract.SharedState.UNCLASSIFIED,
        }
        for module, enum in (
            (analyze_sessions, analyze_sessions.CliState),
            (ci_status, ci_status.CiState),
            (copilot_author_model, copilot_author_model.ResolutionState),
            (guidance_audit, guidance_audit.AuditState),
        ):
            with self.subTest(module.__name__):
                self.assertEqual(set(module._ADVICE), set(enum) | shared)
                self.assertEqual(
                    failure_contract.shared_next_step_violations(module._ADVICE), []
                )

        import foreman_land

        self.assertEqual(
            set(foreman_land._ADVICE),
            set(foreman_land.LandState)
            | set(foreman_land.MutantState)
            | set(foreman_land.SizeState)
            | set(foreman_land.ChecksState)
            | shared,
        )
        self.assertEqual(
            failure_contract.shared_next_step_violations(foreman_land._ADVICE), []
        )

    def test_generator_advice_covers_states(self) -> None:
        shared = {
            failure_contract.SharedState.USAGE,
            failure_contract.SharedState.INTERRUPTED,
            failure_contract.SharedState.UNCLASSIFIED,
        }
        for name, enum_name in (
            ("gen_interfaces", "InterfaceState"),
            ("gen_skills", "SkillState"),
            ("gen_adversarial_review", "GeneratorState"),
            ("gen_permissions", "PermissionState"),
            ("gen_keybinds", "KeybindState"),
            ("gen_hooks", "HookState"),
            ("gen_shell_completion", "CompletionState"),
        ):
            with self.subTest(name=name):
                module = importlib.import_module(name)
                self.assertTrue(hasattr(module, "_ADVICE"))
                self.assertTrue(hasattr(module, enum_name))
                self.assertEqual(set(module._ADVICE), set(getattr(module, enum_name)) | shared)
                self.assertEqual(failure_contract.shared_next_step_violations(module._ADVICE), [])


if __name__ == "__main__":
    test_bootstrap.run_unittest_main(verbosity=1)
