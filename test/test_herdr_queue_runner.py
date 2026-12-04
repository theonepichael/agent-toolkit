#!/usr/bin/env python3
"""Tests for herdr_queue_runner.py. Run with: python3 test_herdr_queue_runner.py

The script's source of truth is this repo (the origin repo's copy was retired in the
cutover; the live ~/.agent-toolkit/scripts symlink points here). Everything is
tested in process: herdr is faked at the module's herdr() boundary, and
worktree setup subprocesses are mocked. Nothing here reaches the real herdr
socket or mutates a real worktree, so the conftest sandbox needs no marking.

Covered: the CLI contract (help, usage errors), the launch-path failure
cleanup, and the `restart` subcommand's whole decision tree --
HERDR_ENV/prefix refusals, resolution-before-close ordering,
close-exactly-one-by-label, the deregistration poll, zero-match/multi-match
handling, runId discovery (explicit wins; persisted `prefix` field first,
legacy slug-scan fallback; refusal rather than a fresh launch), and
prompt-contract exact-match.
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402
import herdr_queue_runner
from pytest_shim import pytest  # noqa: E402


class FakeHerdr:
    """Stands in for the herdr binary: records argv, answers canned JSON."""

    def __init__(
        self,
        tabs: list[dict[str, str]] | None = None,
        agents: list[dict[str, str]] | None = None,
        agent_list_script: list[list[dict[str, str]]] | None = None,
        pane_text: str | None = None,
        pane_read_script: list[str] | None = None,
    ) -> None:
        self.tabs = list(tabs or [])
        self.agents = list(agents or [])
        # Consumed in order by `agent list` before falling back to self.agents.
        self.agent_list_script = list(agent_list_script or [])
        self.pane_text = pane_text
        self.pane_read_script = (
            list(pane_read_script) if pane_read_script is not None else None
        )
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> dict[str, object]:
        self.calls.append(list(argv))
        head = (argv[0], argv[1])
        if head == ("tab", "list"):
            return {"result": {"tabs": list(self.tabs)}}
        if head == ("tab", "close"):
            tab_id = argv[2]
            self.tabs = [t for t in self.tabs if t["tab_id"] != tab_id]
            return {"result": {}}
        if head == ("agent", "list"):
            if self.agent_list_script:
                return {"result": {"agents": self.agent_list_script.pop(0)}}
            return {"result": {"agents": list(self.agents)}}
        if head == ("tab", "create"):
            return {
                "result": {
                    "root_pane": {"pane_id": "w9:pN"},
                    "tab": {"tab_id": "w9:tN"},
                }
            }
        if head in (("agent", "start"), ("agent", "prompt")):
            if head == ("agent", "start"):
                self.agents = [*self.agents, {"name": argv[2]}]
            return {"result": {}}
        if head == ("pane", "read"):
            if self.pane_read_script is not None:
                if self.pane_read_script:
                    return {"result": {"text": self.pane_read_script.pop(0)}}
                return {"result": {"text": ""}}
            if self.pane_text is not None:
                return {"result": {"text": self.pane_text}}
            prompts = [c[3] for c in self.named("agent", "prompt") if len(c) > 3]
            return {"result": {"text": "\n".join(prompts)}}
        return {"result": {}}

    def named(self, command: str, subcommand: str) -> list[list[str]]:
        return [c for c in self.calls if c[0] == command and c[1] == subcommand]


def write_state(
    state_dir: Path, name: str, body: str, mtime_offset_s: float = 0.0
) -> Path:
    path = state_dir / name
    path.write_text(body)
    if mtime_offset_s:
        # Fixed epoch anchor instead of `time.time()`: discovery sorts state
        # files by st_mtime (newest first), so only the *relative* offset
        # matters (-100s older than -5s older than a freshly-written file).
        stamp = _FIXED_MTIME_EPOCH + mtime_offset_s
        os.utime(path, (stamp, stamp))
    return path


_FIXED_MTIME_EPOCH = 1_000_000_000.0  # 2001-09-09; a stable past anchor


def make_fake_herdr(
    *,
    start_error: str | None = None,
    start_code: str | None = None,
    start_error_script: list[tuple[str, str | None] | None] | None = None,
    agent_list_script: list[list[dict[str, str]]] | None = None,
    prompt_error: str | None = None,
    close_error: str | None = None,
) -> tuple[Callable[[list[str]], dict[str, object]], list[list[str]]]:
    """Replace herdr_queue_runner.herdr with a scripted fake.

    Returns (fake, argvs): ``fake`` answers ``tab create`` with a fresh
    ``w:t<n>``/``w:p<n>`` pair each call (so a caller retrying gets a
    distinguishable tab per attempt), ``agent list`` from
    ``agent_list_script`` (consumed in order, empty list once exhausted),
    and ``agent start`` / ``agent prompt`` / ``tab close`` from the given
    error strings (None = success). ``start_error_script``, if given, is
    consumed in order for successive ``agent start`` calls (``None`` entry
    = success that attempt, ``(message, code)`` = a raised
    ``RefusedError``); once exhausted, further calls succeed. Without a
    script, every ``agent start`` call uses the single ``start_error``/
    ``start_code`` pair. ``argvs`` records every argv it was given.
    """

    argvs: list[list[str]] = []
    tab_seq = {"n": 0}
    start_script = list(start_error_script) if start_error_script is not None else None
    agent_list_steps = list(agent_list_script or [])

    def fake(argv: list[str]) -> dict[str, object]:
        argvs.append(argv)
        if argv[0] == "tab" and argv[1] == "create":
            tab_seq["n"] += 1
            n = tab_seq["n"]
            return {
                "result": {
                    "root_pane": {"pane_id": f"w:p{n}"},
                    "tab": {"tab_id": f"w:t{n}"},
                }
            }
        if argv[0] == "agent" and argv[1] == "start":
            if start_script is not None and start_script:
                entry = start_script.pop(0)
                if entry is not None:
                    message, code = entry
                    raise herdr_queue_runner.RefusedError(message, code=code)
            elif start_error:
                raise herdr_queue_runner.RefusedError(start_error, code=start_code)
            return {"result": {"type": "ok"}}
        if argv[0] == "agent" and argv[1] == "prompt" and prompt_error:
            raise herdr_queue_runner.RefusedError(prompt_error)
        if argv[0] == "tab" and argv[1] == "close" and close_error:
            raise herdr_queue_runner.RefusedError(close_error)
        if argv[0] == "agent" and argv[1] == "list":
            if agent_list_steps:
                return {"result": {"agents": agent_list_steps.pop(0)}}
            return {"result": {"agents": []}}
        if argv[0] == "pane" and argv[1] == "read":
            prompts = [
                c[3]
                for c in argvs
                if len(c) > 3 and c[0] == "agent" and c[1] == "prompt"
            ]
            return {"result": {"text": "\n".join(prompts)}}
        return {"result": {"type": "ok"}}

    return fake, argvs


def run_launch(fake: Callable[[list[str]], dict[str, object]]) -> int:
    """Run ``launch --slug atk-example`` with herdr faked; return exit code."""
    with (
        mock.patch.object(herdr_queue_runner, "herdr", fake),
        mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
        mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
    ):
        argv = ["launch", "--slug", "atk-example", "--cwd", "/tmp"]
        sys.argv = ["herdr_queue_runner.py", *argv]
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                herdr_queue_runner.main()
        except SystemExit as e:
            return int(e.code or 0)
        return 0


class LaunchFailureCleanupTests(unittest.TestCase):
    """The tab create -> agent start window.

    A failed ``agent start`` (e.g. agent_name_taken) must not leave the
    freshly created tab behind: the caller created it solely for this agent,
    and herdr leaves pane cleanup to the caller on that error, so nobody else
    will close it -- the contentless unknown-status tab seen after a failed
    2026-09-07 swarm launch.
    """

    def test_agent_start_failure_closes_the_created_tab(self) -> None:
        fake, argvs = make_fake_herdr(start_error="agent_name_taken: nope")
        code = run_launch(fake)
        self.assertEqual(code, 1)
        self.assertIn(["tab", "close", "w:t1"], argvs)

    def test_failed_cleanup_still_reports_the_launch_error(self) -> None:
        fake, argvs = make_fake_herdr(
            start_error="agent_name_taken: nope", close_error="tab close failed"
        )
        code = run_launch(fake)
        self.assertEqual(code, 1)
        # The close was attempted, but the launch error is what surfaces.
        self.assertIn(["tab", "close", "w:t1"], argvs)

    def test_agent_prompt_failure_leaves_the_tab(self) -> None:
        # A failed prompt means the agent DID start; the tab holds a live
        # agent, and closing it would kill it.
        fake, argvs = make_fake_herdr(prompt_error="agent_prompt_stalled")
        code = run_launch(fake)
        self.assertEqual(code, 1)
        self.assertNotIn(["tab", "close", "w:t1"], argvs)

    def test_success_path_never_closes_the_tab(self) -> None:
        fake, argvs = make_fake_herdr()
        code = run_launch(fake)
        self.assertEqual(code, 0)
        self.assertNotIn(["tab", "close", "w:t1"], argvs)


class RefusedErrorCodeTests(unittest.TestCase):
    """The optional ``code`` attribute must never change message/str behavior."""

    def test_code_defaults_to_none(self) -> None:
        exc = herdr_queue_runner.RefusedError("boom")
        self.assertIsNone(exc.code)
        self.assertEqual(str(exc), "boom")

    def test_code_is_stored_without_altering_str(self) -> None:
        exc = herdr_queue_runner.RefusedError("boom", code="timeout")
        self.assertEqual(exc.code, "timeout")
        self.assertEqual(str(exc), "boom")
        self.assertEqual(exc.args, ("boom",))


class ParseHerdrErrorCodeTests(unittest.TestCase):
    """``_parse_herdr_error_code`` is a pure function: no side effects to fake."""

    def test_extracts_code_from_envelope(self) -> None:
        stderr = json.dumps({"error": {"code": "timeout", "message": "x"}, "id": "y"})
        self.assertEqual(herdr_queue_runner._parse_herdr_error_code(stderr), "timeout")

    def test_empty_string_returns_none(self) -> None:
        self.assertIsNone(herdr_queue_runner._parse_herdr_error_code(""))

    def test_non_json_returns_none(self) -> None:
        self.assertIsNone(herdr_queue_runner._parse_herdr_error_code("not json at all"))

    def test_json_without_error_key_returns_none(self) -> None:
        self.assertIsNone(
            herdr_queue_runner._parse_herdr_error_code(json.dumps({"ok": True}))
        )

    def test_error_not_a_dict_returns_none(self) -> None:
        self.assertIsNone(
            herdr_queue_runner._parse_herdr_error_code(json.dumps({"error": "boom"}))
        )

    def test_code_not_a_string_returns_none(self) -> None:
        self.assertIsNone(
            herdr_queue_runner._parse_herdr_error_code(json.dumps({"error": {"code": 5}}))
        )


class HerdrSubprocessTests(unittest.TestCase):
    """``herdr()`` itself, at the real subprocess boundary -- the only way to
    exercise its JSON-error-code parsing, since every other test in this file
    fakes ``herdr_queue_runner.herdr`` wholesale and never reaches this code."""

    def _completed(self, *, stderr: str) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=["herdr", "agent", "start"], returncode=1, stdout="", stderr=stderr
        )

    def test_nonzero_exit_attaches_parsed_code(self) -> None:
        stderr = json.dumps(
            {
                "error": {"code": "timeout", "message": "timed out"},
                "id": "cli:agent:start",
            }
        )
        with (
            mock.patch.object(
                herdr_queue_runner.subprocess,
                "run",
                return_value=self._completed(stderr=stderr),
            ),
            self.assertRaises(herdr_queue_runner.RefusedError) as ctx,
        ):
            herdr_queue_runner.herdr(["agent", "start", "x"])
        self.assertEqual(ctx.exception.code, "timeout")

    def test_nonzero_exit_with_unrecognized_json_warns_on_stderr(self) -> None:
        stderr = json.dumps({"weird": "shape"})
        err = io.StringIO()
        with (
            mock.patch.object(
                herdr_queue_runner.subprocess,
                "run",
                return_value=self._completed(stderr=stderr),
            ),
            redirect_stderr(err),
            self.assertRaises(herdr_queue_runner.RefusedError) as ctx,
        ):
            herdr_queue_runner.herdr(["agent", "start", "x"])
        self.assertIsNone(ctx.exception.code)
        self.assertIn("no recognized 'code' field", err.getvalue())

    def test_nonzero_exit_with_plain_text_stderr_has_no_warning(self) -> None:
        err = io.StringIO()
        with (
            mock.patch.object(
                herdr_queue_runner.subprocess,
                "run",
                return_value=self._completed(stderr="boom, not json"),
            ),
            redirect_stderr(err),
            self.assertRaises(herdr_queue_runner.RefusedError) as ctx,
        ):
            herdr_queue_runner.herdr(["agent", "start", "x"])
        self.assertIsNone(ctx.exception.code)
        self.assertEqual(err.getvalue(), "")


class AgentStartRetryTests(unittest.TestCase):
    """The bounded fresh-tab retry for a ``timeout``-coded ``agent start``.

    Every retry must get its own tab/pane (round 1's finding: retrying
    against the same pane a timeout already gave up on is unsafe), and only
    the ``timeout`` code may ever retry -- everything else (including no
    parseable code at all) must behave exactly as before this feature
    existed.
    """

    def test_timeout_retried_then_succeeds(self) -> None:
        fake, argvs = make_fake_herdr(
            start_error_script=[
                ("timed out", "timeout"),
                ("timed out", "timeout"),
                None,
            ]
        )
        code = run_launch(fake)
        self.assertEqual(code, 0)
        self.assertEqual(len(_named(argvs, "agent", "start")), 3)
        self.assertEqual(len(_named(argvs, "tab", "create")), 3)
        self.assertEqual(len(_named(argvs, "tab", "close")), 2)
        self.assertEqual(
            _named(argvs, "agent", "prompt"),
            [["agent", "prompt", "atk-example", "/backlog-item --auto atk-example"]],
        )

    def test_timeout_exhausts_after_configured_retries(self) -> None:
        fake, argvs = make_fake_herdr(
            start_error_script=[("timed out", "timeout")] * 10
        )
        code = run_launch(fake)
        self.assertEqual(code, 1)
        attempts = herdr_queue_runner.AGENT_START_TIMEOUT_RETRIES + 1
        self.assertEqual(len(_named(argvs, "agent", "start")), attempts)
        self.assertEqual(len(_named(argvs, "tab", "create")), attempts)
        self.assertEqual(len(_named(argvs, "tab", "close")), attempts)

    def test_exhaustion_message_names_attempts_and_herdr_status(self) -> None:
        fake, _ = make_fake_herdr(start_error_script=[("timed out", "timeout")] * 10)
        _, err = self._run_main_capturing(fake, expect_exit=True)
        attempts = herdr_queue_runner.AGENT_START_TIMEOUT_RETRIES + 1
        self.assertIn(f"{attempts} attempt", err)
        self.assertIn("herdr status", err)

    def test_non_timeout_failure_never_retries(self) -> None:
        fake, argvs = make_fake_herdr(start_error="agent_name_taken: nope")
        code = run_launch(fake)
        self.assertEqual(code, 1)
        self.assertEqual(len(_named(argvs, "agent", "start")), 1)
        self.assertEqual(len(_named(argvs, "tab", "create")), 1)

    def test_uncoded_failure_never_retries(self) -> None:
        # code=None (e.g. non-JSON stderr) is exactly as non-retryable as
        # any other unrecognized failure -- a single attempt, no change.
        fake, argvs = make_fake_herdr(start_error="weird failure", start_code=None)
        code = run_launch(fake)
        self.assertEqual(code, 1)
        self.assertEqual(len(_named(argvs, "agent", "start")), 1)

    def test_retry_progress_notice_emitted_to_stderr(self) -> None:
        fake, _ = make_fake_herdr(start_error_script=[("timed out", "timeout"), None])
        _, err = self._run_main_capturing(fake, expect_exit=False)
        self.assertIn("retrying after backoff", err)

    def test_deregistration_wait_between_retries(self) -> None:
        fake, argvs = make_fake_herdr(
            start_error_script=[("timed out", "timeout"), None],
            agent_list_script=[[{"name": "atk-example"}], []],
        )
        code = run_launch(fake)
        self.assertEqual(code, 0)
        self.assertEqual(len(_named(argvs, "agent", "list")), 2)

    def test_deregistration_exhaustion_uses_retry_loop_advice_not_restart(self) -> None:
        fake, _ = make_fake_herdr(
            start_error_script=[("timed out", "timeout"), None],
            agent_list_script=[[{"name": "atk-example"}]] * 100,
        )
        _, err = self._run_main_capturing(fake, expect_exit=True)
        self.assertNotIn("`restart`", err)
        self.assertIn("retry loop", err)

    def test_tab_create_failure_propagates_unretried(self) -> None:
        def fake(argv: list[str]) -> dict[str, object]:
            if argv[0] == "tab" and argv[1] == "create":
                raise herdr_queue_runner.RefusedError("boom: cannot create tab")
            return {"result": {"type": "ok"}}

        code = run_launch(fake)
        self.assertEqual(code, 1)

    def test_prompt_failure_after_success_is_not_retried_and_leaves_tab(self) -> None:
        fake, argvs = make_fake_herdr(prompt_error="agent_prompt_stalled")
        code = run_launch(fake)
        self.assertEqual(code, 1)
        self.assertEqual(len(_named(argvs, "agent", "start")), 1)
        self.assertNotIn(["tab", "close", "w:t1"], argvs)

    def _run_main_capturing(
        self, fake: Callable[[list[str]], dict[str, object]], *, expect_exit: bool
    ) -> tuple[str, str]:
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            argv = ["launch", "--slug", "atk-example", "--cwd", "/tmp"]
            sys.argv = ["herdr_queue_runner.py", *argv]
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                if expect_exit:
                    with self.assertRaises(SystemExit):
                        herdr_queue_runner.main()
                else:
                    herdr_queue_runner.main()
            return out.getvalue(), err.getvalue()


def _named(argvs: list[list[str]], command: str, subcommand: str) -> list[list[str]]:
    return [a for a in argvs if a[0] == command and a[1] == subcommand]


class DelegateTests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        agy_dir = Path.home() / ".gemini" / "antigravity-cli"
        agy_dir.mkdir(parents=True, exist_ok=True)
        token_path = agy_dir / "antigravity-oauth-token"
        if not token_path.exists():
            token_path.write_text(
                json.dumps({"token": "fake-test-token"}), encoding="utf-8"
            )

    def run_main(self, argv: list[str]) -> tuple[int, str, str]:
        """Run main() with the given argv, returning (exit_code, stdout, stderr)."""
        sys.argv = ["herdr_queue_runner.py", *argv]
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                herdr_queue_runner.main()
        except SystemExit as e:
            return int(e.code or 0), out.getvalue(), err.getvalue()
        return 0, out.getvalue(), err.getvalue()

    def mock_agy_trust(self) -> None:
        """Patch ensure/remove/prune_trusted so agy launch/probe tests never touch settings.json."""
        for name in ("prune_trusted", "ensure_trusted", "remove_trusted"):
            patcher = mock.patch.object(herdr_queue_runner.agy_workspace_trust, name)
            patcher.start()
            self.addCleanup(patcher.stop)


class SmokeTests(DelegateTests):
    def test_help_exits_zero_and_names_all_subcommands(self) -> None:
        code, out, _ = self.run_main(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("plan", out)
        self.assertIn("launch", out)
        self.assertIn("restart", out)

    def test_bad_usage_exits_two(self) -> None:
        code, _, _ = self.run_main(["--no-such-flag"])
        self.assertEqual(code, 2)

    def test_launch_requires_a_selector(self) -> None:
        code, _, err = self.run_main(["launch"])
        self.assertEqual(code, 2)
        self.assertIn("--slug", err)

    def test_launch_requires_prefix_with_swarm(self) -> None:
        code, _, err = self.run_main(["launch", "--swarm", "3"])
        self.assertEqual(code, 2)
        self.assertIn("--prefix", err)

    def test_launch_requires_prefix_with_serial(self) -> None:
        code, _, err = self.run_main(["launch", "--serial"])
        self.assertEqual(code, 2)
        self.assertIn("--prefix", err)

    def test_launch_items_and_exclude_are_mutually_exclusive(self) -> None:
        code, _, err = self.run_main(
            [
                "launch", "--swarm", "3", "--prefix", "atk",
                "--items", "atk-a", "--exclude", "atk-b",
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("mutually exclusive", err)

    def test_launch_items_with_slug_is_refused(self) -> None:
        code, _, err = self.run_main(["launch", "--slug", "atk-a", "--items", "atk-b"])
        self.assertEqual(code, 2)
        self.assertIn("--items", err)

    def test_launch_items_requires_valid_slug(self) -> None:
        code, _, err = self.run_main(
            ["launch", "--swarm", "3", "--prefix", "atk", "--items", "Not A Slug"]
        )
        self.assertEqual(code, 2)
        self.assertIn("slug", err)

    def test_launch_serial_is_mutually_exclusive(self) -> None:
        code, _, err = self.run_main(
            ["launch", "--serial", "--swarm", "1", "--prefix", "atk"]
        )
        self.assertEqual(code, 2)
        self.assertIn("exactly one", err)

    def test_restart_requires_prefix_with_swarm(self) -> None:
        code, _, err = self.run_main(["restart", "--swarm", "3"])
        self.assertEqual(code, 2)
        self.assertIn("--prefix", err)


class PromptContractTests(unittest.TestCase):
    def test_worker_prompt(self) -> None:
        self.assertEqual(
            herdr_queue_runner.worker_prompt("atk-example"),
            "/backlog-item --auto atk-example",
        )

    def test_orchestrator_prompt(self) -> None:
        self.assertEqual(
            herdr_queue_runner.orchestrator_prompt(3, "atk"),
            "/backlog-item --swarm=3 --prefix atk",
        )

    def test_orchestrator_resume_prompt(self) -> None:
        self.assertEqual(
            herdr_queue_runner.orchestrator_resume_prompt(3, "r1", "atk"),
            "/backlog-item --swarm=3 resume r1 --prefix atk",
        )

    def test_serial_orchestrator_prompt(self) -> None:
        self.assertEqual(
            herdr_queue_runner.serial_orchestrator_prompt("atk-"),
            "/backlog-item --serial --prefix atk",
        )

    def test_serial_orchestrator_resume_prompt(self) -> None:
        self.assertEqual(
            herdr_queue_runner.serial_orchestrator_resume_prompt("r1", "atk-"),
            "/backlog-item --serial resume r1 --prefix atk",
        )

    def test_orchestrator_prompt_with_items(self) -> None:
        self.assertEqual(
            herdr_queue_runner.orchestrator_prompt(3, "atk", items=["atk-a", "atk-b"]),
            "/backlog-item --swarm=3 --prefix atk --items atk-a atk-b",
        )

    def test_orchestrator_prompt_with_exclude(self) -> None:
        self.assertEqual(
            herdr_queue_runner.orchestrator_prompt(3, "atk", exclude=["atk-x"]),
            "/backlog-item --swarm=3 --prefix atk --exclude atk-x",
        )

    def test_serial_orchestrator_prompt_with_items(self) -> None:
        self.assertEqual(
            herdr_queue_runner.serial_orchestrator_prompt("atk", items=["atk-a"]),
            "/backlog-item --serial --prefix atk --items atk-a",
        )


@mock.patch.dict(os.environ, {"HERDR_ENV": "1"})
class LaunchTests(DelegateTests):
    def setUp(self) -> None:
        self.fake = FakeHerdr()
        patcher = mock.patch.object(herdr_queue_runner, "herdr", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        sleep_patcher = mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None)
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)

    def test_swarm_launch_prompts_with_prefix(self) -> None:
        code, out, _ = self.run_main(
            ["launch", "--swarm", "3", "--prefix", "atk", "--cwd", "/tmp"]
        )
        self.assertEqual(code, 0)
        prompts = self.fake.named("agent", "prompt")
        self.assertEqual(len(prompts), 1)
        self.assertEqual(prompts[0][2], "swarm-atk")
        self.assertEqual(prompts[0][3], "/backlog-item --swarm=3 --prefix atk")

    def test_swarm_launch_with_items_prompts_scope(self) -> None:
        code, out, _ = self.run_main(
            [
                "launch", "--swarm", "3", "--prefix", "atk",
                "--items", "atk-a", "atk-b", "--cwd", "/tmp",
            ]
        )
        self.assertEqual(code, 0)
        prompts = self.fake.named("agent", "prompt")
        self.assertEqual(
            prompts[0][3], "/backlog-item --swarm=3 --prefix atk --items atk-a atk-b"
        )

    def test_swarm_launch_accepts_mvc2_prefix(self) -> None:
        code, _, _ = self.run_main(
            ["launch", "--swarm", "2", "--prefix", "mvc2", "--cwd", "/tmp"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            self.fake.named("agent", "prompt")[0][3],
            "/backlog-item --swarm=2 --prefix mvc2",
        )

    def test_launch_slug_refuses_no_worker_item(self) -> None:
        with mock.patch.object(
            herdr_queue_runner,
            "resolve_backlog_item",
            return_value={
                "id": "atk-opted",
                "no_worker": True,
                "no_worker_reason": "cross-repo",
            },
        ):
            code, _, err = self.run_main(
                ["launch", "--slug", "atk-opted", "--cwd", "/tmp"]
            )
        self.assertEqual(code, 1)
        self.assertIn("cross-repo", err)

    def _launch_slug_expects_cwd(self, *, kind: str | None, expect_cwd: Path) -> None:
        item = {
            "id": "atk-example",
            "related_files": [{"path": str(expect_cwd / "f.py")}],
        }
        with (
            mock.patch.object(herdr_queue_runner, "resolve_backlog_item", return_value=item),
            mock.patch.object(
                herdr_queue_runner,
                "resolve_item_repos",
                return_value={expect_cwd},
                create=True,
            ),
        ):
            argv = ["launch", "--slug", "atk-example"]
            if kind:
                argv += ["--kind", kind]
            code, _, err = self.run_main(argv)
        self.assertEqual(code, 0, err)
        create = self.fake.named("tab", "create")[-1]
        self.assertEqual(create[create.index("--cwd") + 1], str(expect_cwd))

    @pytest.mark.regression(
        "launch-slug-cwd-falls-back-to-caller-cwd",
        "AssertionError: '/tmp' != '/tmp/launch-cwd-repo'",
    )
    def test_launch_slug_without_cwd_starts_in_item_repo(self) -> None:
        repo_root = Path(tempfile.gettempdir()) / "launch-cwd-repo"
        original_cwd = os.getcwd()
        os.chdir(Path(tempfile.gettempdir()))
        self.addCleanup(os.chdir, original_cwd)
        self._launch_slug_expects_cwd(kind=None, expect_cwd=repo_root)

    def test_launch_slug_without_cwd_copilot_starts_in_item_repo(self) -> None:
        repo_root = Path(tempfile.gettempdir()) / "launch-cwd-repo"
        self._launch_slug_expects_cwd(kind="copilot", expect_cwd=repo_root)

    def test_launch_slug_without_cwd_refuses_when_item_missing(self) -> None:
        with mock.patch.object(
            herdr_queue_runner, "resolve_backlog_item", return_value=None
        ):
            code, _, err = self.run_main(["launch", "--slug", "atk-example"])
        self.assertEqual(code, 1)
        self.assertIn("no backlog item matches", err)
        self.assertEqual(self.fake.named("tab", "create"), [])

    def test_launch_slug_without_cwd_refuses_when_no_repo(self) -> None:
        item = {"id": "atk-example", "related_files": []}
        with (
            mock.patch.object(herdr_queue_runner, "resolve_backlog_item", return_value=item),
            mock.patch.object(
                herdr_queue_runner, "resolve_item_repos", return_value=set(), create=True
            ),
        ):
            code, _, err = self.run_main(["launch", "--slug", "atk-example"])
        self.assertEqual(code, 1)
        self.assertIn("could not resolve a single repository", err)
        self.assertEqual(self.fake.named("tab", "create"), [])

    def test_launch_slug_without_cwd_refuses_when_multiple_repos(self) -> None:
        item = {
            "id": "atk-example",
            "related_files": [{"path": "/a/f.py"}, {"path": "/b/g.py"}],
        }
        with (
            mock.patch.object(herdr_queue_runner, "resolve_backlog_item", return_value=item),
            mock.patch.object(
                herdr_queue_runner,
                "resolve_item_repos",
                return_value={Path("/repo-a"), Path("/repo-b")},
                create=True,
            ),
        ):
            code, _, err = self.run_main(["launch", "--slug", "atk-example"])
        self.assertEqual(code, 1)
        self.assertIn("could not resolve a single repository", err)
        self.assertEqual(self.fake.named("tab", "create"), [])

    def test_launch_slug_with_explicit_cwd_skips_repo_discovery(self) -> None:
        item = {"id": "atk-example", "related_files": []}
        with mock.patch.object(
            herdr_queue_runner, "resolve_backlog_item", return_value=item
        ):
            with mock.patch.object(
                herdr_queue_runner,
                "resolve_item_repos",
                return_value=set(),
                create=True,
            ) as resolve_mock:
                code, _, err = self.run_main(
                    ["launch", "--slug", "atk-example", "--cwd", "/tmp"]
                )
        self.assertEqual(code, 0, err)
        resolve_mock.assert_not_called()
        create = self.fake.named("tab", "create")[-1]
        self.assertEqual(create[create.index("--cwd") + 1], "/tmp")

    def test_serial_launch_allows_meta_and_uses_distinct_label(self) -> None:
        code, out, _ = self.run_main(
            ["launch", "--serial", "--prefix", "meta-", "--cwd", "/tmp"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["agent"], "serial-meta")
        prompt = self.fake.named("agent", "prompt")[0]
        self.assertEqual(prompt[2], "serial-meta")
        self.assertEqual(prompt[3], "/backlog-item --serial --prefix meta")

    def test_serial_launch_refuses_a_live_orchestrator_for_the_same_prefix(self) -> None:
        self.fake.tabs = [{"tab_id": "w1:tS", "label": "serial-meta"}]

        code, _, err = self.run_main(
            ["launch", "--serial", "--prefix", "meta", "--cwd", "/tmp"]
        )

        self.assertEqual(code, 1)
        self.assertIn("serial-meta", err)
        self.assertIn("already live", err)
        self.assertEqual(self.fake.named("tab", "create"), [])

    def test_serial_launch_also_refuses_a_live_concurrent_orchestrator(self) -> None:
        self.fake.tabs = [{"tab_id": "w1:tC", "label": "swarm-atk"}]

        code, _, err = self.run_main(
            ["launch", "--serial", "--prefix", "atk", "--cwd", "/tmp"]
        )

        self.assertEqual(code, 1)
        self.assertIn("swarm-atk", err)
        self.assertEqual(self.fake.named("tab", "create"), [])

    def test_swarm_launch_refuses_a_live_serial_orchestrator(self) -> None:
        self.fake.tabs = [{"tab_id": "w1:tS", "label": "serial-atk"}]

        code, _, err = self.run_main(
            ["launch", "--swarm", "2", "--prefix", "atk", "--cwd", "/tmp"]
        )

        self.assertEqual(code, 1)
        self.assertIn("serial-atk", err)
        self.assertEqual(self.fake.named("tab", "create"), [])


@mock.patch.dict(os.environ, {"HERDR_ENV": "1"})
class RestartTests(DelegateTests):
    """The restart decision tree, against the in-process fake."""

    def setUp(self) -> None:
        self.fake = FakeHerdr()
        patcher = mock.patch.object(herdr_queue_runner, "herdr", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        sleep_patcher = mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None)
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)
        self.state_dir = Path(tempfile.mkdtemp(prefix="swarm-state-"))
        env_patcher = mock.patch.dict(
            os.environ, {"PI_SWARM_STATE_DIR": str(self.state_dir)}
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        self.addCleanup(
            lambda: __import__("shutil").rmtree(self.state_dir, ignore_errors=True)
        )

    def restart(self, *extra: str) -> tuple[int, str, str]:
        return self.run_main(["restart", "--swarm", "3", "--prefix", "atk", *extra])

    # -- gating ---------------------------------------------------------------

    def test_refuses_outside_herdr(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HERDR_ENV", None)
            code, _, err = self.restart()
        self.assertEqual(code, 1)
        self.assertIn("HERDR_ENV", err)

    def test_refuses_unsafe_prefix(self) -> None:
        code, _, err = self.run_main(["restart", "--swarm", "3", "--prefix", "meta"])
        self.assertEqual(code, 1)
        self.assertIn("not a worker-safe", err)

    def test_refuses_unknown_prefix(self) -> None:
        code, _, err = self.run_main(["restart", "--swarm", "3", "--prefix", "nope"])
        self.assertEqual(code, 1)
        self.assertIn("not a worker-safe", err)

    # -- run-id validation (before anything closes) ---------------------------

    def test_run_id_with_path_separator_exits_two(self) -> None:
        code, _, _ = self.restart("--run-id", "a/b")
        self.assertEqual(code, 2)

    def test_run_id_empty_exits_two(self) -> None:
        code, _, _ = self.restart("--run-id", "")
        self.assertEqual(code, 2)

    def test_run_id_overlong_exits_two(self) -> None:
        code, _, _ = self.restart("--run-id", "r" * 65)
        self.assertEqual(code, 2)

    # -- discovery ------------------------------------------------------------

    def test_explicit_run_id_wins_without_reading_state(self) -> None:
        # A corrupt state dir must not matter when the runId is explicit.
        (self.state_dir / "swarm-broken.json").write_text("{not json")
        code, out, _ = self.restart("--run-id", "r1")
        self.assertEqual(code, 0)
        summary = json.loads(out)
        self.assertEqual(summary["resumed"], "r1")
        prompt = self.fake.named("agent", "prompt")[0]
        self.assertEqual(prompt[3], "/backlog-item --swarm=3 resume r1 --prefix atk")

    def test_discovery_prefers_persisted_prefix_field(self) -> None:
        # A legacy file (slug-scan match) older than the exact-field one: the
        # newest exact-field match wins.
        write_state(
            self.state_dir,
            "swarm-legacy.json",
            json.dumps({"runId": "legacy", "workers": [], "attempted": ["atk-old"]}),
            mtime_offset_s=-100,
        )
        write_state(
            self.state_dir,
            "swarm-current.json",
            json.dumps({"runId": "current", "prefix": "atk", "workers": []}),
        )
        code, out, _ = self.restart()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["resumed"], "current")

    def test_discovery_falls_back_to_legacy_slug_scan(self) -> None:
        write_state(
            self.state_dir,
            "swarm-legacy.json",
            json.dumps(
                {
                    "runId": "legacy",
                    "workers": [{"agent": "w1", "slug": "atk-foo"}],
                }
            ),
        )
        code, out, _ = self.restart()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["resumed"], "legacy")

    def test_serial_discovery_refuses_multiple_runs_with_worker_records(self) -> None:
        for run_id in ("serial-a", "serial-b"):
            write_state(
                self.state_dir,
                f"swarm-{run_id}.json",
                json.dumps(
                    {
                        "runId": run_id,
                        "prefix": "meta",
                        "mode": "serial",
                        "workers": [{"slug": f"meta-{run_id}"}],
                    }
                ),
            )

        code, _, err = self.run_main(
            ["restart", "--serial", "--prefix", "meta"]
        )

        self.assertEqual(code, 1)
        self.assertIn("serial-a", err)
        self.assertIn("serial-b", err)
        self.assertEqual(self.fake.named("tab", "close"), [])

    def test_prefix_field_mismatch_never_matches(self) -> None:
        # Exact field beats slug-scan even when it does NOT match: a run
        # scoped to another prefix must not be adopted by slug luck.
        write_state(
            self.state_dir,
            "swarm-other.json",
            json.dumps({"runId": "other", "prefix": "iron-lb", "workers": []}),
            mtime_offset_s=-5,
        )
        write_state(
            self.state_dir,
            "swarm-newer.json",
            json.dumps({"runId": "newer", "prefix": "iron-lb", "workers": []}),
        )
        code, _, err = self.restart()
        self.assertEqual(code, 1)
        self.assertIn("--run-id", err)
        self.assertIn("launch", err)

    def test_discovery_failure_refuses_without_closing_anything(self) -> None:
        # An empty state dir and a live orchestrator tab: the refusal must
        # leave the tab untouched (resolution-before-close ordering).
        self.fake.tabs = [{"tab_id": "w1:tO", "label": "swarm-atk"}]
        code, _, err = self.restart()
        self.assertEqual(code, 1)
        self.assertIn("--run-id", err)
        self.assertEqual(self.fake.named("tab", "close"), [])

    def test_no_state_dir_refuses(self) -> None:
        import shutil

        shutil.rmtree(self.state_dir)
        code, _, err = self.restart()
        self.assertEqual(code, 1)
        self.assertIn("state", err.lower())

    def test_corrupt_state_files_are_skipped_and_named(self) -> None:
        (self.state_dir / "swarm-broken.json").write_text("{not json")
        write_state(
            self.state_dir,
            "swarm-unrelated.json",
            json.dumps({"runId": "u", "prefix": "iron-lb", "workers": []}),
        )
        code, _, err = self.restart()
        self.assertEqual(code, 1)
        self.assertIn("swarm-broken.json", err)

    # -- tab selection ---------------------------------------------------------

    def test_closes_exactly_one_matching_tab_and_relaunches(self) -> None:
        self.fake.tabs = [
            {"tab_id": "w1:tO", "label": "swarm-atk"},
            {"tab_id": "w2:tX", "label": "swarm-iron-lb"},
            {"tab_id": "w3:tW", "label": "some worker tab"},
        ]
        write_state(
            self.state_dir,
            "swarm-r1.json",
            json.dumps({"runId": "r1", "prefix": "atk", "workers": []}),
        )
        code, out, _ = self.restart()
        self.assertEqual(code, 0)
        closes = self.fake.named("tab", "close")
        self.assertEqual(closes, [["tab", "close", "w1:tO"]])
        summary = json.loads(out)
        self.assertEqual(summary["closed_tab"], "w1:tO")
        self.assertEqual(summary["resumed"], "r1")
        # Relaunch uses launch's exact builders: env on the tab, model after
        # the separator only when given (not given here).
        create = self.fake.named("tab", "create")[0]
        self.assertIn("--label", create)
        self.assertEqual(create[create.index("--label") + 1], "swarm-atk")
        self.assertIn("PI_AGENT_UNATTENDED=1", create)
        start = self.fake.named("agent", "start")[0]
        self.assertEqual(start[2], "swarm-atk")
        prompt = self.fake.named("agent", "prompt")[0]
        self.assertEqual(prompt[2], "swarm-atk")
        self.assertEqual(prompt[3], "/backlog-item --swarm=3 resume r1 --prefix atk")

    def test_zero_matching_tabs_still_relaunches(self) -> None:
        write_state(
            self.state_dir,
            "swarm-r1.json",
            json.dumps({"runId": "r1", "prefix": "atk", "workers": []}),
        )
        code, out, _ = self.restart()
        self.assertEqual(code, 0)
        self.assertEqual(self.fake.named("tab", "close"), [])
        self.assertEqual(json.loads(out)["closed_tab"], None)

    def test_multiple_matching_tabs_refuse_without_closing(self) -> None:
        self.fake.tabs = [
            {"tab_id": "w1:tA", "label": "swarm-atk"},
            {"tab_id": "w2:tB", "label": "swarm-atk"},
        ]
        write_state(
            self.state_dir,
            "swarm-r1.json",
            json.dumps({"runId": "r1", "prefix": "atk", "workers": []}),
        )
        code, _, err = self.restart()
        self.assertEqual(code, 1)
        self.assertIn("swarm-atk", err)
        self.assertEqual(self.fake.named("tab", "close"), [])
        self.assertEqual(self.fake.named("tab", "create"), [])

    def test_serial_restart_refuses_a_live_concurrent_orchestrator(self) -> None:
        self.fake.tabs = [{"tab_id": "w1:tC", "label": "swarm-meta"}]
        write_state(
            self.state_dir,
            "swarm-serial.json",
            json.dumps(
                {
                    "runId": "serial",
                    "prefix": "meta",
                    "mode": "serial",
                    "workers": [],
                }
            ),
        )

        code, _, err = self.run_main(
            ["restart", "--serial", "--prefix", "meta"]
        )

        self.assertEqual(code, 1)
        self.assertIn("swarm-meta", err)
        self.assertEqual(self.fake.named("tab", "close"), [])

    # -- deregistration poll ---------------------------------------------------

    def test_deregistration_poll_waits_for_name_to_clear(self) -> None:
        self.fake.tabs = [{"tab_id": "w1:tO", "label": "swarm-atk"}]
        # The name is still registered for two polls, then clears.
        self.fake.agent_list_script = [
            [{"name": "swarm-atk"}],
            [{"name": "swarm-atk"}],
            [],
        ]
        write_state(
            self.state_dir,
            "swarm-r1.json",
            json.dumps({"runId": "r1", "prefix": "atk", "workers": []}),
        )
        code, out, _ = self.restart()
        self.assertEqual(code, 0)
        # Three agent list calls happened between close and relaunch.
        lists = self.fake.named("agent", "list")
        close_idx = self.fake.calls.index(["tab", "close", "w1:tO"])
        self.assertTrue(all(self.fake.calls.index(c) > close_idx for c in lists))
        self.assertEqual(json.loads(out)["closed_tab"], "w1:tO")

    def test_deregistration_poll_exhaustion_refuses(self) -> None:
        self.fake.tabs = [{"tab_id": "w1:tO", "label": "swarm-atk"}]
        write_state(
            self.state_dir,
            "swarm-r1.json",
            json.dumps({"runId": "r1", "prefix": "atk", "workers": []}),
        )
        # Every poll still shows the agent live.
        self.fake.agent_list_script = [[{"name": "swarm-atk"}]] * 100
        code, _, err = self.restart()
        self.assertEqual(code, 1)
        self.assertIn("swarm-atk", err)
        self.assertIn("restart", err)
        # Nothing was relaunched into the contested name.
        self.assertEqual(self.fake.named("agent", "start"), [])

    def test_model_passthrough_reaches_the_separator(self) -> None:
        write_state(
            self.state_dir,
            "swarm-r1.json",
            json.dumps({"runId": "r1", "prefix": "atk", "workers": []}),
        )
        code, _, _ = self.restart("--model", "opencode-go/glm-5.2")
        self.assertEqual(code, 0)
        start = self.fake.named("agent", "start")[0]
        sep = start.index("--")
        self.assertEqual(start[sep:], ["--", "--model", "opencode-go/glm-5.2"])


class LaunchLogTests(DelegateTests):
    """The launch ledger: one well-formed record per completed launch."""

    def setUp(self) -> None:
        self.fake = FakeHerdr()
        patcher = mock.patch.object(herdr_queue_runner, "herdr", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        sleep_patcher = mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None)
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)
        env_patcher = mock.patch.dict(
            os.environ,
            {"HERDR_ENV": "1", "PI_SESSION_ID": "launcher-42"},
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        path = herdr_queue_runner.launch_log_file()
        if path.exists():
            path.unlink()
        self.addCleanup(lambda: path.unlink(missing_ok=True))

    def _log_lines(self) -> list[str]:
        path = herdr_queue_runner.launch_log_file()
        if not path.exists():
            return []
        return [line for line in path.read_text().splitlines() if line.strip()]

    def test_launch_appends_exactly_one_well_formed_record(self) -> None:
        code, _out, _err = self.run_main(
            ["launch", "--slug", "atk-foo", "--cwd", "/tmp", "--model", "mimo-test"]
        )
        self.assertEqual(code, 0)
        lines = self._log_lines()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(record["slug"], "atk-foo")
        self.assertEqual(record["kind"], "worker")
        self.assertEqual(record["model"], "mimo-test")
        self.assertEqual(record["launcher_harness"], "pi")
        self.assertEqual(record["launcher_session"], "launcher-42")
        self.assertEqual(record["pane"], "w9:pN")
        self.assertEqual(record["tab"], "w9:tN")
        self.assertEqual(record["agent"], herdr_queue_runner.agent_name_for("atk-foo"))
        self.assertIsNone(record["worker_session"])
        self.assertTrue(record["ts"])
        # Identifiers and timestamps only — never prompt or message content.
        self.assertNotIn("backlog-item", lines[0])
        self.assertNotIn("prompt", record)

    def test_worker_session_is_recorded_when_session_id_provided(self) -> None:
        code, _out, _err = self.run_main(
            ["launch", "--slug", "atk-foo", "--cwd", "/tmp", "--kind", "copilot"]
        )
        self.assertEqual(code, 0)
        record = json.loads(self._log_lines()[0])
        self.assertIsNotNone(record["worker_session"])

    def test_orchestrator_launch_logs_kind_and_no_slug(self) -> None:
        code, _out, _err = self.run_main(
            ["launch", "--swarm", "3", "--prefix", "atk", "--cwd", "/tmp"]
        )
        self.assertEqual(code, 0)
        record = json.loads(self._log_lines()[0])
        self.assertEqual(record["kind"], "orchestrator")
        self.assertIsNone(record["slug"])

    def test_launch_log_write_failure_never_fails_the_launch(self) -> None:
        with mock.patch.object(
            herdr_queue_runner.cli_common,
            "append_jsonl",
            side_effect=RuntimeError("disk on fire"),
        ):
            code, out, _err = self.run_main(
                ["launch", "--slug", "atk-foo", "--cwd", "/tmp"]
            )
        self.assertEqual(code, 0)
        summary = json.loads(out)
        self.assertEqual(summary["agent"], herdr_queue_runner.agent_name_for("atk-foo"))
        self.assertEqual(self._log_lines(), [])


class CopilotKindTests(DelegateTests):
    """Specific unit tests covering `--kind copilot` behavior."""

    def test_build_tab_argv_copilot_omits_unattended_env(self) -> None:
        pi_argv = herdr_queue_runner.build_tab_argv(cwd="/tmp", label="foo", kind="pi")
        self.assertIn("PI_AGENT_UNATTENDED=1", pi_argv)

        copilot_argv = herdr_queue_runner.build_tab_argv(cwd="/tmp", label="foo", kind="copilot")
        self.assertNotIn("PI_AGENT_UNATTENDED=1", copilot_argv)
        self.assertIn("--label", copilot_argv)
        self.assertIn("--no-focus", copilot_argv)

    def test_build_agent_start_argv_copilot_flags(self) -> None:
        argv = herdr_queue_runner.build_agent_start_argv(
            name="copilot-worker",
            pane="w:p1",
            model="gpt-5",
            kind="copilot",
            session_id="123e4567-e89b-12d3-a456-426614174000",
            allow_all_tools=True,
            plugin_dir="/custom/plugins",
        )
        self.assertEqual(argv[:5], ["agent", "start", "copilot-worker", "--kind", "copilot"])
        self.assertEqual(argv[5:7], ["--pane", "w:p1"])
        sep = argv.index("--")
        passthrough = argv[sep + 1 :]
        self.assertIn("--session-id", passthrough)
        self.assertEqual(
            passthrough[passthrough.index("--session-id") + 1],
            "123e4567-e89b-12d3-a456-426614174000",
        )
        self.assertIn("--allow-all-tools", passthrough)
        self.assertIn("--plugin-dir", passthrough)
        self.assertEqual(passthrough[passthrough.index("--plugin-dir") + 1], "/custom/plugins")
        self.assertIn("--model", passthrough)
        self.assertEqual(passthrough[passthrough.index("--model") + 1], "gpt-5")

    def test_build_agent_start_argv_pi_byte_identical_before(self) -> None:
        argv_pi_nomodel = herdr_queue_runner.build_agent_start_argv(
            name="pi-worker", pane="w:p1", model=None, kind="pi"
        )
        self.assertEqual(argv_pi_nomodel, ["agent", "start", "pi-worker", "--kind", "pi", "--pane", "w:p1"])

        argv_pi_model = herdr_queue_runner.build_agent_start_argv(
            name="pi-worker", pane="w:p1", model="claude-3-7-sonnet", kind="pi"
        )
        self.assertEqual(
            argv_pi_model,
            ["agent", "start", "pi-worker", "--kind", "pi", "--pane", "w:p1", "--", "--model", "claude-3-7-sonnet"],
        )

    def test_swarm_state_dir_copilot(self) -> None:
        with mock.patch.dict(os.environ, {"COPILOT_SWARM_STATE_DIR": "/custom/copilot/state"}):
            self.assertEqual(herdr_queue_runner.swarm_state_dir("copilot"), Path("/custom/copilot/state"))
        # An explicit fake HOME, not Path.home() recomputed inside the block:
        # the assertion then proves the fallback follows HOME instead of
        # comparing the real home against itself.
        fake_home = Path(tempfile.gettempdir()) / f"atk-fake-home-{os.getpid()}"
        with mock.patch.dict(os.environ, {"HOME": str(fake_home)}, clear=True):
            self.assertEqual(
                herdr_queue_runner.swarm_state_dir("copilot"),
                fake_home / ".copilot" / "state",
            )

    def test_launch_copilot_passes_plugin_dir_and_flags(self) -> None:
        fake = FakeHerdr()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, _ = self.run_main([
                "launch",
                "--slug",
                "atk-example",
                "--cwd",
                "/tmp",
                "--kind",
                "copilot",
                "--model",
                "gpt-5",
            ])
            self.assertEqual(code, 0)
            create = fake.named("tab", "create")[0]
            self.assertNotIn("PI_AGENT_UNATTENDED=1", create)

            start = fake.named("agent", "start")[0]
            self.assertIn("--kind", start)
            self.assertEqual(start[start.index("--kind") + 1], "copilot")
            sep = start.index("--")
            passthrough = start[sep + 1 :]
            self.assertIn("--allow-all-tools", passthrough)
            self.assertIn("--plugin-dir", passthrough)
            self.assertEqual(passthrough[passthrough.index("--plugin-dir") + 1], herdr_queue_runner.COPILOT_PLUGIN_DIR)
            self.assertIn("--model", passthrough)
            self.assertEqual(passthrough[passthrough.index("--model") + 1], "gpt-5")

            # copilot/skills/swarm/SKILL.md lists --session-id as a "key
            # invariant" for every copilot `agent start` -- this launch is
            # one, same as a swarm_spawn worker.
            self.assertIn("--session-id", passthrough)
            session_id = passthrough[passthrough.index("--session-id") + 1]
            self.assertEqual(uuid.UUID(session_id).version, 4)

            prompt = fake.named("agent", "prompt")[0]
            self.assertEqual(prompt[3], "/backlog-item --auto atk-example")

            summary = json.loads(out)
            self.assertEqual(summary["session_id"], session_id)

    def test_launch_pi_omits_session_id(self) -> None:
        fake = FakeHerdr()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, _ = self.run_main([
                "launch",
                "--slug",
                "atk-example",
                "--cwd",
                "/tmp",
            ])
            self.assertEqual(code, 0)
            start = fake.named("agent", "start")[0]
            self.assertNotIn("--session-id", start)
            self.assertNotIn("session_id", json.loads(out))

    def test_restart_copilot_reads_copilot_state_dir(self) -> None:
        fake = FakeHerdr()
        state_dir = Path(tempfile.mkdtemp(prefix="copilot-swarm-state-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(state_dir, ignore_errors=True))
        write_state(
            state_dir,
            "swarm-c1.json",
            json.dumps({"runId": "c1", "prefix": "atk", "workers": []}),
        )
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1", "COPILOT_SWARM_STATE_DIR": str(state_dir)}),
        ):
            code, out, _ = self.run_main([
                "restart",
                "--swarm",
                "3",
                "--prefix",
                "atk",
                "--kind",
                "copilot",
            ])
            self.assertEqual(code, 0)
            summary = json.loads(out)
            self.assertEqual(summary["resumed"], "c1")
            create = fake.named("tab", "create")[0]
            self.assertNotIn("PI_AGENT_UNATTENDED=1", create)
            start = fake.named("agent", "start")[0]
            self.assertIn("--kind", start)
            self.assertEqual(start[start.index("--kind") + 1], "copilot")

            # The relaunched orchestrator is a brand new copilot process, so
            # it gets its own fresh --session-id, same as cmd_launch.
            sep = start.index("--")
            passthrough = start[sep + 1 :]
            self.assertIn("--session-id", passthrough)
            session_id = passthrough[passthrough.index("--session-id") + 1]
            self.assertEqual(uuid.UUID(session_id).version, 4)
            self.assertEqual(summary["session_id"], session_id)


class NewWorkerKindTests(DelegateTests):
    """Agy and Codex start as single-item workers with their own CLI setup."""

    def setUp(self) -> None:
        super().setUp()
        self.mock_agy_trust()

    def test_new_kind_start_argv_and_prompt(self) -> None:
        agy = herdr_queue_runner.build_agent_start_argv(
            name="agy-worker", pane="w:p1", model="gemini-test", kind="agy"
        )
        self.assertEqual(
            agy,
            ["agent", "start", "agy-worker", "--kind", "agy", "--pane", "w:p1",
             "--", "--mode", "accept-edits", "--model", "gemini-test"],
        )
        self.assertEqual(
            herdr_queue_runner.worker_prompt("iron-lb-example", kind="agy"),
            "/backlog-item --auto iron-lb-example",
        )

        codex = herdr_queue_runner.build_agent_start_argv(
            name="codex-worker", pane="w:p1", model="gpt-test", kind="codex",
            writable_roots=["/tmp/toolkit data", "/tmp/uv-cache"],
        )
        self.assertEqual(
            codex,
            ["agent", "start", "codex-worker", "--kind", "codex", "--pane", "w:p1",
             "--", "-c", "check_for_update_on_startup=false",
             "--approve-for-me", "--add-dir", "/tmp/toolkit data",
             "--add-dir", "/tmp/uv-cache", "--model", "gpt-test"],
        )
        self.assertEqual(
            herdr_queue_runner.worker_prompt("iron-lb-example", kind="codex"),
            "$backlog-item --auto iron-lb-example",
        )

    def test_new_kinds_reject_queues_before_herdr(self) -> None:
        fake = FakeHerdr()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            for kind in ("agy", "codex"):
                code, _, err = self.run_main(
                    ["launch", "--swarm", "2", "--prefix", "iron-lb", "--kind", kind]
                )
                self.assertEqual(code, 2)
                self.assertIn("single-item", err)
            self.assertEqual(fake.calls, [])

    def test_launch_new_kinds_uses_prepared_worktree(self) -> None:
        for kind in ("agy", "codex"):
            fake = FakeHerdr()
            with (
                mock.patch.object(herdr_queue_runner, "herdr", fake),
                mock.patch.object(
                    herdr_queue_runner, "prepare_worker_worktree", return_value="/tmp/item worktree"
                ) as prepare,
                mock.patch.object(
                    herdr_queue_runner, "codex_writable_roots", return_value=["/tmp/data"]
                ) as roots,
                mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
            ):
                code, out, _ = self.run_main(
                    ["launch", "--slug", "iron-lb-example", "--kind", kind]
                )
                self.assertEqual(code, 0)
                prepare.assert_called_once_with("iron-lb-example")
                self.assertEqual(roots.call_count, int(kind == "codex"))
                self.assertEqual(
                    fake.named("tab", "create")[0][2:4],
                    ["--cwd", "/tmp/item worktree"],
                )
                start = fake.named("agent", "start")[0]
                self.assertEqual(start[start.index("--kind") + 1], kind)
                self.assertEqual(
                    fake.named("agent", "prompt")[0][3],
                    herdr_queue_runner.worker_prompt("iron-lb-example", kind),
                )
                self.assertEqual(json.loads(out)["tab"], "w9:tN")

    def test_preparation_refuses_unknown_item_before_mutation(self) -> None:
        with (
            mock.patch.object(herdr_queue_runner, "resolve_backlog_item", return_value=None),
            mock.patch.object(herdr_queue_runner.subprocess, "run") as run,
        ):
            with self.assertRaises(herdr_queue_runner.RefusedError):
                herdr_queue_runner.prepare_worker_worktree("unknown-example")
            run.assert_not_called()

    def test_preparation_refuses_unsafe_item_before_mutation(self) -> None:
        with (
            mock.patch.object(
                herdr_queue_runner, "resolve_backlog_item", return_value={"id": "iron-lb-example"}
            ),
            mock.patch.object(
                herdr_queue_runner, "serial_safety", return_value=(False, "multiple repos")
            ),
            mock.patch.object(herdr_queue_runner.subprocess, "run") as run,
        ):
            with self.assertRaisesRegex(herdr_queue_runner.RefusedError, "multiple repos"):
                herdr_queue_runner.prepare_worker_worktree("iron-lb-example")
            run.assert_not_called()

    def test_preparation_bootstraps_exact_validated_worktree(self) -> None:
        worktree = Path("/tmp/repo-item-worktree")
        config = mock.Mock(repo=Path("/tmp/repo"), worktree_path=worktree)
        result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=json.dumps({"worktree_path": str(worktree)}),
            stderr="",
        )
        with (
            mock.patch.object(
                herdr_queue_runner, "resolve_backlog_item", return_value={"id": "iron-lb-example"}
            ),
            mock.patch.object(herdr_queue_runner, "serial_safety", return_value=(True, None)),
            mock.patch.object(herdr_queue_runner, "resolve_worktree_config", return_value=config),
            mock.patch.object(herdr_queue_runner.subprocess, "run", return_value=result) as run,
        ):
            self.assertEqual(
                herdr_queue_runner.prepare_worker_worktree("iron-lb-example"),
                str(worktree),
            )
            args, kwargs = run.call_args
            self.assertEqual(args[0][-3:], ["worktree", "iron-lb-example", "--json"])
            self.assertEqual(kwargs["cwd"], "/tmp/repo")

        mismatched = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=json.dumps({"worktree_path": "/tmp/other"}),
            stderr="",
        )
        with (
            mock.patch.object(
                herdr_queue_runner, "resolve_backlog_item", return_value={"id": "iron-lb-example"}
            ),
            mock.patch.object(herdr_queue_runner, "serial_safety", return_value=(True, None)),
            mock.patch.object(herdr_queue_runner, "resolve_worktree_config", return_value=config),
            mock.patch.object(herdr_queue_runner.subprocess, "run", return_value=mismatched),
        ):
            with self.assertRaisesRegex(herdr_queue_runner.RefusedError, "expected"):
                herdr_queue_runner.prepare_worker_worktree("iron-lb-example")

    def test_codex_roots_follow_runtime_paths(self) -> None:
        cache = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="/tmp/custom uv cache\n", stderr=""
        )
        with (
            mock.patch.object(herdr_queue_runner.subprocess, "run", return_value=cache),
            mock.patch.object(
                herdr_queue_runner.agent_toolkit_paths, "path_for",
                return_value=Path("/tmp/toolkit/data/backlog"),
            ),
            mock.patch.object(
                herdr_queue_runner.cli_common, "state_dir", return_value=Path("/tmp/xdg-state")
            ),
        ):
            self.assertEqual(
                herdr_queue_runner.codex_writable_roots(),
                ["/tmp/toolkit/data", "/tmp/xdg-state/agent-toolkit", "/tmp/custom uv cache"],
            )

    def test_explicit_cwd_rejected_for_new_kinds(self) -> None:
        fake = FakeHerdr()
        with mock.patch.object(herdr_queue_runner, "herdr", fake):
            code, _, err = self.run_main(
                ["launch", "--slug", "iron-lb-example", "--kind", "codex",
                 "--cwd", "/tmp/other-repo"]
            )
            self.assertEqual(code, 2)
            self.assertIn("omit --cwd", err)
            self.assertEqual(fake.calls, [])


class FakeClaimsLookup:
    """Fake BacklogClaimLookup for testing readiness selection."""

    def __init__(self, ready: list[dict[str, object]] | None = None) -> None:
        self.ready = list(ready or [])

    def in_progress_items(self) -> list[dict[str, object]]:
        return []

    def ready_items(self, prefix: str | None = None) -> list[dict[str, object]]:
        if prefix is not None:
            return [
                item
                for item in self.ready
                if str(item.get("id", "")).startswith(prefix)
            ]
        return list(self.ready)

    def claim_info(self, slug: str) -> None:
        return None

    def get_item(self, slug: str) -> None:
        return None


class QueueFacadeTests(unittest.TestCase):
    """Unit tests for select_ready, build_launch_plan, and ready_slugs."""

    def test_select_ready_unscoped(self) -> None:
        fake = FakeClaimsLookup([
            {"id": "atk-one", "status": "open"},
            {"id": "iron-lb-two", "status": "open"},
        ])
        items = herdr_queue_runner.select_ready(None, fake)
        self.assertEqual([i["id"] for i in items], ["atk-one", "iron-lb-two"])

    def test_select_ready_prefix_scoped(self) -> None:
        fake = FakeClaimsLookup([
            {"id": "atk-one", "status": "open"},
            {"id": "iron-lb-two", "status": "open"},
            {"id": "atk-three", "status": "open"},
        ])
        items = herdr_queue_runner.select_ready("atk", fake)
        self.assertEqual([i["id"] for i in items], ["atk-one", "atk-three"])

    def test_select_ready_empty(self) -> None:
        fake = FakeClaimsLookup([])
        items = herdr_queue_runner.select_ready("iron-lb", fake)
        self.assertEqual(items, [])

    def test_ready_slugs_with_claims(self) -> None:
        fake = FakeClaimsLookup([
            {"id": "atk-one", "status": "open"},
            {"id": "atk-two", "status": "open"},
        ])
        slugs = herdr_queue_runner.ready_slugs(fake)
        self.assertEqual(slugs, ["atk-one", "atk-two"])

    def test_build_launch_plan_pi(self) -> None:
        items = [
            {"id": "atk-one", "status": "open"},
            {"id": "atk-two", "status": "open"},
        ]
        plan = herdr_queue_runner.build_launch_plan(items, kind="pi", cwd="/workspace")
        self.assertEqual(len(plan), 2)
        self.assertEqual(
            plan[0],
            [
                "tab",
                "create",
                "--cwd",
                "/workspace",
                "--label",
                "atk-one",
                "--env",
                "PI_AGENT_UNATTENDED=1",
                "--no-focus",
            ],
        )
        self.assertEqual(
            plan[1],
            [
                "tab",
                "create",
                "--cwd",
                "/workspace",
                "--label",
                "atk-two",
                "--env",
                "PI_AGENT_UNATTENDED=1",
                "--no-focus",
            ],
        )

    def test_build_launch_plan_copilot(self) -> None:
        items = [{"id": "iron-lb-one", "status": "open"}]
        plan = herdr_queue_runner.build_launch_plan(
            items, kind="copilot", cwd="/custom/dir"
        )
        self.assertEqual(len(plan), 1)
        self.assertEqual(
            plan[0],
            [
                "tab",
                "create",
                "--cwd",
                "/custom/dir",
                "--label",
                "iron-lb-one",
                "--no-focus",
            ],
        )
        self.assertNotIn("--env", plan[0])


class AgyPromptReceiptTests(DelegateTests):
    """Confirm prompt receipt after launch for agy workers."""

    def setUp(self) -> None:
        super().setUp()
        self.mock_agy_trust()

    def test_agy_prompt_receipt_immediate(self) -> None:
        fake = FakeHerdr()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(
                herdr_queue_runner, "prepare_worker_worktree", return_value="/tmp/item"
            ),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, err = self.run_main(
                ["launch", "--slug", "iron-lb-example", "--kind", "agy"]
            )
            self.assertEqual(code, 0)
            self.assertEqual(len(fake.named("agent", "prompt")), 1)
            self.assertTrue(len(fake.named("pane", "read")) >= 1)

    def test_agy_prompt_receipt_retried_after_initial_drop(self) -> None:
        fake = FakeHerdr(
            pane_read_script=[
                "banner only: ✓ 3s · done",
                "/backlog-item --auto iron-lb-example",
            ]
        )
        clock = [100.0]
        def sleep(_s: float) -> None:
            clock[0] += 10.0

        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(
                herdr_queue_runner, "prepare_worker_worktree", return_value="/tmp/item"
            ),
            mock.patch.object(herdr_queue_runner.time, "monotonic", lambda: clock[0]),
            mock.patch.object(herdr_queue_runner.time, "sleep", sleep),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, err = self.run_main(
                ["launch", "--slug", "iron-lb-example", "--kind", "agy"]
            )
            self.assertEqual(code, 0)
            # Re-sent once when initial poll did not find prompt
            self.assertEqual(len(fake.named("agent", "prompt")), 2)
            self.assertEqual(len(fake.named("pane", "read")), 2)

    def test_agy_prompt_receipt_exhaustion_fails_loudly(self) -> None:
        fake = FakeHerdr(
            pane_read_script=[
                "banner only: ✓ 3s · done",
                "still no prompt here",
            ]
        )
        clock = [100.0]
        def sleep(_s: float) -> None:
            clock[0] += 10.0

        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(
                herdr_queue_runner, "prepare_worker_worktree", return_value="/tmp/item"
            ),
            mock.patch.object(herdr_queue_runner.time, "monotonic", lambda: clock[0]),
            mock.patch.object(herdr_queue_runner.time, "sleep", sleep),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, err = self.run_main(
                ["launch", "--slug", "iron-lb-example", "--kind", "agy"]
            )
            self.assertEqual(code, 1)
            self.assertIn("prompt was not received", err)
            self.assertIn("tab w9:tN", err)
            self.assertIn("pane w9:pN", err)
            # Re-sent once before giving up
            self.assertEqual(len(fake.named("agent", "prompt")), 2)

    def test_agy_prompt_receipt_detects_working_status_without_resend(self) -> None:
        fake = FakeHerdr(
            pane_read_script=["banner only: ✓ 3s · done"],
            agents=[{"name": "iron-lb-example", "agent_status": "working"}],
        )
        clock = [100.0]
        def sleep(_s: float) -> None:
            clock[0] += 10.0

        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(
                herdr_queue_runner, "prepare_worker_worktree", return_value="/tmp/item"
            ),
            mock.patch.object(herdr_queue_runner.time, "monotonic", lambda: clock[0]),
            mock.patch.object(herdr_queue_runner.time, "sleep", sleep),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, err = self.run_main(
                ["launch", "--slug", "iron-lb-example", "--kind", "agy"]
            )
            self.assertEqual(code, 0)
            # The agent is working, so no resend is performed
            self.assertEqual(len(fake.named("agent", "prompt")), 1)
            self.assertEqual(len(fake.named("agent", "list")), 1)


class ProbeSubcommandTests(DelegateTests):
    """Subcommand `probe --kind <kind>` verifies agent readiness and closes the scratch tab."""

    def setUp(self) -> None:
        super().setUp()
        self.mock_agy_trust()

    def test_probe_default_cwd_is_temp_dir_and_removed(self) -> None:
        fake = FakeHerdr()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, err = self.run_main(["probe", "--kind", "pi"])
            self.assertEqual(code, 0)
            tab_create = fake.named("tab", "create")
            self.assertEqual(len(tab_create), 1)
            cwd_arg = tab_create[0][3]
            self.assertIn("herdr-probe-", cwd_arg)
            # Temp dir was removed in finally
            self.assertFalse(os.path.exists(cwd_arg))

    def test_probe_refuses_cwd_inside_git_repo(self) -> None:
        fake = FakeHerdr()
        repo_dir = str(Path(__file__).resolve().parent)
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, err = self.run_main(
                ["probe", "--kind", "codex", "--cwd", repo_dir]
            )
            self.assertEqual(code, 1)
            self.assertIn("cannot be inside a git repository", err)
            # Refused before any herdr call
            self.assertEqual(fake.calls, [])

    def test_probe_success_all_kinds(self) -> None:
        for kind in ("pi", "copilot", "agy", "codex"):
            fake = FakeHerdr()
            with (
                mock.patch.object(herdr_queue_runner, "herdr", fake),
                mock.patch.object(
                    herdr_queue_runner, "codex_writable_roots", return_value=["/tmp/data"]
                ),
                mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
                mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
            ):
                code, out, err = self.run_main(["probe", "--kind", kind])
                self.assertEqual(code, 0)
                self.assertIn(f"probe {kind}: PASS", out)
                self.assertEqual(len(fake.named("tab", "create")), 1)
                self.assertEqual(len(fake.named("agent", "start")), 1)
                self.assertEqual(len(fake.named("agent", "prompt")), 1)
                # Tab is always closed on completion
                self.assertEqual(len(fake.named("tab", "close")), 1)
                self.assertEqual(fake.named("tab", "close")[0][2], "w9:tN")

    def test_probe_failure_reports_fail_and_closes_tab(self) -> None:
        fake = FakeHerdr(
            pane_read_script=[
                "never received prompt",
                "still never received",
            ]
        )
        clock = [100.0]
        def sleep(_s: float) -> None:
            clock[0] += 10.0

        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.time, "monotonic", lambda: clock[0]),
            mock.patch.object(herdr_queue_runner.time, "sleep", sleep),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, err = self.run_main(["probe", "--kind", "agy"])
            self.assertEqual(code, 1)
            self.assertIn("probe agy: FAIL", err)
            # Tab is still closed on failure!
            self.assertEqual(len(fake.named("tab", "close")), 1)
            self.assertEqual(fake.named("tab", "close")[0][2], "w9:tN")


class AgyTrustWiringTests(DelegateTests):
    """The delegate auto-trusts the resolved worktree/scratch dir before agy starts."""

    def test_launch_agy_trusts_resolved_worktree(self) -> None:
        fake = FakeHerdr()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(
                herdr_queue_runner, "prepare_worker_worktree", return_value="/tmp/item worktree"
            ),
            mock.patch.object(herdr_queue_runner.agy_workspace_trust, "prune_trusted"),
            mock.patch.object(
                herdr_queue_runner.agy_workspace_trust, "ensure_trusted"
            ) as ensure,
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _, _ = self.run_main(
                ["launch", "--slug", "iron-lb-example", "--kind", "agy"]
            )
            self.assertEqual(code, 0)
            ensure.assert_called_once_with("/tmp/item worktree")

    def test_probe_agy_trusts_then_removes_scratch_dir(self) -> None:
        fake = FakeHerdr()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.agy_workspace_trust, "prune_trusted"),
            mock.patch.object(
                herdr_queue_runner.agy_workspace_trust, "ensure_trusted"
            ) as ensure,
            mock.patch.object(
                herdr_queue_runner.agy_workspace_trust, "remove_trusted"
            ) as remove,
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, _ = self.run_main(["probe", "--kind", "agy"])
            self.assertEqual(code, 0)
            self.assertIn("probe agy: PASS", out)
            ensure.assert_called_once()
            remove.assert_called_once()
            self.assertEqual(ensure.call_args.args[0], remove.call_args.args[0])

    def test_launch_agy_trust_failure_is_a_refusal(self) -> None:
        fake = FakeHerdr()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(
                herdr_queue_runner, "prepare_worker_worktree", return_value="/tmp/item worktree"
            ),
            mock.patch.object(herdr_queue_runner.agy_workspace_trust, "prune_trusted"),
            mock.patch.object(
                herdr_queue_runner.agy_workspace_trust,
                "ensure_trusted",
                side_effect=herdr_queue_runner.agy_workspace_trust.TrustSettingsError(
                    "bad shape"
                ),
            ),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _, err = self.run_main(
                ["launch", "--slug", "iron-lb-example", "--kind", "agy"]
            )
            self.assertEqual(code, 1)
            self.assertIn("[herdr_queue_runner]", err)
            self.assertIn("bad shape", err)
            # Refused before any herdr call
            self.assertEqual(fake.calls, [])

    def test_probe_cleanup_failure_warns_without_masking_pass(self) -> None:
        fake = FakeHerdr()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.agy_workspace_trust, "prune_trusted"),
            mock.patch.object(herdr_queue_runner.agy_workspace_trust, "ensure_trusted"),
            mock.patch.object(
                herdr_queue_runner.agy_workspace_trust,
                "remove_trusted",
                side_effect=herdr_queue_runner.agy_workspace_trust.TrustSettingsError(
                    "disk gone"
                ),
            ),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, err = self.run_main(["probe", "--kind", "agy"])
            self.assertEqual(code, 0)
            self.assertIn("probe agy: PASS", out)
            self.assertIn("failed to untrust probe dir", err)

    def test_launch_agy_prunes_vanished_entries(self) -> None:
        """A launch prunes a vanished trusted entry and keeps live ones."""
        fake = FakeHerdr()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            live = root / "live"
            live.mkdir()
            settings = root / "settings.json"
            settings.write_text(
                json.dumps(
                    {"trustedWorkspaces": [str(root / "vanished"), str(live)]}
                ),
                encoding="utf-8",
            )
            with (
                mock.patch.object(herdr_queue_runner, "herdr", fake),
                mock.patch.object(
                    herdr_queue_runner,
                    "prepare_worker_worktree",
                    return_value="/tmp/item worktree",
                ),
                mock.patch.object(
                    herdr_queue_runner.agy_workspace_trust,
                    "settings_path",
                    return_value=settings,
                ),
                mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
                mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
            ):
                code, _, _ = self.run_main(
                    ["launch", "--slug", "iron-lb-example", "--kind", "agy"]
                )
                self.assertEqual(code, 0)
                data = json.loads(settings.read_text(encoding="utf-8"))
                # The vanished entry is gone; the live one and the new worktree remain.
                self.assertEqual(
                    data["trustedWorkspaces"], [str(live), "/tmp/item worktree"]
                )

    def test_probe_agy_trust_failure_is_clean_failure(self) -> None:
        """A TrustSettingsError during probe surfaces as a clean FAIL, never a traceback."""
        fake = FakeHerdr()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.agy_workspace_trust, "prune_trusted"),
            mock.patch.object(
                herdr_queue_runner.agy_workspace_trust,
                "ensure_trusted",
                side_effect=herdr_queue_runner.agy_workspace_trust.TrustSettingsError(
                    "bad shape"
                ),
            ),
            mock.patch.object(herdr_queue_runner.agy_workspace_trust, "remove_trusted"),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, err = self.run_main(["probe", "--kind", "agy"])
            self.assertEqual(code, 1)
            self.assertIn("probe agy: FAIL", err)
            self.assertIn("bad shape", err)
            self.assertNotIn("Traceback", err)
            # ensure_trusted failed before any tab was created
            self.assertEqual(fake.calls, [])

    def test_launch_surfaces_trust_prompt_as_distinct_refusal(self) -> None:
        """The upgraded trust-prompt refusal actually reaches the CLI (integration)."""

        def fake(argv: list[str]) -> dict[str, object]:
            if argv[0] == "tab" and argv[1] == "create":
                return {
                    "result": {
                        "root_pane": {"pane_id": "w9:pN"},
                        "tab": {"tab_id": "w9:tN"},
                    }
                }
            if argv[0] == "agent" and argv[1] == "start":
                raise herdr_queue_runner.RefusedError(
                    "blocked during startup", code="agent_not_ready"
                )
            if argv[0] == "pane" and argv[1] == "read":
                return {
                    "result": {
                        "text": "Do you trust the contents of this project? (y/N)"
                    }
                }
            return {"result": {}}

        with (
            mock.patch.object(herdr_queue_runner, "herdr", side_effect=fake),
            mock.patch.object(
                herdr_queue_runner,
                "prepare_worker_worktree",
                return_value="/tmp/item worktree",
            ),
            mock.patch.object(herdr_queue_runner.agy_workspace_trust, "prune_trusted"),
            mock.patch.object(herdr_queue_runner.agy_workspace_trust, "ensure_trusted"),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _, err = self.run_main(
                ["launch", "--slug", "iron-lb-example", "--kind", "agy"]
            )
            self.assertEqual(code, 1)
            self.assertIn("workspace-trust prompt", err)
            # Wording test: agy's exact workspace-trust prompt is what the code detects.
            self.assertIn("Do you trust the contents of this project?", err)

    def test_probe_surfaces_trust_prompt_as_distinct_failure(self) -> None:
        """Probe's own agent-start path applies the same trust-prompt upgrade."""

        def fake(argv: list[str]) -> dict[str, object]:
            if argv[0] == "tab" and argv[1] == "create":
                return {
                    "result": {
                        "root_pane": {"pane_id": "w9:pN"},
                        "tab": {"tab_id": "w9:tN"},
                    }
                }
            if argv[0] == "agent" and argv[1] == "start":
                raise herdr_queue_runner.RefusedError(
                    "blocked during startup", code="agent_not_ready"
                )
            if argv[0] == "pane" and argv[1] == "read":
                return {
                    "result": {
                        "text": "Do you trust the contents of this project? (y/N)"
                    }
                }
            return {"result": {}}

        with (
            mock.patch.object(herdr_queue_runner, "herdr", side_effect=fake),
            mock.patch.object(herdr_queue_runner.agy_workspace_trust, "prune_trusted"),
            mock.patch.object(herdr_queue_runner.agy_workspace_trust, "ensure_trusted"),
            mock.patch.object(herdr_queue_runner.agy_workspace_trust, "remove_trusted"),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _, err = self.run_main(["probe", "--kind", "agy"])
            self.assertEqual(code, 1)
            self.assertIn("probe agy: FAIL", err)
            self.assertIn("workspace-trust prompt", err)
            # Wording test: agy's exact workspace-trust prompt is what the code detects.
            self.assertIn("Do you trust the contents of this project?", err)


class TrustPromptRefusalTests(unittest.TestCase):
    """agent_not_ready + the trust dialog surfaces as a distinct refusal."""

    def test_non_agent_not_ready_passes_through(self) -> None:
        exc = herdr_queue_runner.RefusedError("blocked", code="timeout")
        out = herdr_queue_runner.trust_prompt_refusal(pane="p", kind="agy", exc=exc)
        self.assertIs(out, exc)

    def test_non_agy_passes_through(self) -> None:
        exc = herdr_queue_runner.RefusedError("blocked", code="agent_not_ready")
        out = herdr_queue_runner.trust_prompt_refusal(pane="p", kind="pi", exc=exc)
        self.assertIs(out, exc)

    def test_trust_prompt_upgraded(self) -> None:
        exc = herdr_queue_runner.RefusedError("blocked", code="agent_not_ready")
        with mock.patch.object(
            herdr_queue_runner,
            "read_pane_text",
            return_value="Do you trust the contents of this project? (y/n)",
        ):
            out = herdr_queue_runner.trust_prompt_refusal(pane="p", kind="agy", exc=exc)
        self.assertIn("workspace-trust prompt", str(out))
        self.assertEqual(out.code, "agent_not_ready")

    def test_pane_without_prompt_passes_through(self) -> None:
        exc = herdr_queue_runner.RefusedError("blocked", code="agent_not_ready")
        with mock.patch.object(
            herdr_queue_runner, "read_pane_text", return_value="some other startup error"
        ):
            out = herdr_queue_runner.trust_prompt_refusal(pane="p", kind="agy", exc=exc)
        self.assertIs(out, exc)

    def test_pane_read_failure_falls_through(self) -> None:
        exc = herdr_queue_runner.RefusedError("blocked", code="agent_not_ready")
        with mock.patch.object(
            herdr_queue_runner,
            "read_pane_text",
            side_effect=herdr_queue_runner.RefusedError("pane read failed"),
        ):
            out = herdr_queue_runner.trust_prompt_refusal(pane="p", kind="agy", exc=exc)
        self.assertIs(out, exc)


class AgyLoginCheckTests(unittest.TestCase):
    """check_agy_login enforces valid auth and catches logged-out cli.log state."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_missing_token_file_raises_refusal(self) -> None:
        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            herdr_queue_runner.check_agy_login(config_dir=self.tmp)
        self.assertIn("agy is not logged in", str(ctx.exception))
        self.assertIn("antigravity-oauth-token missing", str(ctx.exception))

    def test_empty_token_file_raises_refusal(self) -> None:
        token_file = self.tmp / "antigravity-oauth-token"
        token_file.write_text("{}", encoding="utf-8")
        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            herdr_queue_runner.check_agy_login(config_dir=self.tmp)
        self.assertIn("empty or invalid", str(ctx.exception))

    def test_malformed_json_token_file_raises_refusal(self) -> None:
        token_file = self.tmp / "antigravity-oauth-token"
        token_file.write_text("not json", encoding="utf-8")
        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            herdr_queue_runner.check_agy_login(config_dir=self.tmp)
        self.assertIn("cannot read agy token file", str(ctx.exception))

    def test_cli_log_unresolved_not_logged_in_raises_refusal(self) -> None:
        token_file = self.tmp / "antigravity-oauth-token"
        token_file.write_text(json.dumps({"token": "xyz"}), encoding="utf-8")
        log_file = self.tmp / "cli.log"
        log_file.write_text("Error: You are not logged into Antigravity\n", encoding="utf-8")
        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            herdr_queue_runner.check_agy_login(config_dir=self.tmp)
        self.assertIn("authentication failure", str(ctx.exception))

    def test_cli_log_resolved_after_not_logged_in_passes(self) -> None:
        token_file = self.tmp / "antigravity-oauth-token"
        token_file.write_text(json.dumps({"token": "xyz"}), encoding="utf-8")
        log_file = self.tmp / "cli.log"
        log_file.write_text(
            "Error: You are not logged into Antigravity\n"
            "OAuth authenticated successfully\n",
            encoding="utf-8",
        )
        herdr_queue_runner.check_agy_login(config_dir=self.tmp)

    def test_valid_token_and_no_errors_passes(self) -> None:
        token_file = self.tmp / "antigravity-oauth-token"
        token_file.write_text(json.dumps({"token": "xyz"}), encoding="utf-8")
        herdr_queue_runner.check_agy_login(config_dir=self.tmp)


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
