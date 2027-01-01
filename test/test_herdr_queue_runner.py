#!/usr/bin/env python3
"""Tests for herdr_queue_runner.py. Run with: python3 test_herdr_queue_runner.py

The script's source of truth is this repo (the origin repo's copy was retired in the
cutover; the live ~/.agent-toolkit/scripts symlink points here). Everything is
tested in process: herdr is faked at the module's herdr() boundary, and
worktree setup subprocesses are mocked. Nothing here reaches the real herdr
socket or mutates a real worktree, so the conftest sandbox needs no marking.

Covered: the CLI contract (help, usage errors), the launch-path failure
cleanup and agent-start retry, and prompt-contract exact-match.
"""

import io
import argparse
import contextlib
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from collections.abc import Callable
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402
import agent_toolkit_paths  # noqa: E402
import herdr_queue_runner
import worker_policy  # noqa: E402
from pytest_shim import pytest  # noqa: E402


class FakeHerdr:
    """Stands in for the herdr binary: records argv, answers canned JSON.

    It also stands in for agy itself where the launch path reads agy's own
    state: every `agent prompt` appends a record to agy's submission history,
    in the workspace the tab was created for, exactly as agy does. That is an
    external boundary (a file agy writes), not a helper this code owns, which
    is what lets the launch tests exercise the real reader.
    """

    def __init__(
        self,
        tabs: list[dict[str, str]] | None = None,
        agents: list[dict[str, str]] | None = None,
        agent_list_script: list[list[dict[str, str]]] | None = None,
        agent_get: dict[str, object] | None = None,
        pane_text: str | None = None,
        pane_read_script: list[str] | None = None,
        record_history: bool = True,
        on_prompt: Callable[[str], None] | None = None,
    ) -> None:
        self.tabs = list(tabs or [])
        self.agents = list(agents or [])
        # Consumed in order by `agent list` before falling back to self.agents.
        self.agent_list_script = list(agent_list_script or [])
        self.agent_get = agent_get
        self.pane_text = pane_text
        self.pane_read_script = (
            list(pane_read_script) if pane_read_script is not None else None
        )
        self.record_history = record_history
        self.on_prompt = on_prompt
        self.cwd: str | None = None
        self.calls: list[list[str]] = []

    def write_history(self, prompt: str, workspace: str | None = None) -> None:
        """Append one agy submission record (agy's own file, its own format)."""
        record = {
            "display": prompt,
            "timestamp": 0,
            "workspace": workspace if workspace is not None else (self.cwd or ""),
        }
        path = agy_history_file()
        # agy creates its own config dir; a test class that skips the shared
        # fixture reset must still get a writable history file.
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("ab") as handle:
            handle.write(json.dumps(record).encode("utf-8") + b"\n")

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
        if head == ("agent", "get"):
            return self.agent_get if self.agent_get is not None else {"result": {}}
        if head == ("tab", "create"):
            self.cwd = argv[argv.index("--cwd") + 1]
            return {
                "result": {
                    "root_pane": {"pane_id": "w9:pN"},
                    "tab": {"tab_id": "w9:tN"},
                }
            }
        if head in (("agent", "start"), ("agent", "prompt")):
            if head == ("agent", "start"):
                self.agents = [*self.agents, {"name": argv[2]}]
            elif self.on_prompt is not None:
                self.on_prompt(argv[3])
            elif self.record_history:
                self.write_history(argv[3])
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


def pi_probe_session() -> Path:
    """The pi session file the canned `agent get` hands to the probe."""
    return Path.home() / ".pi" / "agent" / "sessions" / "probe-session.jsonl"


def pi_agent_get_response(path: Path | None = None) -> dict[str, object]:
    return {
        "result": {
            "agent": {
                "agent_status": "working",
                "agent_session": {
                    "agent": "pi",
                    "kind": "path",
                    "value": str(path or pi_probe_session()),
                },
            }
        }
    }


def write_pi_probe_prompt(prompt: str) -> None:
    path = pi_probe_session()
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "type": "message",
        "message": {
            "role": "user",
            "content": [{"type": "text", "text": prompt}],
        },
    }
    with path.open("ab") as handle:
        handle.write(json.dumps(record).encode("utf-8") + b"\n")


def write_copilot_probe_prompt(prompt: str, session_id: str) -> None:
    path = herdr_queue_runner.copilot_session_dir() / session_id / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as handle:
        handle.write(
            json.dumps({"type": "user.message", "data": {"content": prompt}}).encode(
                "utf-8"
            )
            + b"\n"
        )


def write_codex_probe_prompt(prompt: str, cwd: str) -> None:
    path = (
        Path(os.environ["CODEX_HOME"])
        / "sessions"
        / "2026"
        / "12"
        / "08"
        / "rollout-probe.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {"type": "session_meta", "payload": {"id": "probe", "cwd": cwd}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": prompt}],
            },
        },
    ]
    with path.open("wb") as handle:
        for record in records:
            handle.write(json.dumps(record).encode("utf-8") + b"\n")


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


def start_launch_gate_stubs(case: unittest.TestCase) -> None:
    """Stand in for the item lookup and worker gate in launch tests about
    something else. An unpatched lookup finds no item in the sandboxed store,
    which the gate now refuses. ``no_worker`` items still go through the real
    gate (it decides them before touching git); tests of the gate itself
    patch these explicitly, which overrides the stubs.
    """
    real = herdr_queue_runner.worker_safety

    def gate(item: dict[str, object], **_kwargs: object) -> tuple[bool, str | None]:
        if item.get("no_worker"):
            return real(item)
        return True, None

    for target, side_effect in (
        ("resolve_backlog_item", lambda slug, *_a, **_k: {"id": slug}),
        ("worker_safety", gate),
    ):
        patcher = mock.patch.object(herdr_queue_runner, target, side_effect=side_effect)
        patcher.start()
        case.addCleanup(patcher.stop)


