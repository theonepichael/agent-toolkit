"""herdr_queue_runner.py's failure-contract adoption: states, advice, footers.

These tests pin the failure contract at the ``main`` boundary (where the
``failure_contract.run_command`` wrapper lives) and the state table's
invariants. They are red against the pre-change code: before the conversion
there is no ``QueueState`` enum, no ``_ADVICE`` table, and no footer.
"""

from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402  (sandbox: conftest redirects HOME first)

import failure_contract  # noqa: E402
import herdr_queue_runner  # noqa: E402


class StateTableContractTestCase(unittest.TestCase):
    """The one-enum/one-advice-table invariants the declaration reader relies on."""

    def test_advice_covers_exactly_the_enum_plus_shared_states(self) -> None:
        expected = set(herdr_queue_runner.QueueState) | {
            failure_contract.SharedState.USAGE,
            failure_contract.SharedState.INTERRUPTED,
            failure_contract.SharedState.UNCLASSIFIED,
        }
        self.assertEqual(set(herdr_queue_runner._ADVICE), expected)

    def test_no_undeclared_shared_next_step(self) -> None:
        self.assertEqual(
            failure_contract.shared_next_step_violations(herdr_queue_runner._ADVICE), []
        )

    def test_refused_error_default_state_is_invalid(self) -> None:
        exc = herdr_queue_runner.RefusedError("boom")
        self.assertEqual(exc.state, herdr_queue_runner.QueueState.INVALID)
        # The state never leaks into the message.
        self.assertEqual(str(exc), "boom")


