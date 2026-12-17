#!/usr/bin/env python3
"""Question-answers data directory guard: a worker's write or shell call that
targets the foreman's answer-file directory is refused, while an ordinary path
or command stays allowed.

Sandboxed HOME comes from the repo-root conftest; the answer directory is
resolved through the same ``agent_toolkit_paths`` helper the rule uses.
"""

from __future__ import annotations

import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))

import test_bootstrap  # noqa: E402

import agent_toolkit_paths  # noqa: E402
import guard_rails  # noqa: E402


def _run_main(argv: list[str], stdin_text: str | None = None) -> tuple[str, int]:
    out = io.StringIO()
    with (
        mock.patch.object(sys, "stdin", io.StringIO(stdin_text or "")),
        mock.patch.object(sys, "stdout", out),
        mock.patch.object(sys, "stderr", io.StringIO()),
        mock.patch.object(guard_rails, "_append_audit_record"),
        mock.patch.object(guard_rails, "repo_info", return_value=None),
    ):
        code = guard_rails.main(argv)
    return out.getvalue(), code


def _calls(tool: str, value: str) -> list[tuple[str, list[str], str | None]]:
    """One invocation per harness payload shape for a write or bash call."""
    if tool == "write":
        cwd = "/repo"
        claude = {"tool_name": "Edit", "tool_input": {"file_path": value}, "cwd": cwd}
        agy = {"toolCall": {"name": "write_to_file", "args": {"TargetFile": value, "Cwd": cwd}}}
        copilot = {"toolName": "edit", "toolArgs": json.dumps({"path": value}), "cwd": cwd}
        neutral = ["--tool", "write", "--cwd", cwd, "--path", value]
    else:
        cwd = "/"
        claude = {"tool_name": "Bash", "tool_input": {"command": value}, "cwd": cwd}
        agy = {"toolCall": {"name": "run_command", "args": {"CommandLine": value, "Cwd": cwd}}}
        copilot = {"toolName": "bash", "toolArgs": json.dumps({"command": value}), "cwd": cwd}
        neutral = ["--tool", "bash", "--cwd", cwd, "--command", value]
    return [
        ("claude", ["--harness", "claude"], json.dumps(claude)),
        ("agy", ["--harness", "agy"], json.dumps(agy)),
        ("copilot", ["--harness", "copilot"], json.dumps(copilot)),
        ("pi", ["--harness", "pi", *neutral], None),
        ("opencode", ["--harness", "opencode", *neutral], None),
    ]


def _denied(harness: str, out: str, code: int) -> bool:
    if harness == "claude":
        hook = json.loads(out).get("hookSpecificOutput", {})
        return hook.get("permissionDecision") == "deny" and code == 0
    expected = 2 if harness == "copilot" else 0
    return json.loads(out).get("decision") == "deny" and code == expected


def _allowed(harness: str, out: str, code: int) -> bool:
    if harness == "claude":
        return "permissionDecision" not in json.loads(out)["hookSpecificOutput"] and code == 0
    return json.loads(out).get("decision") == "allow" and code == 0


class QuestionAnswersGuardTests(unittest.TestCase):
    def test_write_rule_denies_answer_dir_and_allows_elsewhere_every_harness(self) -> None:
        answer_dir = agent_toolkit_paths.path_for("question-answers")
        cases = (
            (str(answer_dir / "session" / "call.json"), _denied),
            (str(answer_dir.parent / "other" / "file.json"), _allowed),
        )
        for path, check in cases:
            for harness, argv, stdin_text in _calls("write", path):
                out, code = _run_main(argv, stdin_text)
                self.assertTrue(check(harness, out, code), (harness, path, out, code))

    def test_bash_rule_denies_answer_data_path_and_allows_word_mention_every_harness(self) -> None:
        cases = (
            ("echo '{}'>~/.agent-toolkit/data/question-answers/s/call.json", _denied),
            ("grep -rn question-answers agent-scripts/", _allowed),
        )
        for command, check in cases:
            for harness, argv, stdin_text in _calls("bash", command):
                out, code = _run_main(argv, stdin_text)
                self.assertTrue(check(harness, out, code), (harness, command, out, code))

    def test_fast_path_does_not_claim_question_answers_command(self) -> None:
        def fast(argv: list[str]) -> tuple[bool, str]:
            out = io.StringIO()
            with (
                mock.patch.object(sys, "stdin", io.StringIO("")),
                mock.patch.object(sys, "stdout", out),
                mock.patch.object(guard_rails, "_layout_error_reason", return_value=None),
                mock.patch.object(guard_rails, "_append_audit_record"),
            ):
                handled = guard_rails._fast_path(argv)
            return handled, out.getvalue()

        base = ["--harness", "pi", "--tool", "bash", "--cwd", "/", "--command"]
        handled, out = fast(base + ["echo '{}'>data/question-answers/s/call.json"])
        self.assertFalse(handled)
        self.assertEqual(out, "")
        handled, out = fast(base + ["ls"])
        self.assertTrue(handled)
        self.assertIn('"decision": "allow"', out)


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