def clear_launcher_identity() -> None:
    """Keep inherited Claude/Copilot ids from steering launcher tests."""
    for key in ("COPILOT_AGENT_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        os.environ.pop(key, None)


def run_launch(fake: Callable[[list[str]], dict[str, object]]) -> int:
    """Run ``launch --slug atk-example`` with herdr faked; return exit code."""
    with (
        mock.patch.object(herdr_queue_runner, "herdr", fake),
        mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
        mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        mock.patch.object(
            herdr_queue_runner, "resolve_backlog_item", return_value={"id": "atk-example"}
        ),
        mock.patch.object(herdr_queue_runner, "worker_safety", return_value=(True, None)),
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


def copilot_acp_result(*models: str) -> dict[str, object]:
    """A ``session/new`` result object shaped like the real one.

    Captured from Copilot CLI 1.0.120 (2026-12-09); ``auto`` appears twice there
    (a plain picker entry plus a policy-annotated one), which is what makes the
    dedupe worth proving.
    """
    entries: list[dict[str, object]] = []
    for model in models:
        entries.append({"modelId": model, "name": model})
        if model == "auto":
            entries.append(
                {
                    "modelId": model,
                    "name": model,
                    "_meta": {"copilotEnablement": "enabled"},
                }
            )
    return {
        "sessionId": "00000000-0000-4000-8000-000000000000",
        "models": {"currentModelId": "auto", "availableModels": entries},
    }


_FAKE_ACP_COPILOT = """#!/usr/bin/env python3
\"\"\"A fake `copilot --acp`: records the requests it receives, answers them.\"\"\"
import json
import os
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
RECORDED = HERE / "recorded.json"
MODELS = json.loads((HERE / "models.json").read_text())

(HERE / "pid.json").write_text(json.dumps({"pid": os.getpid()}))


def record(entry):
    entries = json.loads(RECORDED.read_text())
    entries.append(entry)
    RECORDED.write_text(json.dumps(entries))


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    request = json.loads(line)
    record(
        {
            "id": request.get("id"),
            "method": request.get("method"),
            "env": sorted(os.environ),
            "cwd": os.getcwd(),
        }
    )
    if request.get("id") == 1:
        response = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}}
    else:
        response = {
            "jsonrpc": "2.0",
            "id": request.get("id"),
            "result": {
                "sessionId": "00000000-0000-4000-8000-000000000000",
                "models": {
                    "currentModelId": MODELS[0],
                    "availableModels": [
                        {"modelId": model, "name": model} for model in MODELS
                    ],
                },
            },
        }
    sys.stdout.write(json.dumps(response) + "\\n")
    sys.stdout.flush()
"""


class FakeAcpProcess:
    """An in-memory stand-in for a `copilot --acp` child.

    The driver reads stdout through a pump thread and writes to stdin, so a
    scripted StringIO pair exercises the whole exchange -- and every stream
    classification branch -- without a process or a wall-clock wait.
    """

    def __init__(self, lines: list[str], *, hang: bool = False) -> None:
        self.stdin = io.StringIO()
        self.stdout = io.StringIO("".join(line + "\n" for line in lines))
        self.hang = hang
        self.killed = False
        self.waits = 0

    def wait(self, timeout: float | None = None) -> int:
        self.waits += 1
        if self.hang and not self.killed:
            raise subprocess.TimeoutExpired(["copilot", "--acp"], timeout or 0)
        return 0

    def kill(self) -> None:
        self.killed = True


def acp_line(**fields: object) -> str:
    """One JSON-RPC line for FakeAcpProcess."""
    return json.dumps(fields)


def write_fake_acp_copilot(
    *,
    base: str,
    models: tuple[str, ...],
) -> Path:
    """Write an executable fake ``copilot`` into ``base``; return its path."""
    directory = Path(base)
    (directory / "recorded.json").write_text("[]", encoding="utf-8")
    (directory / "models.json").write_text(json.dumps(list(models)), encoding="utf-8")
    script = directory / "copilot"
    script.write_text(_FAKE_ACP_COPILOT, encoding="utf-8")
    script.chmod(0o755)
    return script


class LaunchFailureCleanupTests(unittest.TestCase):
    """The tab create -> agent start window.

    A failed ``agent start`` (e.g. agent_name_taken) must not leave the
    freshly created tab behind: the caller created it solely for this agent,
    and herdr leaves pane cleanup to the caller on that error, so nobody else
    will close it -- the contentless unknown-status tab seen after a failed
    2026-09-07 launch.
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


class LaunchGateTests(unittest.TestCase):
    """``check_launchable`` with the real ``worker_safety``: only git and the
    config file are faked. The slug never decides the outcome."""

    def setUp(self) -> None:
        import work_tracker_impl

        self.impl = work_tracker_impl
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.config = self.tmp / "config.json"
        self.config.write_text('{"worker_unsafe_repos": ["harness-repo"]}')
        for target, kwargs in (
            ("backlog_config_path", {"return_value": self.config}),
            (
                "_repo_name_for_path",
                {"side_effect": lambda path: path.split("/")[2] if path.startswith("/r/") else None},
            ),
        ):
            patcher = mock.patch.object(work_tracker_impl, target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(
            herdr_queue_runner.foreman_authority, "foreman_dir", return_value=self.tmp
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _launchable(self, item: dict[str, object] | None, slug: str = "any-name") -> None:
        with mock.patch.object(herdr_queue_runner, "resolve_backlog_item", return_value=item):
            herdr_queue_runner.check_launchable(slug=slug)

    @staticmethod
    def _item(*paths: str) -> dict[str, object]:
        return {"id": "any-name", "related_files": [{"path": p} for p in paths]}

    def test_brief_without_budget_refuses_naming_resolved_id_file(self) -> None:
        item = self._item("/r/agent-toolkit/x.py")
        (self.tmp / "any-name-brief.md").write_text("brief\n")
        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            self._launchable(item, slug="1")
        self.assertIn("any-name-size-budget.json", str(ctx.exception))
        self.assertEqual(ctx.exception.state, herdr_queue_runner.QueueState.PRECONDITION)

    def test_brief_with_budget_is_launchable(self) -> None:
        item = self._item("/r/agent-toolkit/x.py")
        brief = self.tmp / "any-name-brief.md"
        budget = self.tmp / "any-name-size-budget.json"
        brief.write_text("brief\n")
        budget.write_text("{}\n")
        self._launchable(item, slug="1")
        budget.unlink()
        with self.assertRaises(herdr_queue_runner.RefusedError):
            self._launchable(item, slug="1")

    def test_no_brief_is_launchable(self) -> None:
        item = self._item("/r/agent-toolkit/x.py")
        self._launchable(item)
        (self.tmp / "any-name-brief.md").write_text("brief\n")
        with self.assertRaises(herdr_queue_runner.RefusedError):
            self._launchable(item)

    def test_an_item_in_a_listed_repo_is_refused_whatever_its_slug(self) -> None:
        with self.assertRaisesRegex(herdr_queue_runner.RefusedError, "worker_unsafe_repos"):
            self._launchable(self._item("/r/harness-repo/x.py"))

    def test_an_item_in_one_unlisted_repo_is_launchable(self) -> None:
        self._launchable(self._item("/r/agent-toolkit/x.py", "/r/agent-toolkit/y.py"))

    def test_multi_repo_unresolvable_and_unknown_items_are_refused(self) -> None:
        for item, pattern in (
            (self._item("/r/agent-toolkit/x.py", "/r/iron-logbook/y.py"), "multiple"),
            (self._item("/elsewhere/x.py"), "cannot resolve"),
            (None, "no backlog item"),
        ):
            with self.subTest(pattern=pattern):
                with self.assertRaisesRegex(herdr_queue_runner.RefusedError, pattern):
                    self._launchable(item)

    def test_a_malformed_config_refuses_instead_of_reading_as_empty(self) -> None:
        self.config.write_text('{"worker_unsafe_repos": "harness-repo"}')
        with self.assertRaisesRegex(herdr_queue_runner.RefusedError, "worker_unsafe_repos"):
            self._launchable(self._item("/r/agent-toolkit/x.py"))


class AgentStartRetryTests(unittest.TestCase):
    """The bounded fresh-tab retry for a ``timeout``-coded ``agent start``.

    Every retry must get its own tab/pane (round 1's finding: retrying
    against the same pane a timeout already gave up on is unsafe), and only
    the ``timeout`` code may ever retry -- everything else (including no
    parseable code at all) must behave exactly as before this feature
    existed.
    """

    def setUp(self) -> None:
        start_launch_gate_stubs(self)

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

    def test_deregistration_exhaustion_names_the_retry_loop(self) -> None:
        fake, _ = make_fake_herdr(
            start_error_script=[("timed out", "timeout"), None],
            agent_list_script=[[{"name": "atk-example"}]] * 100,
        )
        _, err = self._run_main_capturing(fake, expect_exit=True)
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


def agy_config_dir() -> Path:
    """agy's own config dir under the sandbox HOME (what the code reads)."""
    return Path.home() / ".gemini" / "antigravity-cli"


def agy_history_file() -> Path:
    return agy_config_dir() / "history.jsonl"


class DelegateTests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        start_launch_gate_stubs(self)
        self.reset_agy_fixtures()
        self.mock_agy_usage()

    def mock_agy_usage(self) -> None:
        """Answer `agy usage`; delegate every other argv to the real runner.

        Pre-fix code calls nothing here, so it sees exactly today's behaviour —
        which is what lets a login regression test be red for a behavioural
        reason. The real runner stays wrapped by the conftest subprocess guard.
        """
        self.agy_usage_rc = 0
        self.agy_usage_stderr = ""
        self.agy_usage_stdout = ""
        self.agy_usage_exc: BaseException | None = None
        real_run = subprocess.run

        def fake_run(argv, *args, **kwargs):
            if list(argv)[:2] == ["agy", "usage"]:
                if self.agy_usage_exc is not None:
                    raise self.agy_usage_exc
                return subprocess.CompletedProcess(
                    list(argv),
                    self.agy_usage_rc,
                    self.agy_usage_stdout,
                    self.agy_usage_stderr,
                )
            return real_run(argv, *args, **kwargs)

        patcher = mock.patch.object(herdr_queue_runner.subprocess, "run", fake_run)
        patcher.start()
        self.addCleanup(patcher.stop)

    def reset_agy_fixtures(self) -> None:
        """Fresh agy credential and history before every test.

        The whole suite shares one sandbox HOME, so these are rewritten
        unconditionally: a test that corrupts either file must not leak into the
        next one.
        """
        agy_dir = agy_config_dir()
        agy_dir.mkdir(parents=True, exist_ok=True)
        (agy_dir / "antigravity-oauth-token").write_text(
            json.dumps(
                {
                    "token": {
                        "access_token": "fake-access",
                        "refresh_token": "fake-refresh",
                        "expiry": "2030-01-01T00:00:00+00:00",
                        "expires_in": 3599,
                        "token_type": "Bearer",
                    },
                    "auth_method": "consumer",
                }
            ),
            encoding="utf-8",
        )
        agy_history_file().write_bytes(b"")
        for path in (agy_dir / "antigravity-oauth-token", agy_history_file()):
            self.addCleanup(path.unlink, True)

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
        choices = re.search(r"\{([a-z,-]+)\}", out)
        self.assertIsNotNone(choices)
        self.assertEqual(
            set(choices.group(1).split(",")),
            {
                "launch",
                "watch",
                "answer",
                "approve",
                "grant",
                "handoff",
                "gate",
                "progress",
                "close",
                "probe",
                "authority",
                "next",
                "park",
                "unpark",
                "run-status",
                "run-add",
                "run-remove",
            },
        )

    def test_bad_usage_exits_two(self) -> None:
        code, _, _ = self.run_main(["--no-such-flag"])
        self.assertEqual(code, 2)

    def test_launch_requires_a_selector(self) -> None:
        code, _, err = self.run_main(["launch"])
        self.assertEqual(code, 2)
        self.assertIn("--slug", err)


class PromptContractTests(unittest.TestCase):
    def test_worker_prompt(self) -> None:
        self.assertEqual(
            herdr_queue_runner.worker_prompt("atk-example"),
            "/backlog-item --auto atk-example",
        )

    def test_worker_prompt_without_a_worktree_keeps_the_invocation_alone(self) -> None:
        # An absent or empty path appends nothing: a caller with no worktree
        # must not change the prompt's shape by accident.
        self.assertEqual(
            herdr_queue_runner.worker_prompt("atk-x", kind="copilot", worktree=None),
            "/backlog-item --auto atk-x",
        )
        self.assertEqual(
            herdr_queue_runner.worker_prompt("atk-x", kind="copilot", worktree=""),
            "/backlog-item --auto atk-x",
        )

    def test_worker_prompt_states_the_worktree_last(self) -> None:
        # The path closes the line: a path with a space and '--' in it must
        # still have an unambiguous right-hand boundary, joined to the
        # invocation by exactly one space.
        prompt = herdr_queue_runner.worker_prompt("atk-x", worktree="/tmp/a b--c")
        self.assertTrue(prompt.startswith("/backlog-item --auto atk-x"))
        self.assertIn("atk-x This item's", prompt)
        self.assertTrue(prompt.endswith("Worktree: /tmp/a b--c"))

    def test_worker_prompt_refuses_a_multiline_worktree(self) -> None:
        # The prompt is delivered as one submission, so a path that would break
        # it out of a single line is refused rather than silently mangled.
        for path in ("/tmp/a\nb", "/tmp/a\rb"):
            with self.subTest(path=path):
                with self.assertRaises(herdr_queue_runner.RefusedError) as raised:
                    herdr_queue_runner.worker_prompt("atk-x", worktree=path)
                self.assertEqual(raised.exception.code, "bad_worktree_path")


@mock.patch.dict(os.environ, {"HERDR_ENV": "1"})
class LaunchTests(DelegateTests):
    def setUp(self) -> None:
        start_launch_gate_stubs(self)
        env_patcher = mock.patch.dict(os.environ, {})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        clear_launcher_identity()
        records = agent_toolkit_paths.path_for("question-answers") / "launch-records"
        self.addCleanup(lambda: shutil.rmtree(records, ignore_errors=True))
        # No super() call: this class replaces the parent's herdr fake, so it
        # repeats the parent's fixture setup explicitly rather than inheriting it.
        self.reset_agy_fixtures()
        self.mock_agy_usage()
        self.fake = FakeHerdr()
        patcher = mock.patch.object(herdr_queue_runner, "herdr", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        sleep_patcher = mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None)
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)

    def test_launch_prints_commit_approval_with_worker_identity(self) -> None:
        code, out, _ = self.run_main(
            ["launch", "--slug", "atk-example", "--cwd", "/tmp"]
        )
        self.assertEqual(code, 0)
        summary = json.loads(out)
        steps = summary["commit_approval"]
        self.assertIn('--option "<exact affirmative label>"', steps)
        self.assertIn(
            "python3 ~/.agent-toolkit/scripts/herdr_queue_runner.py", steps
        )
        self.assertIn(summary["agent"], steps)
        self.assertIn(summary["pane"], steps)
        self.assertIn("--worktree WORKTREE_FROM_RUN_STATUS", steps)

    def test_grant_help_names_the_worktree_flag(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(
                sys, "argv", ["herdr_queue_runner.py", "grant", "--help"]
            ),
            redirect_stdout(out),
            redirect_stderr(err),
            self.assertRaises(SystemExit) as caught,
        ):
            herdr_queue_runner.main()
        self.assertEqual(caught.exception.code, 0, err.getvalue())
        self.assertIn("--worktree WORKTREE", out.getvalue())

    def test_copilot_launch_prints_copilot_commit_approval(self) -> None:
        with mock.patch.object(
            herdr_queue_runner,
            "prepare_worker_worktree",
            return_value="/tmp/copilot-item-worktree",
        ):
            code, out, _ = self.run_main(
                ["launch", "--slug", "atk-example", "--kind", "copilot"]
            )
        self.assertEqual(code, 0)
        summary = json.loads(out)
        steps = summary["commit_approval"]
        self.assertIn("--option", steps)
        self.assertNotIn("--index", steps)
        self.assertIn(
            "python3 ~/.agent-toolkit/scripts/herdr_queue_runner.py", steps
        )
        self.assertIn(summary["agent"], steps)
        self.assertIn(summary["pane"], steps)
        self.assertIn("--worktree /tmp/copilot-item-worktree", steps)

    @pytest.mark.regression(
        "copilot-caller-launch-approve-uses-launcher",
        "AssertionError: Lists differ: ['python3', '~/.agent-toolkit/scripts/herdr_queue_runner.py', 'approve'] != ['copilot-work-python', 'herdr_queue_runner.py', 'approve']",
    )
    def test_copilot_caller_launch_prints_launcher_approve(self) -> None:
        for env, command in (
            (
                {"CLAUDE_CODE_SESSION_ID": "d-42"},
                ["python3", "~/.agent-toolkit/scripts/herdr_queue_runner.py", "approve"],
            ),
            (
                {"COPILOT_AGENT_SESSION_ID": "c-42"},
                ["copilot-work-python", "herdr_queue_runner.py", "approve"],
            ),
        ):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                code, out, _ = self.run_main(
                    ["launch", "--slug", "atk-example", "--cwd", "/tmp"]
                )
                self.assertEqual(code, 0)
                steps = json.loads(out)["commit_approval"]
                self.assertEqual(shlex.split(steps.split("with: ", 1)[1])[:3], command)

    def test_launch_fails_loudly_when_the_durable_record_cannot_be_written(self) -> None:
        with mock.patch.object(
            worker_policy, "write_launch_record", side_effect=OSError("disk full")
        ):
            code, _out, err = self.run_main(
                ["launch", "--slug", "atk-example", "--cwd", "/tmp"]
            )
        self.assertNotEqual(code, 0)
        self.assertIn("durable launch record", err)

    def test_launch_rejects_unknown_pi_model_before_tab_creation(self) -> None:
        settings = Path.home() / ".pi" / "agent" / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(
            json.dumps({"defaultProvider": "opencode-go"}),
            encoding="utf-8",
        )
        registry = Path.home() / ".pi" / "agent" / "models-store.json"
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(
            json.dumps(
                {
                    "opencode-go": {
                        "models": [
                            {
                                "id": "glm-5.2",
                                "provider": "opencode-go",
                                "type": "chat",
                                "thinkingLevelMap": {
                                    "high": "high",
                                    "low": None,
                                    "max": "max",
                                },
                            }
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        item = {
            "id": "atk-example",
            "related_files": [{"path": "/tmp/agent-toolkit/f.py"}],
        }
        with mock.patch.object(
            herdr_queue_runner,
            "resolve_backlog_item",
            return_value=item,
        ):
            code, _, err = self.run_main(
                ["launch", "--slug", "atk-example", "--kind", "pi", "--cwd", "/tmp", "--model", "unknown-model"]
            )
        self.assertEqual(code, 1)
        self.assertIn("unknown-model", err)
        self.assertIn("glm-5.2", err)
        self.assertEqual(self.fake.named("tab", "create"), [])

    def test_launch_rejects_invalid_pi_thinking_suffix_before_tab_creation(
        self,
    ) -> None:
        settings = Path.home() / ".pi" / "agent" / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(
            json.dumps({"defaultProvider": "opencode-go"}),
            encoding="utf-8",
        )
        registry = Path.home() / ".pi" / "agent" / "models-store.json"
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(
            json.dumps(
                {
                    "opencode-go": {
                        "models": [
                            {
                                "id": "glm-5.2",
                                "provider": "opencode-go",
                                "type": "chat",
                                "thinkingLevelMap": {
                                    "high": "high",
                                    "low": None,
                                    "max": "max",
                                },
                            }
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        item = {
            "id": "atk-example",
            "related_files": [{"path": "/tmp/agent-toolkit/f.py"}],
        }
        with mock.patch.object(
            herdr_queue_runner,
            "resolve_backlog_item",
            return_value=item,
        ):
            code, _, err = self.run_main(
                ["launch", "--slug", "atk-example", "--kind", "pi", "--cwd", "/tmp", "--model", "glm-5.2:low"]
            )
        self.assertEqual(code, 1)
        self.assertIn("glm-5.2:low", err)
        self.assertIn("thinking", err)
        self.assertEqual(self.fake.named("tab", "create"), [])

    def test_launch_missing_pi_registry_fails_before_tab_creation(self) -> None:
        settings = Path.home() / ".pi" / "agent" / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(
            json.dumps({"defaultProvider": "opencode-go"}),
            encoding="utf-8",
        )
        registry = Path.home() / ".pi" / "agent" / "models-store.json"
        registry.unlink(missing_ok=True)
        item = {
            "id": "atk-example",
            "related_files": [{"path": "/tmp/agent-toolkit/f.py"}],
        }
        with mock.patch.object(
            herdr_queue_runner,
            "resolve_backlog_item",
            return_value=item,
        ):
            code, _, err = self.run_main(
                ["launch", "--slug", "atk-example", "--kind", "pi", "--cwd", "/tmp", "--model", "glm-5.2"]
            )
        self.assertEqual(code, 1)
        self.assertIn("models-store.json", err)
        self.assertEqual(self.fake.named("tab", "create"), [])

    def test_launch_rejects_unknown_agy_model_before_tab_creation(self) -> None:
        completed = subprocess.CompletedProcess(
            ["agy", "models"], 0, "gemini-4-neon-high\tGemini 4 Neon (High)\n", ""
        )
        with (
            mock.patch.object(
                herdr_queue_runner,
                "prepare_worker_worktree",
                return_value="/tmp/item",
            ),
            mock.patch.object(
                herdr_queue_runner,
                "codex_writable_roots",
                return_value=[],
            ),
            mock.patch.object(
                herdr_queue_runner,
                "codex_writable_roots",
                return_value=[],
            ),
            mock.patch.object(herdr_queue_runner, "check_agy_login"),
            mock.patch.object(herdr_queue_runner, "prune_agy_trust_entries"),
            mock.patch.object(herdr_queue_runner, "trust_agy_dir"),
            mock.patch.object(
                herdr_queue_runner.subprocess,
                "run",
                return_value=completed,
            ),
        ):
            code, _, err = self.run_main(
                ["launch", "--slug", "atk-example", "--kind", "agy", "--model", "unknown-model"]
            )
        self.assertEqual(code, 1)
        self.assertIn("unknown-model", err)
        self.assertIn("gemini-4-neon-high", err)
        self.assertEqual(self.fake.named("tab", "create"), [])

    def test_real_pi_model_catalogue_accepts_valid_model_and_thinking_suffix(
        self,
    ) -> None:
        settings = Path.home() / ".pi" / "agent" / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(
            json.dumps({"defaultProvider": "opencode-go"}),
            encoding="utf-8",
        )
        registry = Path.home() / ".pi" / "agent" / "models-store.json"
        registry.write_text(
            json.dumps(
                {
                    "opencode-go": {
                        "models": [
                            {
                                "id": "glm-5.2",
                                "provider": "opencode-go",
                                "type": "chat",
                                "reasoning": True,
                                "thinkingLevelMap": {
                                    "high": "high",
                                    "low": None,
                                },
                            }
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        herdr_queue_runner.cli_common.validate_pinned_model(
            "pi",
            "glm-5.2:high",
            home=Path.home(),
        )

    def test_pi_colon_model_id_matches_exactly_first(self) -> None:
        settings = Path.home() / ".pi" / "agent" / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(
            json.dumps({"defaultProvider": "opencode-go"}),
            encoding="utf-8",
        )
        registry = Path.home() / ".pi" / "agent" / "models-store.json"
        registry.write_text(
            json.dumps(
                {
                    "opencode-go": {
                        "models": [
                            {
                                "id": "gpt-oss:20b",
                                "provider": "opencode-go",
                                "type": "chat",
                            }
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        herdr_queue_runner.cli_common.validate_pinned_model(
            "pi",
            "gpt-oss:20b",
            home=Path.home(),
        )

    def test_pi_rejects_null_off_and_malformed_thinking_values(self) -> None:
        settings = Path.home() / ".pi" / "agent" / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(
            json.dumps({"defaultProvider": "opencode-go"}),
            encoding="utf-8",
        )
        registry = Path.home() / ".pi" / "agent" / "models-store.json"
        registry.write_text(
            json.dumps(
                {
                    "opencode-go": {
                        "models": [
                            {
                                "id": "glm-5.2",
                                "provider": "opencode-go",
                                "type": "chat",
                                "thinkingLevelMap": {
                                    "off": None,
                                    "high": "high",
                                },
                            }
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(herdr_queue_runner.cli_common.ModelCatalogueError):
            herdr_queue_runner.cli_common.validate_pinned_model(
                "pi",
                "glm-5.2:off",
                home=Path.home(),
            )

    def test_valid_pi_model_launches_unchanged(self) -> None:
        settings = Path.home() / ".pi" / "agent" / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(
            json.dumps({"defaultProvider": "opencode-go"}),
            encoding="utf-8",
        )
        registry = Path.home() / ".pi" / "agent" / "models-store.json"
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(
            json.dumps(
                {
                    "opencode-go": {
                        "models": [
                            {
                                "id": "glm-5.2",
                                "provider": "opencode-go",
                                "type": "chat",
                                "reasoning": True,
                                "thinkingLevelMap": {"high": "high"},
                            }
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(
            herdr_queue_runner,
            "resolve_backlog_item",
            return_value={
                "id": "atk-example",
                "related_files": [{"path": "/tmp/agent-toolkit/f.py"}],
            },
        ):
            code, out, err = self.run_main(
                [
                    "launch",
                    "--slug",
                    "atk-example",
                    "--kind",
                    "pi",
                    "--cwd",
                    "/tmp",
                    "--model",
                    "glm-5.2:high",
                ]
            )
        self.assertEqual(code, 0, err)
        self.assertIn('"tab": "w9:tN"', out)

    def test_real_agy_model_catalogue_accepts_valid_model_and_colon_id(
        self,
    ) -> None:
        completed = subprocess.CompletedProcess(
            ["agy", "models"],
            0,
            "org:model\tModel Name\n",
            "",
        )
        herdr_queue_runner.cli_common.validate_pinned_model(
            "agy",
            "org:model",
            run_command=lambda *args, **kwargs: completed,
        )

    def test_launch_accepts_agy_display_name_before_tab_creation(self) -> None:
        completed = subprocess.CompletedProcess(
            ["agy", "models"],
            0,
            "gemini-4-neon-high\tGemini 4 Neon (High)\n",
            "",
        )
        with (
            mock.patch.object(
                herdr_queue_runner.subprocess,
                "run",
                return_value=completed,
            ),
            mock.patch.object(
                herdr_queue_runner,
                "prepare_worker_worktree",
                return_value="/tmp/item",
            ),
            mock.patch.object(
                herdr_queue_runner,
                "resolve_backlog_item",
                return_value={
                    "id": "atk-example",
                    "related_files": [{"path": "/tmp/agent-toolkit/f.py"}],
                },
            ),
            mock.patch.object(herdr_queue_runner, "check_agy_login"),
            mock.patch.object(herdr_queue_runner, "prune_agy_trust_entries"),
            mock.patch.object(herdr_queue_runner, "trust_agy_dir"),
        ):
            code, _, err = self.run_main(
                [
                    "launch",
                    "--slug",
                    "atk-example",
                    "--kind",
                    "agy",
                    "--model",
                    "Gemini 4 Neon (High)",
                ]
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.fake.named("tab", "create")), 1)

    def test_codex_model_does_not_query_a_catalogue(self) -> None:
        with (
            mock.patch.object(
                herdr_queue_runner.cli_common,
                "validate_pinned_model",
            ) as validate,
            mock.patch.object(
                herdr_queue_runner,
                "resolve_backlog_item",
                return_value={
                    "id": "atk-example",
                    "related_files": [{"path": "/tmp/agent-toolkit/f.py"}],
                },
            ),
            mock.patch.object(
                herdr_queue_runner,
                "prepare_worker_worktree",
                return_value="/tmp/item",
            ),
            mock.patch.object(
                herdr_queue_runner,
                "codex_writable_roots",
                return_value=[],
            ),
        ):
            code, _, err = self.run_main(
                [
                    "launch",
                    "--slug",
                    "atk-example",
                    "--kind",
                    "codex",
                    "--model",
                    "model-that-is-never-checked",
                ]
            )
        self.assertEqual(code, 0, err)
        validate.assert_not_called()

    def test_launch_rejects_unknown_copilot_model_before_worktree_setup(self) -> None:
        with (
            mock.patch.object(
                herdr_queue_runner.cli_common,
                "_run_copilot_acp",
                return_value=copilot_acp_result("claude-sonnet-5.5", "gpt-6-luna"),
            ) as run_acp,
            mock.patch.object(
                herdr_queue_runner, "prepare_worker_worktree"
            ) as prepare,
        ):
            code, _, err = self.run_main(
                [
                    "launch",
                    "--slug",
                    "atk-example",
                    "--kind",
                    "copilot",
                    "--model",
                    "gpt-5",
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("gpt-5", err)
        self.assertIn("nearest listed ids", err)
        self.assertIn("gpt-6-luna", err)
        run_acp.assert_called_once()
        prepare.assert_not_called()
        self.assertEqual(self.fake.named("tab", "create"), [])
        self.assertEqual(self.fake.named("agent", "start"), [])

    def test_launch_refuses_when_the_copilot_catalogue_cannot_be_read(self) -> None:
        # A real transport failure, so the message asserted below can only come
        # from load_copilot_model_catalogue's own wrapper.
        with (
            mock.patch.object(
                herdr_queue_runner.cli_common,
                "_run_copilot_acp",
                side_effect=OSError("copilot vanished"),
            ),
            mock.patch.object(
                herdr_queue_runner, "prepare_worker_worktree"
            ) as prepare,
        ):
            code, _, err = self.run_main(
                [
                    "launch",
                    "--slug",
                    "atk-example",
                    "--kind",
                    "copilot",
                    "--model",
                    "gpt-6-luna",
                ]
            )
        self.assertEqual(code, 1)
        # The message itself is load_copilot_model_catalogue's wording; what
        # matters here is that the launch refuses and touches nothing.
        self.assertIn("copilot vanished", err)
        prepare.assert_not_called()
        self.assertEqual(self.fake.named("tab", "create"), [])

    def test_cmd_launch_carries_the_catalogue_failure_code(self) -> None:
        args = argparse.Namespace(
            kind="copilot",
            model="gpt-6-luna",
            reasoning_effort=None,
            slug="atk-example",
            cwd=None,
            handoff=False,
        )
        with (
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
            # The real chain: OSError -> loader wrapper -> RefusedError code.
            mock.patch.object(
                herdr_queue_runner.cli_common,
                "_run_copilot_acp",
                side_effect=OSError("copilot vanished"),
            ),
            mock.patch.object(herdr_queue_runner, "check_launchable"),
            mock.patch.object(
                herdr_queue_runner, "prepare_worker_worktree"
            ) as prepare,
        ):
            with self.assertRaises(herdr_queue_runner.RefusedError) as raised:
                herdr_queue_runner.cmd_launch(args)
        self.assertEqual(raised.exception.code, "model_catalogue_unreadable")
        prepare.assert_not_called()

    def test_launch_accepts_a_listed_copilot_model_and_passes_it_through(self) -> None:
        with (
            mock.patch.object(
                herdr_queue_runner.cli_common,
                "_run_copilot_acp",
                return_value=copilot_acp_result(
                    "claude-sonnet-5.5", "gpt-6-luna"
                ),
            ) as run_acp,
            mock.patch.object(
                herdr_queue_runner,
                "prepare_worker_worktree",
                return_value="/tmp/copilot-item-worktree",
            ) as prepare,
        ):
            code, _, err = self.run_main(
                [
                    "launch",
                    "--slug",
                    "atk-example",
                    "--kind",
                    "copilot",
                    "--model",
                    "gpt-6-luna",
                ]
            )
        self.assertEqual(code, 0, err)
        run_acp.assert_called_once()
        prepare.assert_called_once()
        self.assertEqual(len(self.fake.named("tab", "create")), 1)
        start = self.fake.named("agent", "start")[0]
        passthrough = start[start.index("--") + 1 :]
        self.assertEqual(
            passthrough[passthrough.index("--model") + 1],
            "gpt-6-luna",
        )

    def test_launch_refuses_copilot_case_and_whitespace_variants(self) -> None:
        for variant in ("GPT-6-LUNA", " gpt-6-luna"):
            with self.subTest(variant=variant):
                with (
                    mock.patch.object(
                        herdr_queue_runner.cli_common,
                        "_run_copilot_acp",
                        return_value=copilot_acp_result("gpt-6-luna"),
                    ),
                    mock.patch.object(
                        herdr_queue_runner, "prepare_worker_worktree"
                    ) as prepare,
                ):
                    code, _, err = self.run_main(
                        [
                            "launch",
                            "--slug",
                            "atk-example",
                            "--kind",
                            "copilot",
                            "--model",
                            variant,
                        ]
                    )
                self.assertEqual(code, 1)
                self.assertIn("gpt-6-luna", err)
                prepare.assert_not_called()
                self.assertEqual(self.fake.named("tab", "create"), [])

    def test_parse_copilot_acp_models_reads_and_dedupes_the_model_list(self) -> None:
        catalogue = herdr_queue_runner.cli_common.parse_copilot_acp_models(
            copilot_acp_result("claude-sonnet-5.5", "auto", "opencode-go/glm-5.2")
        )
        self.assertEqual(
            catalogue.entries,
            frozenset({"auto", "claude-sonnet-5.5", "opencode-go/glm-5.2"}),
        )

    def test_parse_copilot_acp_models_rejects_unrecognised_payloads(self) -> None:
        cases: dict[str, object] = {
            "not-a-result-object": ["not", "a", "dict"],
            "no-models": {},
            "models-not-a-dict": {"models": []},
            "models-not-a-list": {"models": {"availableModels": {}}},
            "entry-not-an-object": {"models": {"availableModels": [7]}},
            "entry-without-model-id": {"models": {"availableModels": [{"name": "Auto"}]}},
            "whitespace-model-id": {"models": {"availableModels": [{"modelId": "   "}]}},
            "non-string-model-id": {"models": {"availableModels": [{"modelId": 7}]}},
            "empty-catalogue": {"models": {"availableModels": []}},
        }
        for name, result in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(
                    herdr_queue_runner.cli_common.ModelCatalogueError
                ) as raised:
                    herdr_queue_runner.cli_common.parse_copilot_acp_models(result)
                self.assertEqual(raised.exception.code, "model_catalogue_unrecognised")

    def test_load_copilot_model_catalogue_maps_transport_failures(self) -> None:
        failure = herdr_queue_runner.cli_common.ModelCatalogueError
        cases: dict[str, Callable[..., str]] = {
            "spawn-failure": mock.Mock(side_effect=OSError("copilot is not on PATH")),
            "timeout": mock.Mock(
                side_effect=subprocess.TimeoutExpired(["copilot", "--acp"], 60)
            ),
        }
        for name, runner in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(failure) as raised:
                    herdr_queue_runner.cli_common.load_copilot_model_catalogue(
                        run_acp=runner
                    )
                self.assertEqual(
                    raised.exception.code, "model_catalogue_unreadable"
                )

    @pytest.mark.allow_real_subprocess  # runs a fake `copilot` fixture script, never the real binary
    def test_run_copilot_acp_exchanges_both_requests_without_herdr_env(self) -> None:
        script = write_fake_acp_copilot(
            base=tempfile.mkdtemp(dir=str(Path.home())),
            models=("claude-sonnet-5.5", "gpt-6-luna"),
        )
        recorded = json.loads((script.parent / "recorded.json").read_text())
        self.assertEqual(recorded, [])
        with mock.patch.dict(
            os.environ,
            {
                "HERDR_ENV": "1",
                "HERDR_PANE_ID": "w1:p1",
                "HERDR_TAB_ID": "w1:t1",
                "HERDR_SOCKET_PATH": "/tmp/herdr.sock",
                "PATH": f"{script.parent}{os.pathsep}{os.environ['PATH']}",
            },
        ):
            catalogue = herdr_queue_runner.cli_common.load_copilot_model_catalogue()
        self.assertEqual(
            catalogue.entries, frozenset({"claude-sonnet-5.5", "gpt-6-luna"})
        )
        recorded = json.loads((script.parent / "recorded.json").read_text())
        self.assertEqual(
            [(entry["id"], entry["method"]) for entry in recorded],
            [(1, "initialize"), (2, "session/new")],
        )
        self.assertEqual(
            [name for name in recorded[0]["env"] if name.startswith("HERDR_")],
            [],
        )
        # Reaped, not merely exited: a zombie would still answer kill(pid, 0).
        pid = json.loads((script.parent / "pid.json").read_text())["pid"]
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_next_acp_line_refuses_a_passed_deadline(self) -> None:
        with self.assertRaises(
            herdr_queue_runner.cli_common.ModelCatalogueError
        ) as raised:
            herdr_queue_runner.cli_common._next_acp_line(
                queue.Queue(), -1.0, {"method": "initialize"}
            )
        self.assertEqual(raised.exception.code, "model_catalogue_unreadable")

    def test_next_acp_line_refuses_an_empty_queue_and_an_eof(self) -> None:
        class EmptyQueue:
            def get(self, timeout: float) -> None:
                raise queue.Empty

        class ClosedQueue:
            def get(self, timeout: float) -> None:
                return None

        for name, line_queue in (("empty", EmptyQueue()), ("eof", ClosedQueue())):
            with self.subTest(name=name):
                with self.assertRaises(
                    herdr_queue_runner.cli_common.ModelCatalogueError
                ) as raised:
                    herdr_queue_runner.cli_common._next_acp_line(
                        line_queue,
                        float("inf"),
                        {"method": "session/new"},
                    )
                self.assertEqual(
                    raised.exception.code, "model_catalogue_unreadable"
                )

    def test_shutdown_copilot_acp_kills_a_child_that_ignores_stdin_close(self) -> None:
        class HangingProcess:
            def __init__(self) -> None:
                self.stdin = mock.Mock()
                self.waits: list[float] = []
                self.killed = False
                self.kills = 0

            def wait(self, timeout: float) -> int:
                self.waits.append(timeout)
                if not self.killed:
                    raise subprocess.TimeoutExpired(["copilot"], timeout)
                return 0

            def kill(self) -> None:
                self.killed = True
                self.kills += 1

        process = HangingProcess()
        herdr_queue_runner.cli_common._shutdown_copilot_acp(process, 5)
        self.assertEqual(process.kills, 1)
        self.assertEqual(len(process.waits), 2)
        process.stdin.close.assert_called_once()

    def test_acp_response_result_enforces_the_envelope(self) -> None:
        parse = herdr_queue_runner.cli_common._acp_response_result
        self.assertEqual(
            parse({"id": 1, "result": {"protocolVersion": 1}}, "initialize"),
            {"protocolVersion": 1},
        )
        with self.assertRaises(
            herdr_queue_runner.cli_common.ModelCatalogueError
        ) as raised:
            parse({"id": 1}, "initialize")
        self.assertEqual(raised.exception.code, "model_catalogue_unrecognised")
        with self.assertRaises(
            herdr_queue_runner.cli_common.ModelCatalogueError
        ) as raised:
            parse({"id": 1, "result": {}, "error": {}}, "initialize")
        self.assertEqual(raised.exception.code, "model_catalogue_unrecognised")
        with self.assertRaises(
            herdr_queue_runner.cli_common.ModelCatalogueError
        ) as raised:
            parse({"id": 1, "error": {"message": "401"}}, "initialize")
        self.assertEqual(raised.exception.code, "model_catalogue_unreadable")

    def drive_acp(self, *lines: str, hang: bool = False) -> object:
        """Run the real driver against an in-memory child."""
        return herdr_queue_runner.cli_common._drive_copilot_acp(
            FakeAcpProcess(list(lines), hang=hang),
            herdr_queue_runner.cli_common.copilot_acp_requests("/tmp/item"),
            5,
            5,
        )

    def test_drive_copilot_acp_scans_by_id_not_position(self) -> None:
        # Real Copilot emits session/update notifications and blank separators
        # around the responses, and a bool id must not match an int one.
        result = self.drive_acp(
            '{"jsonrpc": "2.0", "method": "session/update", "params": {}}',
            "",
            '{"jsonrpc": "2.0", "id": true, "result": {}}',
            acp_line(
                jsonrpc="2.0", id=1, result={"protocolVersion": 1}
            ),
            '{"jsonrpc": "2.0", "method": "session/update", "params": {}}',
            acp_line(
                jsonrpc="2.0",
                id=2,
                result=copilot_acp_result("auto", "opencode-go/glm-5.2"),
            ),
        )
        catalogue = herdr_queue_runner.cli_common.parse_copilot_acp_models(result)
        self.assertEqual(
            catalogue.entries, frozenset({"auto", "opencode-go/glm-5.2"})
        )

    def test_drive_copilot_acp_refuses_stream_drift(self) -> None:
        cases = {
            "non-json": ("this is not a JSON-RPC line",),
            "non-object": ("[1, 2]",),
            "repeated-response-id": (
                acp_line(jsonrpc="2.0", id=1, result={"protocolVersion": 1}),
                acp_line(jsonrpc="2.0", id=1, result={"protocolVersion": 1}),
                acp_line(
                    jsonrpc="2.0",
                    id=2,
                    result=copilot_acp_result("gpt-6-luna"),
                ),
            ),
            "response-without-result-or-error": (
                acp_line(jsonrpc="2.0", id=1),
                acp_line(
                    jsonrpc="2.0",
                    id=2,
                    result=copilot_acp_result("gpt-6-luna"),
                ),
            ),
        }
        for name, lines in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(
                    herdr_queue_runner.cli_common.ModelCatalogueError
                ) as raised:
                    self.drive_acp(*lines)
                self.assertEqual(
                    raised.exception.code, "model_catalogue_unrecognised"
                )

    def test_drive_copilot_acp_maps_a_jsonrpc_error_to_unreadable(self) -> None:
        with self.assertRaises(
            herdr_queue_runner.cli_common.ModelCatalogueError
        ) as raised:
            self.drive_acp(
                acp_line(jsonrpc="2.0", id=1, result={"protocolVersion": 1}),
                acp_line(
                    jsonrpc="2.0",
                    id=2,
                    error={"code": -32603, "message": "401 unauthorized"},
                ),
            )
        self.assertEqual(raised.exception.code, "model_catalogue_unreadable")

    def test_drive_copilot_acp_ends_cleanly_on_a_hung_child(self) -> None:
        # The child answers, then ignores the stdin close. The driver must still
        # return its result, killing and reaping it on the way out.
        process = FakeAcpProcess(
            [
                acp_line(jsonrpc="2.0", id=1, result={"protocolVersion": 1}),
                acp_line(
                    jsonrpc="2.0",
                    id=2,
                    result=copilot_acp_result("gpt-6-luna"),
                ),
            ],
            hang=True,
        )
        result = herdr_queue_runner.cli_common._drive_copilot_acp(
            process,
            herdr_queue_runner.cli_common.copilot_acp_requests("/tmp/item"),
            5,
            5,
        )
        catalogue = herdr_queue_runner.cli_common.parse_copilot_acp_models(result)
        self.assertEqual(catalogue.entries, frozenset({"gpt-6-luna"}))
        self.assertTrue(process.killed)
        self.assertEqual(process.waits, 2)

    @pytest.mark.allow_real_subprocess  # runs a fake `copilot` fixture script, never the real binary
    def test_run_copilot_acp_refuses_a_child_that_exits_before_answering(self) -> None:
        directory = Path(tempfile.mkdtemp(dir=str(Path.home())))
        script = directory / "copilot"
        script.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(3)\n")
        script.chmod(0o755)
        with mock.patch.dict(
            os.environ,
            {"PATH": f"{directory}{os.pathsep}{os.environ['PATH']}"},
        ):
            with self.assertRaises(
                herdr_queue_runner.cli_common.ModelCatalogueError
            ) as raised:
                herdr_queue_runner.cli_common.load_copilot_model_catalogue()
        self.assertEqual(raised.exception.code, "model_catalogue_unreadable")

    def test_launch_refuses_a_no_worker_item_before_reading_the_catalogue(
        self,
    ) -> None:
        with (
            mock.patch.object(
                herdr_queue_runner.cli_common,
                "_run_copilot_acp",
            ) as run_acp,
            mock.patch.object(
                herdr_queue_runner,
                "resolve_backlog_item",
                return_value={
                    "id": "atk-opted",
                    "no_worker": True,
                    "no_worker_reason": "cross-repo",
                },
            ),
            mock.patch.object(
                herdr_queue_runner, "prepare_worker_worktree"
            ) as prepare,
        ):
            code, _, err = self.run_main(
                [
                    "launch",
                    "--slug",
                    "atk-opted",
                    "--kind",
                    "copilot",
                    "--model",
                    "gpt-6-luna",
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("cross-repo", err)
        run_acp.assert_not_called()
        prepare.assert_not_called()

        # Positive control: a launchable item does reach the catalogue read, so
        # this test cannot pass by never calling the runner at all.
        with (
            mock.patch.object(
                herdr_queue_runner.cli_common,
                "_run_copilot_acp",
                return_value=copilot_acp_result("gpt-6-luna"),
            ) as runner,
            mock.patch.object(
                herdr_queue_runner,
                "resolve_backlog_item",
                return_value={
                    "id": "atk-example",
                    "related_files": [{"path": "/tmp/agent-toolkit/f.py"}],
                },
            ),
            mock.patch.object(
                herdr_queue_runner,
                "prepare_worker_worktree",
                return_value="/tmp/item",
            ),
        ):
            code, _, err = self.run_main(
                [
                    "launch",
                    "--slug",
                    "atk-example",
                    "--kind",
                    "copilot",
                    "--model",
                    "gpt-6-luna",
                ]
            )
        self.assertEqual(code, 0, err)
        runner.assert_called_once()

    def test_cmd_launch_refusal_carries_model_not_in_catalogue(self) -> None:
        args = argparse.Namespace(
            kind="copilot",
            model="GPT-6-LUNA",
            reasoning_effort=None,
            slug="atk-example",
            cwd=None,
            handoff=False,
        )
        with (
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
            mock.patch.object(
                herdr_queue_runner.cli_common,
                "_run_copilot_acp",
                return_value=copilot_acp_result("gpt-6-luna"),
            ),
            mock.patch.object(herdr_queue_runner, "check_launchable"),
            mock.patch.object(
                herdr_queue_runner, "prepare_worker_worktree"
            ) as prepare,
        ):
            with self.assertRaises(herdr_queue_runner.RefusedError) as raised:
                herdr_queue_runner.cmd_launch(args)
        self.assertEqual(raised.exception.code, "model_not_in_catalogue")
        prepare.assert_not_called()

    def test_nearest_model_ids_qualify_keeps_full_selectors(self) -> None:
        entries = frozenset(
            {"auto", "claude-sonnet-5.5", "opencode-go/glm-5.2", "other/glm-5.2"}
        )
        rendered = herdr_queue_runner.cli_common.nearest_model_ids(
            "glm-5.2", entries, qualify=True
        )
        self.assertEqual(rendered, "opencode-go/glm-5.2, other/glm-5.2")
        # A tighter limit ranks the unrelated entries out, so a scoring loop
        # that silently fell back to alphabetical order fails.
        self.assertEqual(
            herdr_queue_runner.cli_common.nearest_model_ids(
                "glm-5.2", entries, limit=2, qualify=True
            ),
            "opencode-go/glm-5.2, other/glm-5.2",
        )

    def test_match_model_exact_mode_requires_the_listed_selector(self) -> None:
        catalogue = herdr_queue_runner.cli_common.ModelCatalogue(
            entries=frozenset({"gpt-6-luna", "opencode-go/glm-5.2"}),
            thinking_levels={},
        )
        matched, base, _ = herdr_queue_runner.cli_common.match_model(
            "gpt-6-luna", catalogue, exact=True
        )
        self.assertEqual((matched, base), ("matched", "gpt-6-luna"))
        for variant in ("GPT-6-LUNA", " gpt-6-luna", "gpt-6-luna ", "gpt-6-luna:high"):
            with self.subTest(variant=variant):
                self.assertEqual(
                    herdr_queue_runner.cli_common.match_model(
                        variant, catalogue, exact=True
                    )[0],
                    "model_missing",
                )
        # A thinking suffix must not leak into exact mode even when the caller
        # also asks for suffix handling, and the level map must stay unused.
        catalogue_with_levels = herdr_queue_runner.cli_common.ModelCatalogue(
            entries=frozenset({"gpt-6-luna"}),
            thinking_levels={"gpt-6-luna": frozenset({"high"})},
        )
        self.assertEqual(
            herdr_queue_runner.cli_common.match_model(
                "gpt-6-luna:high",
                catalogue_with_levels,
                thinking_suffix=True,
                exact=True,
            )[0],
            "model_missing",
        )
        self.assertEqual(
            herdr_queue_runner.cli_common.match_model(
                "gpt-6-luna:high",
                catalogue_with_levels,
                thinking_suffix=True,
            )[0],
            "matched",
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

    def test_launch_copilot_starts_in_the_prepared_worktree(self) -> None:
        """copilot joins the agy/codex launch: the tab starts in its worktree."""
        repo_root = Path(tempfile.gettempdir()) / "copilot-worktree-repo"
        item = {
            "id": "atk-example",
            "related_files": [{"path": str(repo_root / "f.py")}],
        }
        with (
            mock.patch.object(herdr_queue_runner, "resolve_backlog_item", return_value=item),
            mock.patch.object(
                herdr_queue_runner,
                "prepare_worker_worktree",
                return_value="/tmp/copilot-item-worktree",
            ) as prepare,
        ):
            code, _, err = self.run_main(
                ["launch", "--slug", "atk-example", "--kind", "copilot"]
            )
        self.assertEqual(code, 0, err)
        prepare.assert_called_once_with("atk-example")
        create = self.fake.named("tab", "create")[-1]
        self.assertEqual(
            create[create.index("--cwd") + 1], "/tmp/copilot-item-worktree"
        )

    def test_launch_copilot_refuses_cwd(self) -> None:
        # --cwd is meaningless once the worktree supplies the tab's cwd; agy and
        # codex already refuse it, and a silently ignored flag would be worse.
        code, _, err = self.run_main(
            ["launch", "--slug", "atk-example", "--cwd", "/tmp", "--kind", "copilot"]
        )
        self.assertEqual(code, 2)
        self.assertIn("resolves the worktree", err)

    def _with_worker_defaults(
        self, kind: str | None, model: str | None = None
    ) -> None:
        """Write the per-machine backlog config the real loader reads."""
        import work_tracker_impl

        config = Path(tempfile.mkdtemp()) / "config.json"
        self.addCleanup(shutil.rmtree, config.parent, True)
        data = {"default_worker_kind": kind, "default_worker_model": model}
        config.write_text(json.dumps({k: v for k, v in data.items() if v}))
        patcher = mock.patch.object(
            work_tracker_impl, "backlog_config_path", return_value=config
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _launch_with_listed_copilot_models(
        self, argv: list[str]
    ) -> tuple[int, str, mock.MagicMock]:
        with (
            mock.patch.object(
                herdr_queue_runner.cli_common,
                "_run_copilot_acp",
                return_value=copilot_acp_result("mai-code-2-flash", "gpt-6-luna"),
            ),
            mock.patch.object(
                herdr_queue_runner,
                "prepare_worker_worktree",
                return_value="/tmp/copilot-item-worktree",
            ) as prepare,
        ):
            code, _, err = self.run_main(["launch", "--slug", "atk-example", *argv])
        return code, err, prepare

    def _started(self) -> list[str]:
        return self.fake.named("agent", "start")[0]

    def test_launch_without_kind_uses_the_configured_worker_default(self) -> None:
        self._with_worker_defaults("copilot", "mai-code-2-flash")
        code, err, prepare = self._launch_with_listed_copilot_models([])
        self.assertEqual(code, 0, err)
        prepare.assert_called_once_with("atk-example")
        start = self._started()
        self.assertEqual(start[start.index("--kind") + 1], "copilot")
        passthrough = start[start.index("--") + 1 :]
        self.assertEqual(
            passthrough[passthrough.index("--model") + 1], "mai-code-2-flash"
        )

    def test_explicit_model_overrides_the_configured_model(self) -> None:
        self._with_worker_defaults("copilot", "mai-code-2-flash")
        code, err, _ = self._launch_with_listed_copilot_models(
            ["--model", "gpt-6-luna"]
        )
        self.assertEqual(code, 0, err)
        passthrough = self._started()[self._started().index("--") + 1 :]
        self.assertEqual(passthrough[passthrough.index("--model") + 1], "gpt-6-luna")

    def test_explicit_kind_overrides_config_and_drops_its_model(self) -> None:
        # The quota fallback launches `--kind pi` alone: a Copilot model id
        # must never follow it into pi's argv.
        self._with_worker_defaults("copilot", "mai-code-2-flash")
        self._launch_slug_expects_cwd(
            kind="pi", expect_cwd=Path(tempfile.gettempdir()) / "pi-override-repo"
        )
        start = self._started()
        self.assertEqual(start[start.index("--kind") + 1], "pi")
        self.assertNotIn("mai-code-2-flash", start)

    def test_explicit_configured_kind_inherits_its_model(self) -> None:
        self._with_worker_defaults("copilot", "mai-code-2-flash")
        code, err, _ = self._launch_with_listed_copilot_models(["--kind", "copilot"])
        self.assertEqual(code, 0, err)
        passthrough = self._started()[self._started().index("--") + 1 :]
        self.assertEqual(
            passthrough[passthrough.index("--model") + 1], "mai-code-2-flash"
        )

    def test_unknown_configured_kind_refuses_an_explicit_kind_too(self) -> None:
        self._with_worker_defaults("copliot")
        code, _, err = self.run_main(["launch", "--slug", "atk-example", "--kind", "pi"])
        self.assertEqual(code, 2)
        self.assertIn("copliot", err)
        self.assertEqual(self.fake.named("tab", "create"), [])

    def test_no_configured_default_still_launches_pi(self) -> None:
        self._with_worker_defaults(None)
        self._launch_slug_expects_cwd(
            kind=None, expect_cwd=Path(tempfile.gettempdir()) / "pi-default-repo"
        )
        start = self._started()
        self.assertEqual(start[start.index("--kind") + 1], "pi")

    def test_unknown_configured_kind_is_refused_not_defaulted(self) -> None:
        self._with_worker_defaults("copliot")
        code, _, err = self.run_main(["launch", "--slug", "atk-example"])
        self.assertEqual(code, 2)
        self.assertIn("copliot", err)
        self.assertEqual(self.fake.named("tab", "create"), [])

    def test_malformed_config_is_refused_before_any_tab(self) -> None:
        with mock.patch.object(
            herdr_queue_runner,
            "load_backlog_config",
            side_effect=herdr_queue_runner.BacklogConfigError("bad config"),
        ):
            code, _, err = self.run_main(["launch", "--slug", "atk-example"])
        self.assertEqual(code, 2)
        self.assertIn("bad config", err)
        self.assertEqual(self.fake.named("tab", "create"), [])

    def test_configured_copilot_refuses_cwd(self) -> None:
        self._with_worker_defaults("copilot", "mai-code-2-flash")
        code, _, err = self.run_main(["launch", "--slug", "atk-example", "--cwd", "/tmp"])
        self.assertEqual(code, 2)
        self.assertIn("resolves the worktree", err)

    def test_reasoning_effort_follows_the_resolved_kind(self) -> None:
        self._with_worker_defaults("copilot", "mai-code-2-flash")
        code, err, _ = self._launch_with_listed_copilot_models(
            ["--reasoning-effort", "low"]
        )
        self.assertEqual(code, 0, err)
        tabs_before = len(self.fake.named("tab", "create"))
        code, _, _ = self.run_main(
            ["launch", "--slug", "atk-example", "--kind", "pi", "--reasoning-effort", "low"]
        )
        self.assertEqual(code, 1)
        self.assertEqual(len(self.fake.named("tab", "create")), tabs_before)

    def test_cmd_launch_resolves_an_unset_kind_itself(self) -> None:
        # A caller that skips main() must not reach build_tab_argv with
        # kind=None, which would drop pi's PI_AGENT_UNATTENDED=1.
        self._with_worker_defaults(None)
        args = argparse.Namespace(
            slug="atk-example",
            model=None,
            kind=None,
            cwd="/tmp",
            handoff=False,
            reasoning_effort=None,
        )
        with (
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
            redirect_stdout(io.StringIO()),
        ):
            herdr_queue_runner.cmd_launch(args)
        start = self._started()
        self.assertEqual(start[start.index("--kind") + 1], "pi")
        create = self.fake.named("tab", "create")[-1]
        self.assertIn("PI_AGENT_UNATTENDED=1", create)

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


class HandoffCaptureTests(DelegateTests):
    """A `--handoff` relaunch must not relay the previous run's offers.

    The worker writes its digest offers to `foreman_capture_file(slug)` and
    writes nothing at all when it queued none, so a fresh `--handoff` launch
    has to clear a previous run's file before the worker starts.
    """

    SLUG = "atk-handoff"

    def setUp(self) -> None:
        super().setUp()
        self.fake = FakeHerdr()
        self.observed: list[bool] = []
        capture = herdr_queue_runner.foreman_capture_file(self.SLUG)

        def recording(argv: list[str]) -> dict[str, object]:
            # Only a capture-enabled create is the new worker's own start.
            if argv[:2] == ["tab", "create"] and any(
                str(arg).startswith("PI_WORKER_CAPTURE_FILE=") for arg in argv
            ):
                self.observed.append(capture.exists())
            return self.fake(argv)

        for patcher in (
            mock.patch.object(herdr_queue_runner, "herdr", recording),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, capture.parent, True)

    def _launch(self, *extra: str) -> tuple[int, str, str]:
        return self.run_main(["launch", "--slug", self.SLUG, "--cwd", "/tmp", *extra])

    @pytest.mark.regression(
        "handoff-relaunch-relays-previous-digest",
        "AssertionError: Lists differ: [True] != [False]",
    )
    def test_handoff_launch_clears_the_previous_capture_before_the_worker_starts(
        self,
    ) -> None:
        capture = herdr_queue_runner.foreman_capture_file(self.SLUG)
        capture.parent.mkdir(parents=True, exist_ok=True)
        capture.write_text('{"offers": [{"kind": "backlog", "id": "stale"}]}')
        # Positive control in the same run: a plain launch owns no capture file.
        code, _out, err = self._launch()
        self.assertEqual(code, 0, err)
        self.assertTrue(capture.exists())
        code, _out, err = self._launch("--handoff")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.observed, [False])
        self.assertFalse(capture.exists())

    @pytest.mark.regression(
        "handoff-capture-unremovable-still-launches",
        "AssertionError: 0 != 1",
    )
    def test_handoff_launch_refuses_when_the_previous_capture_cannot_be_removed(
        self,
    ) -> None:
        capture = herdr_queue_runner.foreman_capture_file(self.SLUG)
        capture.mkdir(parents=True)  # a directory sitting where the file goes
        code, _out, err = self._launch("--handoff")
        self.assertEqual(code, 1)
        self.assertIn(str(capture), err)
        self.assertEqual(self.fake.named("tab", "create"), [])

    def test_handoff_launch_keeps_the_capture_when_an_earlier_refusal_fires(
        self,
    ) -> None:
        """The cleanup runs after launch validation, so a refusal is lossless."""
        capture = herdr_queue_runner.foreman_capture_file(self.SLUG)
        capture.parent.mkdir(parents=True, exist_ok=True)
        capture.write_text('{"offers": [{"kind": "backlog", "id": "stale"}]}')
        with mock.patch.object(
            herdr_queue_runner,
            "resolve_backlog_item",
            return_value={
                "id": self.SLUG,
                "no_worker": True,
                "no_worker_reason": "cross-repo",
            },
        ):
            code, _out, err = self._launch("--handoff")
        self.assertEqual(code, 1)
        self.assertIn("cross-repo", err)
        self.assertTrue(capture.exists())
        # Positive control in the same run: with validation passing it is cleared.
        code, _out, err = self._launch("--handoff")
        self.assertEqual(code, 0, err)
        self.assertFalse(capture.exists())

    @pytest.mark.regression(
        "handoff-capture-slug-traversal",
        "AssertionError: 0 != 1",
    )
    def test_handoff_launch_refuses_a_slug_that_is_not_a_plain_name(self) -> None:
        foreman = herdr_queue_runner.foreman_capture_file(self.SLUG).parent
        sentinel = foreman.parent / "victim-digest.json"
        (foreman / "atk-x").mkdir(parents=True, exist_ok=True)
        sentinel.write_text('{"offers": []}')
        self.addCleanup(lambda: sentinel.unlink(missing_ok=True))
        self.addCleanup(shutil.rmtree, foreman / "atk-x", True)
        code, _out, err = self.run_main(
            ["launch", "--slug", "atk-x/../../victim", "--cwd", "/tmp", "--handoff"]
        )
        self.assertEqual(code, 1)
        # The plain-slug guard's own message, not the parent-directory backstop.
        self.assertIn("is not a plain item name", err)
        self.assertIn("atk-x/../../victim", err)
        self.assertTrue(sentinel.exists())
        self.assertEqual(self.fake.named("tab", "create"), [])


class LaunchLogTests(DelegateTests):
    """The launch ledger: one well-formed record per completed launch."""

    def setUp(self) -> None:
        start_launch_gate_stubs(self)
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
        clear_launcher_identity()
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
        with mock.patch.object(
            herdr_queue_runner.cli_common,
            "validate_pinned_model",
        ):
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
        with mock.patch.object(
            herdr_queue_runner,
            "prepare_worker_worktree",
            return_value="/tmp/copilot-item-worktree",
        ):
            code, _out, _err = self.run_main(
                ["launch", "--slug", "atk-foo", "--kind", "copilot"]
            )
        self.assertEqual(code, 0)
        record = json.loads(self._log_lines()[0])
        self.assertIsNotNone(record["worker_session"])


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
            reasoning_effort="medium",
        )
        self.assertEqual(argv[:5], ["agent", "start", "copilot-worker", "--kind", "copilot"])
        self.assertEqual(argv[5:7], ["--pane", "w:p1"])
        sep = argv.index("--")
        passthrough = argv[sep + 1 :]
        self.assertEqual(
            passthrough,
            [
                "--session-id",
                "123e4567-e89b-12d3-a456-426614174000",
                "--allow-all-tools",
                "--allow-all-paths",
                "--reasoning-effort",
                "medium",
                "--model",
                "gpt-5",
            ],
        )
        # With tools off, session/model omitted, the effort flag is still the
        # passthrough argument that makes this Copilot argv non-empty.
        restricted = herdr_queue_runner.build_agent_start_argv(
            name="copilot-worker",
            pane="w:p1",
            model=None,
            kind="copilot",
            session_id=None,
            allow_all_tools=False,
        )
        self.assertEqual(
            restricted[restricted.index("--") + 1 :],
            ["--reasoning-effort", "high"],
        )
        # A caller-supplied root list is ignored: --allow-all-paths replaced
        # the root grant entirely, so no --add-dir can leak back in.
        with_root = herdr_queue_runner.build_agent_start_argv(
            name="copilot-worker",
            pane="w:p1",
            model=None,
            kind="copilot",
            allow_all_tools=True,
            writable_roots=["/tmp/root"],
        )
        self.assertEqual(
            with_root[with_root.index("--") + 1 :],
            ["--allow-all-tools", "--allow-all-paths", "--reasoning-effort", "high"],
        )

    def test_cmd_launch_rejects_invalid_effort_before_worktree_setup(self) -> None:
        args = argparse.Namespace(
            kind="copilot",
            model=None,
            reasoning_effort="turbo",
            slug="atk-example",
            cwd=None,
            handoff=True,
        )
        with (
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
            mock.patch.object(herdr_queue_runner, "check_launchable") as check,
            mock.patch.object(herdr_queue_runner, "prepare_worker_worktree") as prepare,
            mock.patch.object(herdr_queue_runner, "_clear_foreman_capture") as clear,
        ):
            with self.assertRaises(herdr_queue_runner.RefusedError):
                herdr_queue_runner.cmd_launch(args)
        check.assert_not_called()
        prepare.assert_not_called()
        clear.assert_not_called()

    def test_build_agent_start_argv_accepts_copilot_effort_values(self) -> None:
        accepted = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
        self.assertEqual(herdr_queue_runner.COPILOT_REASONING_EFFORTS, accepted)
        for effort in accepted:
            argv = herdr_queue_runner.build_agent_start_argv(
                name="copilot-worker",
                pane="w:p1",
                model=None,
                kind="copilot",
                reasoning_effort=effort,
            )
            passthrough = argv[argv.index("--") + 1 :]
            self.assertEqual(
                passthrough[passthrough.index("--reasoning-effort") + 1],
                effort,
            )

    @mock.patch.dict(os.environ, {"HERDR_ENV": "1"})
    def test_launch_rejects_reasoning_effort_for_non_copilot(self) -> None:
        for kind in ("pi", "agy", "codex"):
            code, _, err = self.run_main([
                "launch",
                "--slug",
                "atk-example",
                "--kind",
                kind,
                "--reasoning-effort",
                "low",
            ])
            self.assertEqual(code, 1)
            self.assertIn("--reasoning-effort", err)
            self.assertIn("copilot", err)

    def test_launch_rejects_invalid_copilot_reasoning_effort_before_side_effects(self) -> None:
        fake = FakeHerdr()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner, "check_launchable") as check,
            mock.patch.object(herdr_queue_runner, "prepare_worker_worktree") as prepare,
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _, err = self.run_main([
                "launch",
                "--slug",
                "atk-example",
                "--kind",
                "copilot",
                "--reasoning-effort",
                "turbo",
            ])
        self.assertEqual(code, 2)
        self.assertIn("invalid choice", err)
        check.assert_not_called()
        prepare.assert_not_called()
        self.assertEqual(fake.calls, [])

    @pytest.mark.regression(
        "copilot-launch-passes-allow-all-paths",
        "AssertionError: Lists differ: ['--add-dir'] != ['--allow-all-paths']",
    )
    def test_launch_copilot_passes_allow_all_paths_without_add_dir(self) -> None:
        """A copilot launch turns path verification off and grants no roots."""
        repo_root = Path(tempfile.gettempdir()) / "copilot-worktree-repo"
        item = {
            "id": "atk-example",
            "related_files": [{"path": str(repo_root / "f.py")}],
        }
        fake = FakeHerdr()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.object(
                herdr_queue_runner, "resolve_backlog_item", return_value=item
            ),
            mock.patch.object(
                herdr_queue_runner,
                "prepare_worker_worktree",
                return_value="/tmp/copilot-item-worktree",
            ) as prepare,
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _out, err = self.run_main(
                ["launch", "--slug", "atk-example", "--kind", "copilot"]
            )
        self.assertEqual(code, 0, err)

        start = fake.named("agent", "start")[0]
        passthrough = start[start.index("--") + 1 :]
        # Path verification is off: no finite --add-dir list can cover every
        # symlink target -- Copilot checks the resolved path, and
        # ~/.agent-toolkit/scripts/* resolve into the main checkout.
        self.assertEqual(
            [arg for arg in passthrough if arg in ("--allow-all-paths", "--add-dir")],
            ["--allow-all-paths"],
        )
        prepare.assert_called_once_with("atk-example")
        # The agy/codex launch arrangement: the tab starts in the worktree.
        create = fake.named("tab", "create")[0]
        self.assertEqual(
            create[create.index("--cwd") + 1], "/tmp/copilot-item-worktree"
        )

    @pytest.mark.regression(
        "copilot-launch-prompt-states-the-worktree",
        "AssertionError: \"atk-ex --handoff This item's\" not found in "
        "'/backlog-item --auto atk-ex --handoff'",
    )
    def test_launch_copilot_states_the_prepared_worktree(self) -> None:
        """The worker is handed the path launch prepared, verbatim, at the end.

        Structure, not prose: the invocation prefix is unchanged (exactly one
        space before the note), the prepared path closes the line verbatim, and
        the whole prompt stays on one line. The path carries a space and a
        ``--`` so it cannot pass by accident.
        """
        fake = FakeHerdr()
        worktree = "/tmp/copilot worktree -- v2"
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.object(
                herdr_queue_runner, "prepare_worker_worktree", return_value=worktree
            ),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _out, err = self.run_main(
                ["launch", "--slug", "atk-ex", "--kind", "copilot", "--handoff"]
            )
        self.assertEqual(code, 0, err)
        prompt = fake.named("agent", "prompt")[0][3]
        self.assertTrue(prompt.startswith("/backlog-item --auto atk-ex --handoff"))
        self.assertIn("atk-ex --handoff This item's", prompt)
        self.assertTrue(prompt.endswith(f"Worktree: {worktree}"))
        self.assertNotIn("\n", prompt)

    @pytest.mark.regression(
        "copilot-launch-refuses-multiline-worktree-path",
        "AssertionError: 0 != 1",
    )
    def test_launch_copilot_refuses_a_multiline_worktree(self) -> None:
        """A path that cannot sit on one line is refused before a tab exists."""
        fake = FakeHerdr()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(
                herdr_queue_runner,
                "prepare_worker_worktree",
                return_value="/tmp/copilot\nworktree",
            ),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _out, err = self.run_main(
                ["launch", "--slug", "atk-example", "--kind", "copilot"]
            )
        self.assertEqual(code, 1)
        self.assertIn("one line", err)
        self.assertEqual(fake.named("tab", "create"), [])
        self.assertEqual(fake.named("agent", "prompt"), [])

    def test_launch_copilot_refuses_before_creating_a_tab(self) -> None:
        """A preparation refusal aborts the launch with no tab left behind."""
        fake = FakeHerdr()
        item = {
            "id": "atk-example",
            "related_files": [{"path": "/tmp/copilot-worktree-repo/f.py"}],
        }
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(
                herdr_queue_runner, "resolve_backlog_item", return_value=item
            ),
            mock.patch.object(
                herdr_queue_runner,
                "prepare_worker_worktree",
                side_effect=herdr_queue_runner.RefusedError(
                    "worktree setup failed for 'atk-example'"
                ),
            ),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _out, err = self.run_main(
                ["launch", "--slug", "atk-example", "--kind", "copilot"]
            )
        self.assertEqual(code, 1)
        self.assertIn("worktree setup failed", err)
        # The worktree is prepared before the tab exists, so there is nothing
        # to leak and nothing the operator has to close.
        self.assertEqual(fake.named("tab", "create"), [])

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


    def test_launch_copilot_passes_flags_without_a_plugin(self) -> None:
        fake = FakeHerdr()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.object(
                herdr_queue_runner.cli_common,
                "_run_copilot_acp",
                return_value=copilot_acp_result("gpt-5", "gpt-6-luna"),
            ),
            mock.patch.object(
                herdr_queue_runner,
                "prepare_worker_worktree",
                return_value="/tmp/copilot-item-worktree",
            ),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, _ = self.run_main([
                "launch",
                "--slug",
                "atk-example",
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
            self.assertNotIn("--plugin-dir", passthrough)
            self.assertIn("--model", passthrough)
            self.assertEqual(passthrough[passthrough.index("--model") + 1], "gpt-5")
            self.assertIn("--reasoning-effort", passthrough)
            self.assertEqual(
                passthrough[passthrough.index("--reasoning-effort") + 1],
                "high",
            )

            # Every copilot `agent start` carries --session-id so the launch
            # is nameable for a later --resume=<id>.
            self.assertIn("--session-id", passthrough)
            session_id = passthrough[passthrough.index("--session-id") + 1]
            self.assertEqual(uuid.UUID(session_id).version, 4)

            prompt = fake.named("agent", "prompt")[0]
            # The exact prompt is pinned by
            # test_launch_copilot_states_the_prepared_worktree. Here the
            # boundaries matter: the invocation is unchanged, joined to the
            # note by exactly one space, and the prepared worktree path ends
            # the line.
            self.assertIn("--auto atk-example This item's", prompt[3])
            self.assertTrue(
                prompt[3].endswith("Worktree: /tmp/copilot-item-worktree")
            )
            # A launch that omitted --handoff must not carry it anyway.
            self.assertNotIn("--handoff", prompt[3])

            summary = json.loads(out)
            self.assertEqual(summary["session_id"], session_id)

    def test_launch_copilot_passes_reasoning_effort_override(self) -> None:
        fake = FakeHerdr()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
            mock.patch.object(
                herdr_queue_runner,
                "prepare_worker_worktree",
                return_value="/tmp/copilot-item-worktree",
            ),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _, _ = self.run_main([
                "launch",
                "--slug",
                "atk-example",
                "--kind",
                "copilot",
                "--reasoning-effort",
                "medium",
            ])
            self.assertEqual(code, 0)
            start = fake.named("agent", "start")[0]
            passthrough = start[start.index("--") + 1 :]
            self.assertEqual(
                passthrough[passthrough.index("--reasoning-effort") + 1],
                "medium",
            )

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
                # Only a Copilot worker is told its worktree path.
                self.assertNotIn("Worktree:", fake.named("agent", "prompt")[0][3])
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
                herdr_queue_runner, "worker_safety", return_value=(False, "multiple repos")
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
            mock.patch.object(herdr_queue_runner, "worker_safety", return_value=(True, None)),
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
            mock.patch.object(herdr_queue_runner, "worker_safety", return_value=(True, None)),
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


class AgyPromptReceiptTests(DelegateTests):
    """An agy launch confirms delivery from agy's own history, never from the pane."""

    def setUp(self) -> None:
        super().setUp()
        self.mock_agy_trust()

    def launch_agy(
        self, fake: FakeHerdr
    ) -> tuple[int, str, str]:
        """Launch an agy worker against ``fake`` with a driven clock (no real waits)."""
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
            return self.run_main(
                ["launch", "--slug", "iron-lb-example", "--kind", "agy"]
            )

    @pytest.mark.regression(
        "agy-prompt-delivery-decided-from-pane-echo", "AssertionError: 1 != 0"
    )
    def test_delivered_prompt_confirmed_despite_wrapped_pane_echo(self) -> None:
        # agy reflows the echo at the pane width; the history record is intact.
        fake = FakeHerdr(
            pane_text="banner line\n/backlog-item --auto iron-lb-\n   example\n"
        )
        code, _, _ = self.launch_agy(fake)
        self.assertEqual(code, 0)
        self.assertEqual(len(fake.named("agent", "prompt")), 1)
        # No agy launch decision reads rendered text any more.
        self.assertEqual(fake.named("pane", "read"), [])

    @pytest.mark.regression(
        "agy-prompt-delivery-unconfirmed-resends",
        "AssertionError: 0 != 1",
    )
    def test_unconfirmed_delivery_refuses_without_resending(self) -> None:
        # The pane still shows the prompt (so pre-fix code believed it landed);
        # agy never recorded it, which is the only evidence that counts.
        fake = FakeHerdr(
            record_history=False,
            pane_text="/backlog-item --auto iron-lb-example",
        )
        code, _, err = self.launch_agy(fake)
        self.assertEqual(code, 1)
        self.assertEqual(len(fake.named("agent", "prompt")), 1)
        self.assertIn("history.jsonl", err)

    @pytest.mark.regression(
        "agy-prompt-delivery-workspace-mismatch",
        "AssertionError: 0 != 1",
    )
    def test_record_for_another_workspace_is_ignored(self) -> None:
        path = agy_history_file()

        def on_prompt(prompt: str) -> None:
            record = {
                "display": prompt,
                "timestamp": 0,
                "workspace": "/tmp/somewhere-else",
            }
            with path.open("ab") as handle:
                handle.write(json.dumps(record).encode("utf-8") + b"\n")

        fake = FakeHerdr(
            on_prompt=on_prompt,
            pane_text="/backlog-item --auto iron-lb-example",
        )
        code, _, _ = self.launch_agy(fake)
        self.assertEqual(code, 1)
        self.assertEqual(len(fake.named("agent", "prompt")), 1)

    @pytest.mark.regression(
        "agy-history-unparseable-line-passes",
        "AssertionError: 0 != 1",
    )
    def test_unparseable_history_line_refuses(self) -> None:
        path = agy_history_file()

        def on_prompt(_prompt: str) -> None:
            with path.open("ab") as handle:
                handle.write(b"not json\n")

        fake = FakeHerdr(
            on_prompt=on_prompt,
            pane_text="/backlog-item --auto iron-lb-example",
        )
        code, _, err = self.launch_agy(fake)
        self.assertEqual(code, 1)
        self.assertEqual(len(fake.named("agent", "prompt")), 1)
        self.assertIn("history.jsonl", err)

    @pytest.mark.regression(
        "agy-history-replaced-file-passes",
        "AssertionError: 0 != 1",
    )
    def test_replaced_history_file_refuses(self) -> None:
        path = agy_history_file()

        def on_prompt(prompt: str) -> None:
            replacement = path.with_suffix(".new")
            replacement.write_text(
                json.dumps(
                    {"display": prompt, "timestamp": 0, "workspace": "/tmp/item"}
                )
                + "\n",
                encoding="utf-8",
            )
            os.replace(replacement, path)

        fake = FakeHerdr(
            on_prompt=on_prompt,
            pane_text="/backlog-item --auto iron-lb-example",
        )
        code, _, _ = self.launch_agy(fake)
        self.assertEqual(code, 1)
        self.assertEqual(len(fake.named("agent", "prompt")), 1)

    @pytest.mark.regression(
        "agy-in-flight-record-credited-as-delivery",
        "AssertionError: 0 != 1",
    )
    def test_record_in_flight_at_baseline_is_not_credited(self) -> None:
        path = agy_history_file()
        path.write_bytes(
            b'{"display": "/backlog-item --auto iron-lb-example", '
            b'"workspace": "/tmp/item"'
        )

        def on_prompt(_prompt: str) -> None:
            with path.open("ab") as handle:
                handle.write(b"}\n")

        fake = FakeHerdr(
            on_prompt=on_prompt,
            pane_text="/backlog-item --auto iron-lb-example",
        )
        code, _, _ = self.launch_agy(fake)
        self.assertEqual(code, 1)

    def test_in_flight_record_then_real_one_confirms(self) -> None:
        """Control for the skip: the pre-send record is dropped, ours still counts.

        The pre-send record carries a *different* prompt, so a pass cannot come
        from crediting it; only the skip of exactly one record plus this
        launch's own record explains it.
        """
        path = agy_history_file()
        path.write_bytes(
            b'{"display": "/backlog-item --auto some-earlier-item", '
            b'"workspace": "/tmp/item"'
        )
        fake = FakeHerdr()

        def on_prompt(prompt: str) -> None:
            with path.open("ab") as handle:
                handle.write(b"}\n")
            fake.write_history(prompt)

        fake.on_prompt = on_prompt
        code, _, _ = self.launch_agy(fake)
        self.assertEqual(code, 0)
        self.assertEqual(len(fake.named("agent", "prompt")), 1)

    def test_unconfirmed_delivery_carries_the_unconfirmed_code(self) -> None:
        """The refusal code is what callers and the foreman key on."""
        baseline = herdr_queue_runner.agy_history_baseline()
        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            herdr_queue_runner.confirm_agy_prompt_receipt(
                pane="w9:pN",
                tab="w9:tN",
                prompt="/backlog-item --auto iron-lb-example",
                workspace="/tmp/item",
                baseline=baseline,
                timeout_s=0.0,
            )
        self.assertEqual(ctx.exception.code, "prompt_unconfirmed")

    def test_shrunk_history_file_refuses(self) -> None:
        """Same inode, fewer bytes: growth is the only thing that can confirm."""
        path = agy_history_file()
        path.write_bytes(
            b'{"display": "earlier", "workspace": "/tmp/item"}\n'
        )
        baseline = herdr_queue_runner.agy_history_baseline()
        path.write_bytes(b"")
        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            herdr_queue_runner.agy_prompt_delivered(
                "/backlog-item --auto iron-lb-example",
                "/tmp/item",
                baseline,
            )
        self.assertIn("shrank", str(ctx.exception))

    def test_line_that_terminates_into_garbage_refuses(self) -> None:
        """Bytes arriving in pieces are fine; the completed line must still parse."""
        path = agy_history_file()
        baseline = herdr_queue_runner.agy_history_baseline()
        with path.open("ab") as handle:
            handle.write(b'{"display": "/backlog-item --auto iron-lb-example"')
        # Undelivered at this point: nothing terminated, so nothing to judge.
        self.assertFalse(
            herdr_queue_runner.agy_prompt_delivered(
                "/backlog-item --auto iron-lb-example", "/tmp/item", baseline
            )
        )
        with path.open("ab") as handle:
            handle.write(b" trailing garbage\n")
        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            herdr_queue_runner.agy_prompt_delivered(
                "/backlog-item --auto iron-lb-example", "/tmp/item", baseline
            )
        self.assertIn("non-JSON", str(ctx.exception))

    def test_blank_line_in_history_refuses(self) -> None:
        path = agy_history_file()
        baseline = herdr_queue_runner.agy_history_baseline()
        with path.open("ab") as handle:
            handle.write(b"\n")
        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            herdr_queue_runner.agy_prompt_delivered(
                "/backlog-item --auto iron-lb-example",
                "/tmp/item",
                baseline,
            )
        self.assertIn("blank line", str(ctx.exception))

    def test_record_after_a_match_is_still_validated(self) -> None:
        path = agy_history_file()
        baseline = herdr_queue_runner.agy_history_baseline()
        with path.open("ab") as handle:
            handle.write(
                json.dumps(
                    {
                        "display": "/backlog-item --auto iron-lb-example",
                        "workspace": "/tmp/item",
                    }
                ).encode("utf-8")
                + b"\n"
                + b'{"renamed": "field"}\n'
            )
        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            herdr_queue_runner.agy_prompt_delivered(
                "/backlog-item --auto iron-lb-example",
                "/tmp/item",
                baseline,
            )
        self.assertIn("display", str(ctx.exception))


class ProbeSubcommandTests(DelegateTests):
    """Subcommand `probe --kind <kind>` verifies agent readiness and closes the scratch tab."""

    def setUp(self) -> None:
        super().setUp()
        self.mock_agy_trust()

    def test_probe_default_cwd_is_temp_dir_and_removed(self) -> None:
        pi_probe_session().unlink(missing_ok=True)
        self.addCleanup(pi_probe_session().unlink, True)
        fake = FakeHerdr(
            agent_get=pi_agent_get_response(),
            on_prompt=write_pi_probe_prompt,
        )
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
        codex_home = Path.home() / "codex-probe-home-all-kinds"
        codex_home.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, codex_home, True)
        pi_probe_session().unlink(missing_ok=True)
        self.addCleanup(pi_probe_session().unlink, True)
        for kind in ("pi", "copilot", "agy", "codex"):
            fake = FakeHerdr()
            if kind == "pi":
                fake.agent_get = pi_agent_get_response()
                fake.on_prompt = write_pi_probe_prompt
            elif kind == "copilot":

                def on_copilot_prompt(prompt: str) -> None:
                    start = next(
                        c for c in fake.named("agent", "start") if "--session-id" in c
                    )
                    write_copilot_probe_prompt(
                        prompt, start[start.index("--session-id") + 1]
                    )

                fake.on_prompt = on_copilot_prompt
            elif kind == "codex":

                def on_codex_prompt(prompt: str) -> None:
                    write_codex_probe_prompt(prompt, fake.cwd or "")

                fake.on_prompt = on_codex_prompt
            with (
                mock.patch.object(herdr_queue_runner, "herdr", fake),
                mock.patch.object(
                    herdr_queue_runner, "codex_writable_roots", return_value=["/tmp/data"]
                ),
                mock.patch.object(herdr_queue_runner.time, "sleep", lambda _s: None),
                mock.patch.dict(
                    os.environ,
                    {"HERDR_ENV": "1", "CODEX_HOME": str(codex_home)},
                ),
            ):
                code, out, err = self.run_main(["probe", "--kind", kind])
                self.assertEqual(code, 0)
                self.assertIn(f"probe {kind}: PASS", out)
                self.assertEqual(len(fake.named("tab", "create")), 1)
                self.assertEqual(len(fake.named("agent", "start")), 1)
                self.assertEqual(len(fake.named("agent", "prompt")), 1)
                if kind == "copilot":
                    start = fake.named("agent", "start")[0]
                    passthrough = start[start.index("--") + 1 :]
                    self.assertEqual(
                        passthrough[
                            passthrough.index("--reasoning-effort") + 1
                        ],
                        "high",
                    )
                # Tab is always closed on completion
                self.assertEqual(len(fake.named("tab", "close")), 1)
                self.assertEqual(fake.named("tab", "close")[0][2], "w9:tN")

    @pytest.mark.regression(
        "agy-probe-receipt-decided-from-pane-echo",
        "AssertionError: 0 != 1",
    )
    def test_probe_failure_reports_fail_and_closes_tab(self) -> None:
        # agy never records the submission: nothing may be inferred from the pane.
        fake = FakeHerdr(
            record_history=False,
            # An exact pane echo: the pre-fix check read this and passed, which
            # is the behaviour this test pins as no longer decisive.
            pane_text=herdr_queue_runner.PROBE_PROMPT,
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
            # One submission only: a probe never re-sends what it sent.
            self.assertEqual(len(fake.named("agent", "prompt")), 1)
            # Tab is still closed on failure!
            self.assertEqual(len(fake.named("tab", "close")), 1)
            self.assertEqual(fake.named("tab", "close")[0][2], "w9:tN")


class StructuredProbeReceiptTests(DelegateTests):
    """Probe receipt from each worker's own structured session record.

    The pane echo is deliberately set to a non-matching string on every success
    case and to the exact prompt on every failure case: the old pane-echo path
    therefore gives the opposite result before the fix.
    """

    def setUp(self) -> None:
        super().setUp()
        self.codex_home = Path.home() / "codex-probe-home"
        self.codex_home.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, self.codex_home, True)
        home_patch = mock.patch.dict(
            os.environ, {"CODEX_HOME": str(self.codex_home)}
        )
        home_patch.start()
        self.addCleanup(home_patch.stop)
        pi_probe_session().unlink(missing_ok=True)
        shutil.rmtree(herdr_queue_runner.copilot_session_dir(), ignore_errors=True)

    def _pi_agent_get(self, path: Path) -> dict[str, object]:
        return pi_agent_get_response(path)

    def _run_probe(
        self, fake: FakeHerdr, kind: str, *, advance_clock: bool = False
    ) -> tuple[int, str, str]:
        clock = [100.0]

        def sleep(_seconds: float) -> None:
            clock[0] += 10.0

        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(herdr_queue_runner, "herdr", fake))
            stack.enter_context(
                mock.patch.object(
                    herdr_queue_runner,
                    "codex_writable_roots",
                    return_value=["/tmp/data"],
                )
            )
            stack.enter_context(
                mock.patch.object(
                    herdr_queue_runner.time, "monotonic", lambda: clock[0]
                )
            )
            stack.enter_context(
                mock.patch.object(
                    herdr_queue_runner.time, "sleep", sleep if advance_clock else lambda _s: None
                )
            )
            stack.enter_context(
                mock.patch.dict(
                    os.environ,
                    {"HERDR_ENV": "1", "CODEX_HOME": str(self.codex_home)},
                )
            )
            return self.run_main(["probe", "--kind", kind])

    @pytest.mark.regression(
        "pi-probe-receipt-uses-session-jsonl", "AssertionError: 1 != 0"
    )
    def test_probe_pi_structured_success(self) -> None:
        fake = FakeHerdr(
            pane_text="unrelated pane text",
            agent_get=self._pi_agent_get(pi_probe_session()),
            on_prompt=write_pi_probe_prompt,
        )
        code, out, err = self._run_probe(fake, "pi")
        self.assertEqual(code, 0)
        self.assertIn("probe pi: PASS", out)
        self.assertEqual(len(fake.named("agent", "prompt")), 1)
        self.assertEqual(fake.named("pane", "read"), [])

    @pytest.mark.regression(
        "copilot-probe-receipt-uses-events-jsonl", "AssertionError: 1 != 0"
    )
    def test_probe_copilot_structured_success(self) -> None:
        fake = FakeHerdr(pane_text="unrelated pane text")

        def on_prompt(prompt: str) -> None:
            start = next(
                c for c in fake.named("agent", "start") if "--session-id" in c
            )
            write_copilot_probe_prompt(
                prompt, start[start.index("--session-id") + 1]
            )

        fake.on_prompt = on_prompt
        code, out, err = self._run_probe(fake, "copilot")
        self.assertEqual(code, 0)
        self.assertIn("probe copilot: PASS", out)
        self.assertEqual(len(fake.named("agent", "prompt")), 1)
        self.assertEqual(fake.named("pane", "read"), [])

    @pytest.mark.regression(
        "codex-probe-receipt-uses-rollout-jsonl", "AssertionError: 1 != 0"
    )
    def test_probe_codex_structured_success_with_marker(self) -> None:
        fake = FakeHerdr(pane_text="unrelated pane text")

        def on_prompt(prompt: str) -> None:
            write_codex_probe_prompt(prompt, fake.cwd or "")

        fake.on_prompt = on_prompt
        code, out, err = self._run_probe(fake, "codex")
        self.assertEqual(code, 0)
        self.assertIn("probe codex: PASS", out)
        prompts = fake.named("agent", "prompt")
        self.assertEqual(len(prompts), 1)
        self.assertIn("probe-token-", prompts[0][3])
        self.assertEqual(fake.named("pane", "read"), [])

    @pytest.mark.regression(
        "pi-probe-pane-echo-no-longer-decides", "AssertionError: 0 != 1"
    )
    def test_probe_pi_echo_only_fails_without_resend(self) -> None:
        fake = FakeHerdr(
            pane_text=herdr_queue_runner.PROBE_PROMPT,
            agent_get=self._pi_agent_get(pi_probe_session()),
        )
        code, out, err = self._run_probe(fake, "pi", advance_clock=True)
        self.assertEqual(code, 1)
        self.assertIn("probe pi: FAIL", err)
        self.assertIn("none matching", err)
        self.assertEqual(len(fake.named("agent", "prompt")), 1)
        self.assertEqual(fake.named("pane", "read"), [])
        self.assertEqual(len(fake.named("tab", "close")), 1)

    @pytest.mark.regression(
        "copilot-probe-pane-echo-no-longer-decides", "AssertionError: 0 != 1"
    )
    def test_probe_copilot_echo_only_fails_without_resend(self) -> None:
        fake = FakeHerdr(pane_text=herdr_queue_runner.PROBE_PROMPT)
        code, out, err = self._run_probe(fake, "copilot", advance_clock=True)
        self.assertEqual(code, 1)
        self.assertIn("probe copilot: FAIL", err)
        self.assertIn("none matching", err)
        self.assertEqual(len(fake.named("agent", "prompt")), 1)
        self.assertEqual(fake.named("pane", "read"), [])
        self.assertEqual(len(fake.named("tab", "close")), 1)

    @pytest.mark.regression(
        "codex-probe-pane-echo-no-longer-decides", "AssertionError: 0 != 1"
    )
    def test_probe_codex_echo_only_fails_without_resend(self) -> None:
        fake = FakeHerdr(pane_text=herdr_queue_runner.PROBE_PROMPT)
        code, out, err = self._run_probe(fake, "codex", advance_clock=True)
        self.assertEqual(code, 1)
        self.assertIn("probe codex: FAIL", err)
        self.assertIn("none matching", err)
        self.assertEqual(len(fake.named("agent", "prompt")), 1)
        self.assertEqual(fake.named("pane", "read"), [])
        self.assertEqual(len(fake.named("tab", "close")), 1)

    @pytest.mark.regression(
        "pi-probe-baseline-refuses-before-prompt", "AssertionError: 0 != 1"
    )
    def test_probe_pi_missing_session_path_refuses_before_prompt(self) -> None:
        fake = FakeHerdr(
            pane_text=herdr_queue_runner.PROBE_PROMPT,
            agent_get={"result": {}},
        )
        code, out, err = self._run_probe(fake, "pi", advance_clock=True)
        self.assertEqual(code, 1)
        self.assertIn("no pi session path", err)
        self.assertNotIn("prompt_unconfirmed", err)
        self.assertEqual(fake.named("agent", "prompt"), [])

    def test_pi_predicate_refuses_drift_after_a_match(self) -> None:
        write_pi_probe_prompt(herdr_queue_runner.PROBE_PROMPT)
        path = pi_probe_session()
        with path.open("ab") as handle:
            handle.write(b"\n")
        baseline = herdr_queue_runner.PromptReceiptBaseline(
            kind="pi", files=((path, 0, None, 0),)
        )
        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            herdr_queue_runner.pi_prompt_delivered(
                herdr_queue_runner.PROBE_PROMPT, baseline
            )
        self.assertIn("blank line", str(ctx.exception))

    def test_copilot_tool_event_with_data_is_not_drift(self) -> None:
        session_id = "probe-session"
        prompt = herdr_queue_runner.PROBE_PROMPT
        write_copilot_probe_prompt(prompt, session_id)
        path = herdr_queue_runner.copilot_session_dir() / session_id / "events.jsonl"
        with path.open("ab") as handle:
            handle.write(
                json.dumps(
                    {
                        "type": "tool.execution_start",
                        "data": {"toolName": "bash", "arguments": {}},
                    }
                ).encode("utf-8")
                + b"\n"
            )
        baseline = herdr_queue_runner.PromptReceiptBaseline(
            kind="copilot", files=((path, 0, None, 0),)
        )
        self.assertTrue(herdr_queue_runner.copilot_prompt_delivered(prompt, baseline))

    def test_copilot_renamed_carrier_refuses(self) -> None:
        session_id = "probe-session"
        path = herdr_queue_runner.copilot_session_dir() / session_id / "events.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(
            json.dumps(
                {
                    "type": "user.message.renamed",
                    "data": {"content": herdr_queue_runner.PROBE_PROMPT},
                }
            ).encode("utf-8")
            + b"\n"
        )
        baseline = herdr_queue_runner.PromptReceiptBaseline(
            kind="copilot", files=((path, 0, None, 0),)
        )
        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            herdr_queue_runner.copilot_prompt_delivered(
                herdr_queue_runner.PROBE_PROMPT, baseline
            )
        self.assertIn("copilot's schema", str(ctx.exception))

    def test_confirm_wrapper_wraps_drift_with_unconfirmed_code(self) -> None:
        write_pi_probe_prompt(herdr_queue_runner.PROBE_PROMPT)
        path = pi_probe_session()
        with path.open("ab") as handle:
            handle.write(b"\n")
        baseline = herdr_queue_runner.PromptReceiptBaseline(
            kind="pi", files=((path, 0, None, 0),)
        )
        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            herdr_queue_runner.confirm_session_prompt_receipt(
                kind="pi",
                tab="w9:tN",
                prompt=herdr_queue_runner.PROBE_PROMPT,
                baseline=baseline,
                timeout_s=0.0,
            )
        self.assertEqual(ctx.exception.code, "prompt_unconfirmed")
        self.assertIn("blank line", str(ctx.exception))

    def test_pi_in_flight_record_is_not_credited(self) -> None:
        path = pi_probe_session()
        path.parent.mkdir(parents=True, exist_ok=True)
        record = json.dumps(
            {
                "type": "message",
                "message": {"role": "user", "content": herdr_queue_runner.PROBE_PROMPT},
            }
        ).encode("utf-8")
        path.write_bytes(record)
        baseline = herdr_queue_runner.PromptReceiptBaseline(
            kind="pi", files=((path, 0, None, len(record)),)
        )
        path.write_bytes(record + b"\n")
        self.assertFalse(
            herdr_queue_runner.pi_prompt_delivered(
                herdr_queue_runner.PROBE_PROMPT, baseline
            )
        )

    def test_codex_malformed_payload_after_match_refuses(self) -> None:
        cwd = str(self.codex_home)
        marker = "probe-marker"
        prompt = f"{herdr_queue_runner.PROBE_PROMPT}\nprobe-token-{marker}"
        write_codex_probe_prompt(prompt, cwd)
        path = (
            self.codex_home
            / "sessions"
            / "2026"
            / "12"
            / "08"
            / "rollout-probe.jsonl"
        )
        with path.open("ab") as handle:
            handle.write(
                json.dumps({"type": "response_item", "payload": None}).encode("utf-8")
                + b"\n"
            )
        baseline = herdr_queue_runner.PromptReceiptBaseline(
            kind="codex", marker=marker
        )
        with self.assertRaises(herdr_queue_runner.RefusedError):
            herdr_queue_runner.codex_prompt_delivered(prompt, baseline)

    def test_confirm_timeout_names_a_missing_session_file(self) -> None:
        path = pi_probe_session()
        baseline = herdr_queue_runner.PromptReceiptBaseline(
            kind="pi", files=((path, 0, None, 0),)
        )
        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            herdr_queue_runner.confirm_session_prompt_receipt(
                kind="pi",
                tab="w9:tN",
                prompt=herdr_queue_runner.PROBE_PROMPT,
                baseline=baseline,
                timeout_s=0.0,
            )
        self.assertIn(str(path), str(ctx.exception))

    def test_pi_shrunk_in_flight_tail_refuses(self) -> None:
        path = pi_probe_session()
        path.parent.mkdir(parents=True, exist_ok=True)
        complete = (
            json.dumps(
                {
                    "type": "message",
                    "message": {"role": "user", "content": "earlier"},
                }
            ).encode("utf-8")
            + b"\n"
        )
        path.write_bytes(complete + b"partial")
        identity, size, offset = herdr_queue_runner._jsonl_baseline_at(path)
        baseline = herdr_queue_runner.PromptReceiptBaseline(
            kind="pi", files=((path, offset, identity, size - offset),)
        )
        path.write_bytes(complete)
        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            herdr_queue_runner.pi_prompt_delivered(
                herdr_queue_runner.PROBE_PROMPT, baseline
            )
        self.assertIn("shrank", str(ctx.exception))

    def test_codex_string_content_refuses(self) -> None:
        cwd = str(self.codex_home)
        marker = "probe-marker"
        prompt = f"{herdr_queue_runner.PROBE_PROMPT}\nprobe-token-{marker}"
        directory = self.codex_home / "sessions" / "2026" / "12" / "08"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "rollout-probe.jsonl"
        records = [
            {"type": "session_meta", "payload": {"id": "probe", "cwd": cwd}},
            {
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": prompt},
            },
        ]
        path.write_bytes(
            b"".join(json.dumps(r).encode("utf-8") + b"\n" for r in records)
        )
        baseline = herdr_queue_runner.PromptReceiptBaseline(
            kind="codex", marker=marker
        )
        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            herdr_queue_runner.codex_prompt_delivered(prompt, baseline)
        self.assertIn("content list", str(ctx.exception))

    def test_codex_rollout_that_did_not_grow_is_not_delivered(self) -> None:
        cwd = str(self.codex_home)
        marker = "probe-marker"
        prompt = f"{herdr_queue_runner.PROBE_PROMPT}\nprobe-token-{marker}"
        write_codex_probe_prompt(prompt, cwd)
        path = (
            self.codex_home / "sessions" / "2026" / "12" / "08"
            / "rollout-probe.jsonl"
        )
        baseline = herdr_queue_runner.PromptReceiptBaseline(
            kind="codex", marker=marker, codex_sizes=((path, path.stat().st_size),)
        )
        self.assertFalse(herdr_queue_runner.codex_prompt_delivered(prompt, baseline))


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

    @pytest.mark.regression(
        "agy-trust-diagnosis-from-dialog-wording",
        "AssertionError: 'trustedWorkspaces' not found in "
        "'[herdr_queue_runner] blocked during startup\n'",
    )
    def test_launch_reports_untrusted_workspace_as_possible_cause(self) -> None:
        """The settings fact reaches the CLI when the worktree was never trusted."""
        fake = FakeHerdr()
        with tempfile.TemporaryDirectory() as td:
            settings = Path(td) / "settings.json"
            settings.write_text(
                json.dumps({"trustedWorkspaces": []}), encoding="utf-8"
            )
            with (
                mock.patch.object(
                    herdr_queue_runner,
                    "herdr",
                    side_effect=self._start_blocked(fake),
                ),
                mock.patch.object(
                    herdr_queue_runner,
                    "prepare_worker_worktree",
                    return_value="/tmp/item worktree",
                ),
                mock.patch.object(
                    herdr_queue_runner.agy_workspace_trust, "prune_trusted"
                ),
                mock.patch.object(herdr_queue_runner.agy_workspace_trust, "ensure_trusted"),
                mock.patch.object(
                    herdr_queue_runner.agy_workspace_trust,
                    "settings_path",
                    return_value=settings,
                ),
                mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
            ):
                code, _, err = self.run_main(
                    ["launch", "--slug", "iron-lb-example", "--kind", "agy"]
                )
        self.assertEqual(code, 1)
        self.assertIn("blocked during startup", err)
        self.assertIn("trustedWorkspaces", err)

    @pytest.mark.regression(
        "agy-trust-diagnosis-from-dialog-wording-probe",
        "AssertionError: 'trustedWorkspaces' not found in 'probe agy: FAIL "
        "(blocked during startup)\n'",
    )
    def test_probe_reports_untrusted_workspace_as_possible_cause(self) -> None:
        fake = FakeHerdr()
        with tempfile.TemporaryDirectory() as td:
            settings = Path(td) / "settings.json"
            settings.write_text(
                json.dumps({"trustedWorkspaces": []}), encoding="utf-8"
            )
            with (
                mock.patch.object(
                    herdr_queue_runner,
                    "herdr",
                    side_effect=self._start_blocked(fake),
                ),
                mock.patch.object(
                    herdr_queue_runner.agy_workspace_trust, "prune_trusted"
                ),
                mock.patch.object(herdr_queue_runner.agy_workspace_trust, "ensure_trusted"),
                mock.patch.object(
                    herdr_queue_runner.agy_workspace_trust, "remove_trusted"
                ),
                mock.patch.object(
                    herdr_queue_runner.agy_workspace_trust,
                    "settings_path",
                    return_value=settings,
                ),
                mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
            ):
                code, _, err = self.run_main(["probe", "--kind", "agy"])
        self.assertEqual(code, 1)
        self.assertIn("probe agy: FAIL", err)
        self.assertIn("trustedWorkspaces", err)

    @staticmethod
    def _start_blocked(fake: FakeHerdr) -> Callable[[list[str]], dict[str, object]]:
        """``fake``, with ``agent start`` refusing as herdr does on a blocked pane."""

        def herdr_call(argv: list[str]) -> dict[str, object]:
            if argv[:2] == ["agent", "start"]:
                raise herdr_queue_runner.RefusedError(
                    "blocked during startup", code="agent_not_ready"
                )
            return fake(argv)

        return herdr_call


class AgyLoginCheckTests(unittest.TestCase):
    """`agy usage`'s exit status is the whole login check; nothing parses log text."""

    def run_probe(self, **kwargs: object) -> None:
        herdr_queue_runner.probe_agy_login(**kwargs)  # type: ignore[arg-type]

    def test_exit_zero_passes(self) -> None:
        calls: list[list[str]] = []

        def run_command(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(argv))
            return subprocess.CompletedProcess(list(argv), 0, "usage", "")

        self.run_probe(run_command=run_command)
        self.assertEqual(calls, [["agy", "usage"]])

    def test_nonzero_exit_refuses_with_exit_code(self) -> None:
        def run_command(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(list(argv), 3, "", "gateway said no")

        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            self.run_probe(run_command=run_command)
        self.assertIn("exited 3", str(ctx.exception))
        self.assertIn("gateway said no", str(ctx.exception))

    def test_empty_stderr_falls_back_to_stdout(self) -> None:
        def run_command(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(list(argv), 1, "Please sign in", "")

        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            self.run_probe(run_command=run_command)
        self.assertIn("Please sign in", str(ctx.exception))

    def test_stderr_is_redacted(self) -> None:
        secret = "ya29.super-secret-access-token-value"

        def run_command(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                list(argv),
                1,
                "",
                f"Authorization: Bearer {secret}; status: 401",
            )

        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            self.run_probe(run_command=run_command)
        self.assertNotIn(secret, str(ctx.exception))
        # Control: the handler kept the diagnostic rather than dropping it.
        self.assertIn("status: 401", str(ctx.exception))

    def test_timeout_refuses(self) -> None:
        def run_command(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(cmd=list(argv), timeout=1)

        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            self.run_probe(run_command=run_command)
        self.assertIn("did not finish within", str(ctx.exception))

    def test_missing_binary_refuses(self) -> None:
        def run_command(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            raise FileNotFoundError(2, "No such file or directory", "agy")

        with self.assertRaises(herdr_queue_runner.RefusedError) as ctx:
            self.run_probe(run_command=run_command)
        self.assertIn("could not run", str(ctx.exception))


class AgyLoginLaunchTests(DelegateTests):
    """A logged-out agy is refused before a tab exists, whatever cli.log says."""

    def setUp(self) -> None:
        super().setUp()
        self.mock_agy_trust()
        self.agy_usage_rc = 1
        self.agy_usage_stderr = "Error: Please sign in to view account usage."
        cli_log = agy_config_dir() / "cli.log"
        # The reworded log an English-sentence check would have missed.
        cli_log.write_text(
            "Error: You must sign in to Antigravity before using the CLI\n",
            encoding="utf-8",
        )
        self.addCleanup(cli_log.unlink, True)

    @pytest.mark.regression(
        "agy-login-requires-cli-log-wording",
        "AssertionError: 0 != 1",
    )
    def test_launch_refuses_before_creating_a_tab(self) -> None:
        fake = FakeHerdr()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(
                herdr_queue_runner, "prepare_worker_worktree", return_value="/tmp/item"
            ),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _, err = self.run_main(
                ["launch", "--slug", "iron-lb-example", "--kind", "agy"]
            )
        self.assertEqual(code, 1)
        self.assertIn("account usage", err)
        self.assertEqual(fake.named("tab", "create"), [])

    def test_launch_refuses_when_agy_cannot_run_at_all(self) -> None:
        fake = FakeHerdr()
        self.agy_usage_exc = FileNotFoundError(2, "No such file or directory", "agy")
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.object(
                herdr_queue_runner, "prepare_worker_worktree", return_value="/tmp/item"
            ),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, _, err = self.run_main(
                ["launch", "--slug", "iron-lb-example", "--kind", "agy"]
            )
        self.assertEqual(code, 1)
        self.assertIn("agy", err)
        self.assertEqual(fake.named("tab", "create"), [])

    @pytest.mark.regression(
        "agy-login-requires-cli-log-wording-probe",
        "AssertionError: 0 != 1",
    )
    def test_probe_refuses_before_creating_a_tab(self) -> None:
        fake = FakeHerdr()
        with (
            mock.patch.object(herdr_queue_runner, "herdr", fake),
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
        ):
            code, out, err = self.run_main(["probe", "--kind", "agy"])
        self.assertEqual(code, 1)
        self.assertIn("probe agy: FAIL", err)
        self.assertEqual(fake.named("tab", "create"), [])


class TrustPromptRefusalTests(unittest.TestCase):
    """The trust diagnosis is decided by trustedWorkspaces, never by dialog wording."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.settings = self.tmp / "settings.json"

    def write_settings(self, trusted: list[str]) -> None:
        self.settings.write_text(
            json.dumps({"trustedWorkspaces": trusted}), encoding="utf-8"
        )

    def refusal(self, cwd: Path) -> herdr_queue_runner.RefusedError:
        exc = herdr_queue_runner.RefusedError("blocked", code="agent_not_ready")
        with mock.patch.object(
            herdr_queue_runner.agy_workspace_trust,
            "settings_path",
            return_value=self.settings,
        ):
            return herdr_queue_runner.trust_prompt_refusal(
                cwd=str(cwd), kind="agy", exc=exc
            )

    def test_non_agent_not_ready_passes_through(self) -> None:
        exc = herdr_queue_runner.RefusedError("blocked", code="timeout")
        out = herdr_queue_runner.trust_prompt_refusal(
            cwd="/tmp/x", kind="agy", exc=exc
        )
        self.assertIs(out, exc)

    def test_non_agy_passes_through(self) -> None:
        exc = herdr_queue_runner.RefusedError("blocked", code="agent_not_ready")
        out = herdr_queue_runner.trust_prompt_refusal(
            cwd="/tmp/x", kind="pi", exc=exc
        )
        self.assertIs(out, exc)

    def test_untrusted_workspace_reported_as_possible_cause(self) -> None:
        self.write_settings([])
        worktree = self.tmp / "worktree"
        worktree.mkdir()
        out = self.refusal(worktree)
        self.assertEqual(out.code, "agent_not_ready")
        self.assertIn("blocked", str(out))
        self.assertIn("trustedWorkspaces", str(out))
        self.assertIn(str(worktree.resolve()), str(out))

    def test_trusted_workspace_passes_the_original_failure_through(self) -> None:
        worktree = self.tmp / "worktree"
        worktree.mkdir()
        self.write_settings([str(worktree.resolve())])
        exc = herdr_queue_runner.RefusedError("blocked", code="agent_not_ready")
        with mock.patch.object(
            herdr_queue_runner.agy_workspace_trust,
            "settings_path",
            return_value=self.settings,
        ):
            out = herdr_queue_runner.trust_prompt_refusal(
                cwd=str(worktree), kind="agy", exc=exc
            )
        self.assertIs(out, exc)

    def test_symlinked_workspace_matches_the_stored_resolved_entry(self) -> None:
        real = self.tmp / "real-worktree"
        real.mkdir()
        link = self.tmp / "link-worktree"
        link.symlink_to(real, target_is_directory=True)
        self.write_settings([str(real.resolve())])
        exc = herdr_queue_runner.RefusedError("blocked", code="agent_not_ready")
        with mock.patch.object(
            herdr_queue_runner.agy_workspace_trust,
            "settings_path",
            return_value=self.settings,
        ):
            out = herdr_queue_runner.trust_prompt_refusal(
                cwd=str(link), kind="agy", exc=exc
            )
        self.assertIs(out, exc)

    def test_unreadable_settings_keeps_the_failure_and_names_the_gap(self) -> None:
        out = self.refusal(self.tmp / "worktree")
        self.assertEqual(out.code, "agent_not_ready")
        self.assertIn("blocked", str(out))
        self.assertIn("cannot read agy trust settings", str(out))


class WorkerCredentialTests(unittest.TestCase):
    """A marked worker's git fails before any credential prompt, but keeps
    the user's non-credential git settings."""

    def test_worker_env_points_every_marked_kind_at_the_worker_git_config(
        self,
    ) -> None:
        expected = (
            "GIT_CONFIG_GLOBAL="
            f"{herdr_queue_runner.worker_gh_config_dir().with_name('worker-gitconfig')}"
        )
        for kind in herdr_queue_runner.WORKER_MARKED_KINDS:
            with self.subTest(kind=kind):
                argv = herdr_queue_runner.build_tab_argv(
                    cwd="/tmp", label="x", kind=kind, worker_slug="atk-foo"
                )
                self.assertIn(
                    expected,
                    [argv[i + 1] for i, a in enumerate(argv) if a == "--env"],
                )
        codex = herdr_queue_runner.build_tab_argv(
            cwd="/tmp", label="x", kind="codex", worker_slug="atk-foo"
        )
        self.assertFalse(
            any(
                value.startswith("GIT_CONFIG_GLOBAL=")
                for value in (
                    codex[i + 1] for i, a in enumerate(codex) if a == "--env"
                )
            )
        )

    def test_copilot_worker_gets_toolkit_launcher_on_path(self) -> None:
        home = Path("/tmp/copilot-worker-home")
        path = "/usr/bin:/bin"
        with mock.patch.dict(
            os.environ, {"HOME": str(home), "PATH": path}, clear=False
        ):
            argv = herdr_queue_runner.build_tab_argv(
                cwd="/tmp",
                label="copilot-worker",
                kind="copilot",
                worker_slug="atk-foo",
            )

        env_pairs = [
            argv[index + 1]
            for index, value in enumerate(argv)
            if value == "--env"
        ]
        self.assertIn(
            f"PATH={home / '.agent-toolkit' / 'scripts'}{os.pathsep}{path}",
            env_pairs,
        )
        with mock.patch.dict(os.environ, {"HOME": str(home), "PATH": ""}, clear=False):
            self.assertEqual(
                herdr_queue_runner.copilot_worker_path(),
                str(home / ".agent-toolkit" / "scripts"),
            )

    def test_reset_does_not_include_the_worker_config_in_itself(self) -> None:
        worker_cfg = herdr_queue_runner.worker_gh_config_dir().with_name(
            "worker-gitconfig"
        )
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(worker_cfg)}):
            herdr_queue_runner.reset_worker_gh_config_dir()
        self.assertTrue(worker_cfg.exists())
        self.assertNotIn(str(worker_cfg), worker_cfg.read_text())

    def test_reset_keeps_inherited_config_when_destination_is_a_symlink(
        self,
    ) -> None:
        base = Path(tempfile.mkdtemp(dir=str(Path.home())))
        external = base / "global"
        external.write_text("[user]\n\tname = External User\n")
        worker_cfg = herdr_queue_runner.worker_gh_config_dir().with_name(
            "worker-gitconfig"
        )
        worker_cfg.parent.mkdir(parents=True, exist_ok=True)
        worker_cfg.unlink(missing_ok=True)
        worker_cfg.symlink_to(external)
        self.addCleanup(worker_cfg.unlink, missing_ok=True)
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(external)}):
            herdr_queue_runner.reset_worker_gh_config_dir()
        self.assertIn(str(external), worker_cfg.read_text())
        self.assertFalse(worker_cfg.is_symlink())

    @pytest.mark.allow_real_subprocess  # real git, local scripts only, no network
    def test_worker_git_config_stops_git_before_any_helper_or_askpass(self) -> None:
        base = Path(tempfile.mkdtemp(dir=str(Path.home())))
        xdg = base / "xdg" / "git"
        xdg.mkdir(parents=True)
        marks = base / "marks.log"
        sentinel = f"!{base / 'helper.sh'}"
        (base / "helper.sh").write_text(
            f'#!/bin/sh\necho helper >> "{marks}"\nexit 1\n'
        )
        (base / "askpass.sh").write_text(
            f'#!/bin/sh\necho askpass >> "{marks}"\nexit 1\n'
        )
        for name in ("helper.sh", "askpass.sh"):
            (base / name).chmod(0o700)
        # The '#' in this path must survive the generated config's quoting.
        inherited = base / "profile#team.gitconfig"
        inherited.write_text(
            "[user]\n\temail = inherited@invalid\n"
            f"[credential]\n\thelper = {sentinel}\n"
        )
        (xdg / "config").write_text(
            "[user]\n\tname = XDG User\n"
            "[core]\n\thookspath = /tmp/worker-hooks\n"
            "[commit]\n\tgpgsign = true\n"
            f"[credential]\n\thelper = {sentinel}\n"
        )
        home_cfg = Path.home() / ".gitconfig"
        original = home_cfg.read_text() if home_cfg.exists() else None
        self.addCleanup(
            lambda: (
                home_cfg.write_text(original)
                if original is not None
                else home_cfg.unlink(missing_ok=True)
            )
        )
        home_cfg.write_text(
            "[user]\n\tname = Test User\n"
            f'[credential "https://github.com"]\n\thelper = {sentinel}\n'
        )
        (base / "system").write_text(f"[credential]\n\thelper = {sentinel}\n")
        worker_cfg = herdr_queue_runner.worker_gh_config_dir().with_name(
            "worker-gitconfig"
        )
        with mock.patch.dict(
            os.environ,
            {
                "XDG_CONFIG_HOME": str(base / "xdg"),
                "GIT_CONFIG_GLOBAL": str(inherited),
            },
        ):
            herdr_queue_runner.reset_worker_gh_config_dir()
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(Path.home()),
            "XDG_CONFIG_HOME": str(base / "xdg"),
            "GIT_CONFIG_GLOBAL": str(worker_cfg),
            "GIT_CONFIG_SYSTEM": str(base / "system"),
            "GIT_ASKPASS": str(base / "askpass.sh"),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_PARAMETERS": "'core.fsmonitor='",
            "GIT_CONFIG_COUNT": "3",
            "GIT_CONFIG_KEY_0": "credential.interactive",
            "GIT_CONFIG_VALUE_0": "never",
            "GIT_CONFIG_KEY_1": "safe.bareRepository",
            "GIT_CONFIG_VALUE_1": "explicit",
            "GIT_CONFIG_KEY_2": "core.fsmonitor",
            "GIT_CONFIG_VALUE_2": "",
        }

        def ask_git(*args: str) -> subprocess.CompletedProcess[bytes]:
            return subprocess.run(
                ["git", *args],
                input=b"protocol=https\nhost=github.com\n\n",
                capture_output=True,
                env=env,
                cwd=str(base),
                check=False,
            )

        result = ask_git("credential", "fill")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertFalse(marks.exists())
        self.assertIn(b"quit", result.stderr)
        helpers = ask_git(
            "config", "--includes", "--global", "--get-all", "credential.helper"
        )
        self.assertEqual(
            [line for line in helpers.stdout.splitlines() if b"echo quit=1" in line],
            [b"!f() { echo quit=1; }; f"],
        )
        for key, value in (
            ("user.name", b"Test User"),  # home include wins over XDG
            ("user.email", b"inherited@invalid"),  # '#' path is intact
            ("core.hookspath", b"/tmp/worker-hooks"),  # XDG include
            ("commit.gpgsign", b"true"),
        ):
            self.assertEqual(
                ask_git("config", "--includes", "--global", "--get", key).stdout.strip(),
                value,
            )
        # Positive control: with the user config directly, askpass must run.
        # Drop the Copilot-style injection too: a git new enough to honour
        # its credential.interactive=never would skip askpass by itself.
        env["GIT_CONFIG_GLOBAL"] = str(home_cfg)
        for key in [k for k in env if k.startswith("GIT_CONFIG_")]:
            if key not in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
                del env[key]
        ask_git("credential", "fill")
        self.assertIn("askpass", marks.read_text())


@pytest.mark.allow_real_subprocess
class FrozenGrantTests(unittest.TestCase):
    """grant's frozen check against real temp git repos; herdr is faked."""

    AGENT, PANE, SLUG = "atk-frozen-worker", "w:p1", "atk-frozen-item"

    def setUp(self) -> None:
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.worktree = Path(self.tmp.name) / "worktree"
        self.worktree.mkdir()
        for args in (("init", "-q", "-b", "main", "."), ("config", "user.email", "t@example.invalid"), ("config", "user.name", "t")):
            self._git(*args)
        (self.worktree / "src.py").write_text("pass\n", encoding="utf-8")
        self._git("add", "src.py")
        self._git("commit", "-q", "-m", "init")
        approvals = agent_toolkit_paths.path_for("question-answers") / "approvals"
        self.addCleanup(lambda: shutil.rmtree(approvals, ignore_errors=True))
        record = {"agent": self.AGENT, "pane": self.PANE, "slug": self.SLUG, "cwd": str(self.worktree)}
        for target, name, value in (
            (herdr_queue_runner, "require_herdr_env", None),
            (herdr_queue_runner, "herdr", {}),
            (herdr_queue_runner, "parse_agent_get", {"status": "working", "pane": self.PANE}),
            (herdr_queue_runner, "resolve_backlog_item", {"id": self.SLUG}),
            (worker_policy, "read_launch_record", record),
        ):
            patcher = mock.patch.object(target, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _git(self, *args: str) -> str:
        result = subprocess.run(["git", *args], cwd=self.worktree, capture_output=True, text=True, check=True)
        return result.stdout.strip()

    def _commit_declaration(self, value: object, extra: dict | None = None) -> None:
        (self.worktree / ".guard-rails.json").write_text(json.dumps({"frozen_files": value, **(extra or {})}), encoding="utf-8")
        self._git("add", ".guard-rails.json")
        self._git("commit", "-q", "-m", "declare frozen")

    def _stage_shell_edit(self, path: str) -> None:
        # No write tool: grant must judge the index, not how the edit happened.
        target = self.worktree / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("changed by shell\n", encoding="utf-8")
        self._git("add", "--", path)

    def _grant(self, reviewed: bool = False, worktree: Path | None = None) -> tuple[int, dict[str, object]]:
        args = mock.Mock(agent=self.AGENT, expect_pane=self.PANE, approval_class="commit", worktree=str(worktree or self.worktree), frozen_reviewed=reviewed)
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out):
            try:
                herdr_queue_runner.cmd_grant(args)
                code = 0
            except herdr_queue_runner.failure_contract.DeclaredResult as exc:
                code = exc.code
        raw = out.getvalue()
        return code, json.loads(raw) if raw.strip().startswith("{") else {}

    def _approval_path(self) -> Path:
        return worker_policy.approvals_dir(self.SLUG) / "commit.json"

    def test_a_staged_frozen_shell_edit_is_refused_and_named(self) -> None:
        self._commit_declaration(["docs/*.md"])
        self._stage_shell_edit("docs/spec.md")
        code, outcome = self._grant()
        self.assertEqual((code, outcome["state"]), (3, "frozen-files"))
        self.assertEqual(outcome["result"], "needs_manual")
        self.assertIn("docs/spec.md", outcome["reason"])
        self.assertFalse(self._approval_path().exists())

    def test_reviewed_and_undeclared_grants_pass(self) -> None:
        self._stage_shell_edit("docs/spec.md")
        code, outcome = self._grant()
        self.assertEqual((code, outcome["state"]), (0, "granted"))
        self._approval_path().unlink()
        self._commit_declaration(["docs/*.md"])
        code, outcome = self._grant(reviewed=True)
        self.assertEqual((code, outcome["state"]), (0, "granted"))
        self.assertTrue(self._approval_path().exists())

    def test_a_worktree_copy_cannot_unfreeze_the_committed_declaration(self) -> None:
        self._commit_declaration(["docs/*.md"])
        self._stage_shell_edit("docs/spec.md")
        (self.worktree / ".guard-rails.json").unlink()
        code, outcome = self._grant()
        self.assertEqual((code, outcome["state"]), (3, "frozen-files"))
        self.assertFalse(self._approval_path().exists())

    def test_a_malformed_committed_declaration_is_refused(self) -> None:
        for value in ("docs/*.md", None):
            with self.subTest(value=value):
                self._commit_declaration(value)
                code, outcome = self._grant(reviewed=True)
                self.assertEqual((code, outcome["state"]), (3, "frozen-files"))
                self.assertIn(".guard-rails.json", outcome["reason"])
                self.assertFalse(self._approval_path().exists())

    def test_an_unknown_key_in_the_committed_declaration_is_refused(self) -> None:
        self._commit_declaration(["docs/*.md"], {"typo": 1})
        self._stage_shell_edit("src/x.py")
        code, outcome = self._grant(reviewed=True)
        self.assertEqual((code, outcome["state"]), (3, "frozen-files"))
        self.assertIn("typo", outcome["reason"])
        self.assertFalse(self._approval_path().exists())

    def test_without_a_declaration_grant_is_unchanged(self) -> None:
        self._stage_shell_edit("docs/spec.md")
        code, outcome = self._grant()
        self.assertEqual((code, outcome["state"]), (0, "granted"))
        self.assertTrue(self._approval_path().exists())

    def test_an_unusable_worktree_is_refused_before_any_grant(self) -> None:
        self._commit_declaration(["docs/*.md"])
        code, _outcome = self._grant(worktree=self.worktree / "missing")
        self.assertEqual(code, 2)
        code, _outcome = self._grant(worktree=self.worktree / "src.py")
        self.assertEqual(code, 2)
        os.environ["GIT_DIR"] = str(self.worktree / ".git")
        self.addCleanup(os.environ.pop, "GIT_DIR", None)
        with mock.patch.object(herdr_queue_runner.cli_common, "run_git", return_value=None):
            code, _outcome = self._grant()
        self.assertEqual(code, 2)
        self.assertFalse(self._approval_path().exists())

    def _approve(
        self, *, pane: str | None = None, answer: object = None, harness: str = "pi"
    ) -> tuple[int, dict[str, object], mock.Mock]:
        args = mock.Mock(
            agent=self.AGENT,
            expect_pane=pane or self.PANE,
            approval_class="commit",
            worktree=str(self.worktree),
            frozen_reviewed=False,
            option="yes",
            index=None,
            other=False,
            text=None,
            settle_s=0.0,
            channel_timeout_s=0.0,
        )
        with (
            mock.patch.object(
                herdr_queue_runner, "_worker_harness", return_value=harness
            ),
            mock.patch.object(
                herdr_queue_runner, "_run_answer", side_effect=answer
            ) as run_answer,
        ):
            out = io.StringIO()
            code = 0
            try:
                with redirect_stdout(out):
                    herdr_queue_runner.cmd_approve(args)
            except herdr_queue_runner.failure_contract.DeclaredResult as exc:
                code = exc.code
        raw = out.getvalue()
        return (
            code,
            json.loads(raw) if raw.strip().startswith("{") else {},
            run_answer,
        )

    def test_approve_a_refused_grant_sends_nothing(self) -> None:
        code, outcome, run_answer = self._approve(pane="w:other")
        self.assertEqual((code, outcome["state"]), (3, "wrong-worker"))
        run_answer.assert_not_called()
        self.assertFalse(self._approval_path().exists())

    def test_approve_revokes_when_the_answer_sent_nothing(self) -> None:
        oc = herdr_queue_runner.AnswerOutcome(
            3,
            herdr_queue_runner.OutcomeState.WORKER_NOT_ASKING,
            "needs_manual",
            "none",
            "not blocked",
        )
        code, outcome, run_answer = self._approve(answer=oc)
        self.assertEqual(code, 3)
        run_answer.assert_called_once()
        self.assertFalse(self._approval_path().exists())
        self.assertEqual(outcome["approval"], "removed")

    def test_approve_revokes_and_lists_options_when_the_answer_is_rejected(self) -> None:
        def rejected(args: object) -> None:
            herdr_queue_runner._pi_decision(
                args,
                [("Commit the staged work?", ["Commit now", "Stop here"])],
            )

        code, outcome, run_answer = self._approve(answer=rejected)
        self.assertEqual(code, 3)
        run_answer.assert_called_once()
        self.assertEqual(outcome["state"], "answer-rejected")
        self.assertEqual(outcome["options"], ["Commit now", "Stop here"])
        self.assertEqual(outcome["approval"], "removed")
        self.assertFalse(self._approval_path().exists())

    def test_approve_keeps_the_approval_after_input_went_out(self) -> None:
        oc = herdr_queue_runner.AnswerOutcome(
            5,
            herdr_queue_runner.OutcomeState.UNCONFIRMED,
            "needs_manual",
            "unconfirmed",
            "not confirmed",
        )
        code, outcome, _ = self._approve(answer=oc)
        self.assertEqual(code, 5)
        self.assertTrue(self._approval_path().exists())
        self.assertEqual(outcome["approval"], "kept")

    def test_approve_revokes_when_the_answer_is_refused(self) -> None:
        code, _, run_answer = self._approve(
            answer=herdr_queue_runner.RefusedError("herdr refused")
        )
        run_answer.assert_called_once()
        self.assertEqual(code, 2)
        self.assertFalse(self._approval_path().exists())


@mock.patch.dict(os.environ, {"HERDR_ENV": "1"})
class LaunchBudgetTests(LaunchTests):
    def setUp(self) -> None:
        super().setUp()
        budgets = agent_toolkit_paths.path_for("question-answers") / "launch-budgets"
        self.addCleanup(lambda: shutil.rmtree(budgets, ignore_errors=True))

    def test_launch_budget_records_the_cap(self) -> None:
        code, out, err = self.run_main(
            ["launch", "--slug", "atk-example", "--cwd", "/tmp", "--launch-budget", "3"]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["agent"])
        record = json.loads(
            (agent_toolkit_paths.path_for("question-answers")
             / "launch-budgets" / "atk-example" / "budget.json").read_text()
        )
        self.assertEqual(record, {"limit": 3})

    def test_launch_rejects_a_negative_budget(self) -> None:
        code, _out, err = self.run_main(
            ["launch", "--slug", "atk-example", "--cwd", "/tmp", "--launch-budget", "-1"]
        )
        self.assertNotEqual(code, 0)
        self.assertIn("non-negative", err)

    def test_grant_help_names_the_launch_class(self) -> None:
        code, out, err = self.run_main(["grant", "--help"])
        self.assertEqual(code, 0, err)
        self.assertIn("frozen-edit,launch}", out)

class CoordinatorRecordingTests(unittest.TestCase):
    """The launcher identity and the two `--run` coordinator-write seams."""

    def setUp(self) -> None:
        start_launch_gate_stubs(self)
        for module, name, value in (
            (herdr_queue_runner, "herdr", FakeHerdr()),
            (herdr_queue_runner.time, "sleep", lambda _s: None),
        ):
            patcher = mock.patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_launch_identity_precedence(self) -> None:
        c, d, p = "COPILOT_AGENT_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "PI_SESSION_ID"
        for env, expected in (
            ({c: "c", d: "d", p: "p"}, ("copilot", "c")),
            ({d: "d", p: "p"}, ("claude", "d")),
            ({p: "p"}, ("pi", "p")),
            ({c: "", d: "d"}, (None, None)),
            ({}, (None, None)),
        ):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                for key in (c, d, p):
                    if key not in env:
                        os.environ.pop(key, None)
                self.assertEqual(herdr_queue_runner._launch_identity(), expected)

    def test_launch_run_records_only_hook_harnesses(self) -> None:
        argv = ["herdr_queue_runner.py", "launch", "--slug", "atk-example", "--cwd", "/tmp", "--run", "run-a"]
        with mock.patch.object(
            herdr_queue_runner.foreman_queue, "record_coordinator"
        ) as record:
            with (
                mock.patch.dict(os.environ, {"HERDR_ENV": "1", "COPILOT_AGENT_SESSION_ID": "c-42"}),
                mock.patch.object(sys, "argv", argv),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                herdr_queue_runner.main()
            record.assert_called_once_with("run-a", "c-42")
            record.reset_mock()
            with (
                mock.patch.dict(os.environ, {"HERDR_ENV": "1", "PI_SESSION_ID": "launcher-42"}),
                mock.patch.object(sys, "argv", argv),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                clear_launcher_identity()
                herdr_queue_runner.main()
            record.assert_not_called()

    def test_watch_run_records_only_once_it_holds_the_lock(self) -> None:
        env = {"HERDR_ENV": "1", "COPILOT_AGENT_SESSION_ID": "c-42"}
        args = herdr_queue_runner.build_parser().parse_args(
            ["watch", "--run", "run-a", "--timeout-s", "1", "w"]
        )
        locked = herdr_queue_runner.RefusedError("locked")
        for lock, stop, recorded in (
            (mock.Mock(side_effect=locked), herdr_queue_runner.RefusedError, []),
            (contextlib.nullcontext, RuntimeError, [mock.call("run-a", "c-42")]),
        ):
            with (
                self.subTest(recorded=recorded),
                mock.patch.dict(os.environ, env),
                mock.patch.object(herdr_queue_runner, "_watch_lock", lock),
                mock.patch.object(
                    herdr_queue_runner.foreman_queue, "record_coordinator"
                ) as record,
                mock.patch.object(
                    herdr_queue_runner, "herdr", side_effect=RuntimeError("stop")
                ),
            ):
                with self.assertRaises(stop):
                    herdr_queue_runner._cmd_watch(args)
                self.assertEqual(record.mock_calls, recorded)


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