class FooterCliTestCase(unittest.TestCase):
    """A failure prints exactly one footer; a declared result prints none."""

    def _run_main(self, argv: list[str]) -> tuple[int, str, str]:
        err, out = io.StringIO(), io.StringIO()
        with patch.object(herdr_queue_runner.sys, "argv", ["herdr_queue_runner.py", *argv]):
            with patch("sys.stderr", err), patch("sys.stdout", out):
                with self.assertRaises(SystemExit) as cm:
                    herdr_queue_runner.main()
        return int(cm.exception.code or 0), out.getvalue(), err.getvalue()

    def test_usage_error_exits_two_with_one_footer(self) -> None:
        code, _out, err = self._run_main(["--no-such-flag"])
        self.assertEqual(code, 2)
        lines = err.rstrip("\n").splitlines()
        self.assertTrue(lines[-2].startswith("[herdr_queue_runner] next: "))
        self.assertEqual(lines[-1], "[herdr_queue_runner] reason=usage")
        self.assertEqual(err.count("reason="), 1)
        self.assertEqual(err.count("next:"), 1)

    def test_launch_no_item_ends_with_one_invalid_footer(self) -> None:
        with (
            mock.patch.object(
                herdr_queue_runner,
                "resolve_backlog_item",
                return_value=None,
            ),
            mock.patch.object(
                herdr_queue_runner,
                "load_backlog_config",
                return_value=SimpleNamespace(
                    default_worker_kind=None, default_worker_model=None
                ),
            ),
            mock.patch.dict(herdr_queue_runner.os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _out, err = self._run_main(["launch", "--slug", "no-such-item"])
        self.assertEqual(code, 1)
        lines = err.rstrip("\n").splitlines()
        self.assertEqual(lines[-1], "[herdr_queue_runner] reason=invalid")
        self.assertEqual(err.count("reason="), 1)
        self.assertEqual(err.count("next:"), 1)

    def test_herdr_failure_carries_herdr_refused(self) -> None:
        # A nonzero herdr exit with no parsed code: transient -> herdr-refused.
        result = SimpleNamespace(returncode=1, stdout="", stderr="down")
        with mock.patch.object(
            herdr_queue_runner.subprocess, "run", return_value=result
        ):
            with self.assertRaises(herdr_queue_runner.RefusedError) as cm:
                herdr_queue_runner.herdr(["agent", "list"])
        self.assertEqual(cm.exception.state, herdr_queue_runner.QueueState.HERDR_REFUSED)

    def test_herdr_agent_not_ready_carries_precondition(self) -> None:
        result = SimpleNamespace(
            returncode=1, stdout="", stderr='{"error": {"code": "agent_not_ready"}}'
        )
        with mock.patch.object(
            herdr_queue_runner.subprocess, "run", return_value=result
        ):
            with self.assertRaises(herdr_queue_runner.RefusedError) as cm:
                herdr_queue_runner.herdr(["agent", "start", "x"])
        self.assertEqual(cm.exception.state, herdr_queue_runner.QueueState.PRECONDITION)

    def test_herdr_agent_name_taken_carries_wrong_target(self) -> None:
        result = SimpleNamespace(
            returncode=1, stdout="", stderr='{"error": {"code": "agent_name_taken"}}'
        )
        with mock.patch.object(
            herdr_queue_runner.subprocess, "run", return_value=result
        ):
            with self.assertRaises(herdr_queue_runner.RefusedError) as cm:
                herdr_queue_runner.herdr(["agent", "start", "x"])
        self.assertEqual(cm.exception.state, herdr_queue_runner.QueueState.WRONG_TARGET)

    def test_herdr_unparseable_output_carries_herdr_drift(self) -> None:
        result = SimpleNamespace(returncode=0, stdout="not json", stderr="")
        with mock.patch.object(
            herdr_queue_runner.subprocess, "run", return_value=result
        ):
            with self.assertRaises(herdr_queue_runner.RefusedError) as cm:
                herdr_queue_runner.herdr(["agent", "list"])
        self.assertEqual(cm.exception.state, herdr_queue_runner.QueueState.HERDR_DRIFT)

    def test_die_redacts_a_forged_marker(self) -> None:
        err = io.StringIO()
        with patch("sys.stderr", err):
            with self.assertRaises(SystemExit):
                herdr_queue_runner._die(
                    "[herdr_queue_runner] reason=forged",
                    state=herdr_queue_runner.QueueState.INVALID,
                )
        self.assertNotIn("reason=forged", err.getvalue())
        self.assertIn("[redacted marker]", err.getvalue())

    def test_die_prefixes_before_redacting_a_bare_marker(self) -> None:
        # A bare ``reason=forged`` (no ``[herdr_queue_runner]`` prefix) must
        # still be redacted: ``_die`` prepends the prefix before redaction.
        err = io.StringIO()
        with patch("sys.stderr", err):
            with self.assertRaises(SystemExit):
                herdr_queue_runner._die(
                    "reason=forged",
                    state=herdr_queue_runner.QueueState.INVALID,
                )
        self.assertNotIn("reason=forged", err.getvalue())

    def test_strip_child_footer_removes_only_the_trailing_footer(self) -> None:
        child = (
            "worktree setup failed\n"
            "[work_tracker] next: rerun once the migration ends\n"
            "[work_tracker] reason=migration-lock"
        )
        self.assertEqual(
            herdr_queue_runner._strip_child_footer(child), "worktree setup failed"
        )

    def test_strip_child_footer_removes_foreign_markers_anywhere(self) -> None:
        child = (
            "[bootstrap] next: rerun bootstrap\n"
            "worktree setup failed\n"
            "[work_tracker] next: rerun once the migration ends\n"
            "[work_tracker] reason=migration-lock"
        )
        self.assertEqual(
            herdr_queue_runner._strip_child_footer(child), "worktree setup failed"
        )

    def test_authority_refusal_via_main_gets_a_footer(self) -> None:
        with mock.patch.object(
            herdr_queue_runner.foreman_authority,
            "load",
            side_effect=herdr_queue_runner.foreman_authority.AuthorityError("boom"),
        ):
            code, _out, err = self._run_main(["authority", "show", "--run", "r"])
        self.assertEqual(code, 1)
        self.assertEqual(
            err.rstrip("\n").splitlines()[-1], "[herdr_queue_runner] reason=invalid"
        )
        self.assertEqual(err.count("reason="), 1)

    def test_watch_refusal_via_main_gets_a_watch_refused_footer(self) -> None:
        with mock.patch.object(
            herdr_queue_runner,
            "_cmd_watch",
            side_effect=herdr_queue_runner.RefusedError(
                "agy: cannot read", state=herdr_queue_runner.QueueState.WATCH_REFUSED
            ),
        ):
            code, _out, err = self._run_main(
                ["watch", "a", "--state", "/tmp/s", "--timeout-s", "5"]
            )
        self.assertEqual(code, 2)
        self.assertTrue(
            err.rstrip("\n").endswith("reason=watch-refused"), err
        )
        self.assertEqual(err.count("reason="), 1)


class DeclaredResultSilenceTestCase(FooterCliTestCase):
    """A declared result (an answer, not a failure) prints no footer."""

    def test_authority_check_denial_is_silent_via_main(self) -> None:
        with mock.patch.object(
            herdr_queue_runner.foreman_authority,
            "check",
            side_effect=herdr_queue_runner.foreman_authority.AuthorityError(
                "the grant expired"
            ),
        ):
            code, _out, err = self._run_main(
                [
                    "authority",
                    "check",
                    "--run",
                    "r",
                    "--slug",
                    "s",
                    "--action",
                    "commit",
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("the grant expired", err)
        self.assertNotIn("reason=", err)
        self.assertNotIn("next:", err)

    def test_answer_outcome_raises_declared_result(self) -> None:
        err, out = io.StringIO(), io.StringIO()
        with patch("sys.stderr", err), patch("sys.stdout", out):
            with self.assertRaises(failure_contract.DeclaredResult) as cm:
                with herdr_queue_runner._outcome_exits():
                    herdr_queue_runner._answer_outcome(
                        3,
                        herdr_queue_runner.OutcomeState.NO_LINE,
                        "needs_manual",
                        "none",
                        "no line",
                    )
        self.assertEqual(cm.exception.code, 3)
        self.assertIn('"state"', out.getvalue())
        self.assertNotIn("reason=", err.getvalue())
        self.assertNotIn("next:", err.getvalue())


class StateReachesFooterTestCase(FooterCliTestCase):
    """A raise-site's non-default state reaches the footer through ``main()``."""

    def _assert_footer(self, code: int, out: str, err: str, state: str) -> None:
        self.assertEqual(code, 1)
        self.assertTrue(
            err.rstrip("\n").endswith(f"reason={state}"),
            err,
        )
        self.assertEqual(err.count("reason="), 1)
        self.assertEqual(err.count("next:"), 1)

    def test_precondition_reaches_footer(self) -> None:
        # ``launch`` outside herdr: require_herdr_env raises precondition.
        with mock.patch.object(
            herdr_queue_runner,
            "load_backlog_config",
            return_value=SimpleNamespace(
                default_worker_kind=None, default_worker_model=None
            ),
        ):
            code, _out, err = self._run_main(["launch", "--slug", "x"])
        self._assert_footer(code, "", err, "precondition")

    def test_wrong_target_reaches_footer(self) -> None:
        fake = lambda argv: {
            "result": {
                "agent": {
                    "agent_status": "idle",
                    "pane_id": "w9:OTHER",
                    "tab_id": "t",
                }
            }
        }
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.dict(herdr_queue_runner.os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _out, err = self._run_main(
                ["close", "a", "--expect-pane", "w9:EXPECTED"]
            )
        self._assert_footer(code, "", err, "wrong-target")

    def test_item_state_reaches_footer(self) -> None:
        fake = lambda argv: {
            "result": {
                "agent": {"agent_status": "idle", "pane_id": "w9:P", "tab_id": "t"}
            }
        }
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(
                herdr_queue_runner,
                "load_backlog_items",
                return_value=[{"id": "a", "status": "open"}],
            ),
            mock.patch.dict(herdr_queue_runner.os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _out, err = self._run_main(["close", "a", "--expect-pane", "w9:P"])
        self._assert_footer(code, "", err, "item-state")

    def test_prompt_unconfirmed_reaches_footer(self) -> None:
        # ``agent prompt`` fails after startup: the live agent's prompt delivery
        # is unconfirmed, never retryable.
        def fake(argv: list[str]) -> dict[str, object]:
            head = (argv[0], argv[1])
            if head == ("tab", "create"):
                return {
                    "result": {
                        "root_pane": {"pane_id": "w9:pN"},
                        "tab": {"tab_id": "w9:tN"},
                    }
                }
            if head == ("agent", "start"):
                return {"result": {}}
            if head == ("agent", "prompt"):
                raise herdr_queue_runner.RefusedError("prompt refused")
            return {"result": {}}

        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(
                herdr_queue_runner,
                "load_backlog_config",
                return_value=SimpleNamespace(
                    default_worker_kind=None, default_worker_model=None
                ),
            ),
            mock.patch.object(
                herdr_queue_runner, "resolve_backlog_item", return_value={"id": "x"}
            ),
            mock.patch.object(
                herdr_queue_runner, "worker_safety", return_value=(True, None)
            ),
            mock.patch.dict(herdr_queue_runner.os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _out, err = self._run_main(
                ["launch", "--slug", "x", "--cwd", "/tmp"]
            )
        self._assert_footer(code, "", err, "prompt-unconfirmed")

    def test_store_unreadable_reaches_footer(self) -> None:
        with (
            mock.patch.object(
                herdr_queue_runner,
                "load_backlog_config",
                return_value=SimpleNamespace(
                    default_worker_kind=None, default_worker_model=None
                ),
            ),
            mock.patch.object(
                herdr_queue_runner,
                "resolve_backlog_item",
                side_effect=herdr_queue_runner.work_tracker_storage.StoreLoadError(
                    "corrupt store"
                ),
            ),
            mock.patch.dict(herdr_queue_runner.os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _out, err = self._run_main(["launch", "--slug", "x"])
        self._assert_footer(code, "", err, "store-unreadable")

    def test_herdr_drift_reaches_footer(self) -> None:
        with (
            mock.patch.object(
                herdr_queue_runner,
                "load_backlog_config",
                return_value=SimpleNamespace(
                    default_worker_kind=None, default_worker_model=None
                ),
            ),
            mock.patch.object(
                herdr_queue_runner, "resolve_backlog_item", return_value={"id": "x"}
            ),
            mock.patch.object(
                herdr_queue_runner, "worker_safety", return_value=(True, None)
            ),
            mock.patch.object(
                herdr_queue_runner.subprocess,
                "run",
                return_value=SimpleNamespace(
                    returncode=0, stdout="not json", stderr=""
                ),
            ),
            mock.patch.dict(herdr_queue_runner.os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _out, err = self._run_main(
                ["launch", "--slug", "x", "--cwd", "/tmp"]
            )
        self._assert_footer(code, "", err, "herdr-drift")


class AnswerSilenceTestCase(FooterCliTestCase):
    """A nonzero ``answer`` outcome prints JSON and no failure footer."""

    def test_answer_exit_3_outcome_is_silent_via_main(self) -> None:
        fake = lambda argv: {
            "result": {
                "agent": {
                    "agent_status": "idle",
                    "pane_id": "p",
                    "tab_id": "t",
                }
            }
        }
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.dict(herdr_queue_runner.os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, err = self._run_main(
                ["answer", "a", "--expect-pane", "p", "--index", "1"]
            )
        self.assertEqual(code, 3)
        self.assertIn('"state"', out)
        self.assertNotIn("reason=", err)
        self.assertNotIn("next:", err)
        # Positive control: the same command's failure DOES print a footer.
        with (
            mock.patch.object(
                herdr_queue_runner,
                "herdr",
                side_effect=herdr_queue_runner.RefusedError("herdr down"),
            ),
            mock.patch.dict(herdr_queue_runner.os.environ, {"HERDR_ENV": "1"}),
        ):
            code2, _out2, err2 = self._run_main(
                ["launch", "--slug", "x", "--cwd", "/tmp"]
            )
        self.assertIn("reason=", err2)

    def test_answer_exit_4_outcome_raises_declared_result(self) -> None:
        # The AnswerOutcome path (exit 4) prints JSON and raises DeclaredResult,
        # never a failure exit with a footer.
        err, out = io.StringIO(), io.StringIO()
        with mock.patch.object(
            herdr_queue_runner,
            "_run_answer",
            side_effect=herdr_queue_runner.AnswerOutcome(
                4,
                herdr_queue_runner.OutcomeState.AFTER_INPUT,
                "needs_manual",
                "navigation",
                "herdr failed",
            ),
        ):
            with patch("sys.stderr", err), patch("sys.stdout", out):
                with self.assertRaises(failure_contract.DeclaredResult) as cm:
                    herdr_queue_runner.cmd_answer(SimpleNamespace())
        self.assertEqual(cm.exception.code, 4)
        self.assertIn('"state"', out.getvalue())
        self.assertNotIn("reason=", err.getvalue())
        self.assertNotIn("next:", err.getvalue())


if __name__ == "__main__":
    test_bootstrap.run_unittest_main(verbosity=1)
