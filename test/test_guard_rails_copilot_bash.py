#!/usr/bin/env python3
"""Copilot's ``bash`` tool is bash-family in guard_rails.py: the same
no-commit-on-main hook-defeat checks Claude Code's Bash tool gets, plus the
``sudo`` and recursive-force-delete deny agy already had.

Fixtures are shaped like a real Copilot ``preToolUse`` payload: ``toolName``
plus ``toolArgs`` as the JSON *string* Copilot sends (probed live 2026-08-13,
copilot/CLAUDE_CODE_PARITY.md), whose decoded contents are the ``arguments``
object a real ``events.jsonl`` ``tool.execution_start`` records for the same
call (``{"command": …, "description": …}``).
"""

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))

import test_bootstrap  # noqa: E402
import test_layouts  # noqa: E402

import agent_toolkit_paths  # noqa: E402
import guard_rails  # noqa: E402
from pytest_shim import pytest  # noqa: E402


_MAIN_INFO = guard_rails.RepoInfo(
    toplevel="/repo",
    common_dir="/repo/.git",
    is_worktree=False,
    is_bare=False,
    branch="main",
)

# The command strings the deny rules are exercised with, named once so the
# several tests that use them cannot drift apart.
_SUDO = "sudo apt update"
_RECURSIVE_FORCE = "rm " + "-rf /tmp/scratch"


def _payload(command: str, cwd: object = "/repo") -> str:
    payload: dict[str, object] = {
        "toolName": "bash",
        "toolArgs": json.dumps(
            {"command": command, "description": "Run a command"}
        ),
        "cwd": cwd,
    }
    return json.dumps(payload)


class CopilotBashParsingTests(unittest.TestCase):
    @pytest.mark.regression(
        "copilot-bash-family-wiring",
        "AssertionError: None != Request(tool='bash', cwd='/repo', path='', "
        "command='ls -la')",
    )
    def test_bash_parses_to_bash_family_with_its_command(self) -> None:
        req = guard_rails.parse_payload(
            "copilot", json.loads(_payload("ls -la"))
        )
        self.assertEqual(
            req, guard_rails.Request("bash", "/repo", "", "ls -la", name="bash")
        )

    def test_a_working_directory_key_stands_in_for_a_missing_cwd(self) -> None:
        """GitHub's hooks reference names the session directory
        ``workingDirectory``; every hook-defeat check resolves the repo from
        it, so a missing `cwd` must not silently disable them."""
        req = guard_rails.parse_payload(
            "copilot",
            {
                "toolName": "bash",
                "toolArgs": json.dumps({"command": "git status"}),
                "workingDirectory": "/repo",
            },
        )
        assert req is not None
        self.assertEqual(req.cwd, "/repo")

    def test_a_malformed_toolargs_still_yields_no_request(self) -> None:
        """Passes pre-change too (today's fail-open is preserved), so it
        carries a positive control in the same body."""
        self.assertIsNone(
            guard_rails.parse_payload(
                "copilot", {"toolName": "bash", "toolArgs": "{not json"}
            )
        )
        self.assertIsNone(
            guard_rails.parse_payload(
                "copilot",
                {"toolName": "bash", "toolArgs": json.dumps({"command": 5})},
            )
        )
        # Positive control: a well-formed payload does parse to bash family.
        req = guard_rails.parse_payload(
            "copilot",
            {"toolName": "bash", "toolArgs": json.dumps({"command": "ls"})},
        )
        assert req is not None
        self.assertEqual(req.tool, "bash")


class CopilotBashVerdictTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        test_layouts.activate_sandbox_home(Path(tmp.name), self.addCleanup)
        self.log_path = agent_toolkit_paths.path_for("guard-rail-log")

    def _run(
        self, command: str, cwd: object = "/repo", info: object = None
    ) -> tuple[str, str, int]:
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(guard_rails, "repo_info", return_value=info):
            with mock.patch.object(sys, "stdin", io.StringIO(_payload(command, cwd))):
                with mock.patch.object(sys, "stdout", out):
                    with mock.patch.object(sys, "stderr", err):
                        code = guard_rails.main(["--harness", "copilot"])
        return out.getvalue(), err.getvalue(), code

    def _records(self) -> list[dict]:
        return [json.loads(line) for line in self.log_path.read_text().splitlines()]

    @pytest.mark.regression(
        "copilot-bash-destructive-deny",
        "AssertionError: 0 != 2",
    )
    def test_a_destructive_command_exits_two(self) -> None:
        for command in (_SUDO, _RECURSIVE_FORCE):
            with self.subTest(command=command):
                out, err, code = self._run(command)
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(out)["decision"], "deny")
                self.assertTrue(err)

    def test_the_operator_only_authority_grant_is_denied(self) -> None:
        """grant/revoke are denied; check, show and the rest of the runner are
        not (positive control: the same runner path with ``check`` passes)."""
        runner = "python3 ~/.agent-toolkit/scripts/herdr_queue_runner.py"
        for verb in (
            "grant --run r --repo . --actions merge --expires x",
            "revoke --run r",
        ):
            with self.subTest(verb=verb):
                out, _err, code = self._run(f"{runner} authority {verb}")
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(out)["decision"], "deny")
        for allowed in (
            "authority check --run r --slug s --action merge",
            "next --run r --repo .",
        ):
            with self.subTest(allowed=allowed):
                out, _err, code = self._run(f"{runner} {allowed}")
                self.assertEqual(code, 0)
        rules = [record["rule"] for record in self._records()]
        self.assertEqual(rules[:2], ["foreman-authority-grant"] * 2)

    @pytest.mark.regression(
        "copilot-bash-hook-defeat-deny",
        "AssertionError: 0 != 2",
    )
    def test_a_hook_defeating_command_on_a_protected_branch_exits_two(
        self,
    ) -> None:
        out, err, code = self._run(
            "git commit --no-verify -m x", info=_MAIN_INFO
        )
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["decision"], "deny")
        self.assertIn("no-verify", err)

    def test_an_ordinary_command_is_allowed_and_audited_as_bash(self) -> None:
        """Positive control: pre-change code records ``tool=""`` and
        ``rule="default-allow"`` for this same call, so an exit-0-only
        assertion would pass on the old code too."""
        out, err, code = self._run("ls -la")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["decision"], "allow")
        self.assertEqual(err, "")
        (record,) = self._records()
        self.assertEqual(record["tool"], "bash")
        self.assertEqual(record["target"], "ls -la")

    def test_guard_rails_off_bypasses_the_destructive_deny(self) -> None:
        # Positive control first: without the escape hatch the same call is
        # denied, which the pre-change tree never does.
        _, _, code = self._run(_SUDO)
        self.assertEqual(code, 2)
        with mock.patch.dict("os.environ", {"GUARD_RAILS_OFF": "1"}):
            for command in (_SUDO, _RECURSIVE_FORCE):
                out, _, code = self._run(command)
                self.assertEqual(code, 0, command)
                self.assertEqual(json.loads(out)["decision"], "allow")


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
