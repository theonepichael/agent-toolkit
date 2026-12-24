#!/usr/bin/env python3
"""Tests for setup_check.py: a fixture checkout and home, with commands faked.

Every test goes through ``main()`` and reads the exit code and printed marks.
``RealGuardTests`` runs the real guard and git, in temporary directories.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402, F401
import cli_common  # noqa: E402
import harness_spec  # noqa: E402
import llm_backends  # noqa: E402
import setup_check  # noqa: E402
from pytest_shim import pytest  # noqa: E402

SCRIPTS = Path(setup_check.__file__).resolve().parent
LINKS = {
    "claude": ("claude/a.md", ".claude/a.md"),
    "copilot": ("copilot/pre.json", ".copilot/hooks/pre-tool-use.json"),
    "agy": ("agy/a.md", ".gemini/a.md"),
    "pi": ("pi/guard.ts", ".pi/agent/extensions/guard-rails.ts"),
    "opencode": ("opencode/guard.ts", ".config/opencode/plugin/guard-rails.ts"),
    "codex": ("codex/a.md", ".codex/a.md"),
}
GUARD = harness_spec.LIFECYCLE_HOOKS["PreToolUse"]


def hook_file(harness: str) -> dict[str, object]:
    """A minimal hook file holding the guard entry, in the agent's own layout."""
    hook = copy.deepcopy(GUARD[harness])
    if harness == "copilot":
        return {"version": 1, "hooks": {"preToolUse": [hook]}}
    entry = {"type": "command", "command": hook["command"]}
    group = {"matcher": hook["matcher"], "hooks": [entry]}
    if harness == "agy":
        return {hook["block"]: {"PreToolUse": [group]}}
    return {"hooks": {"PreToolUse": [group]}}


class Fixture(unittest.TestCase):
    """A small checkout and a home with ``self.install(...)``ed agents."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve() / "checkout"
        self.home = Path(tmp.name).resolve() / "home"
        self.home.mkdir()
        rows = []
        for harness, (src, dest) in LINKS.items():
            source = self.repo / src
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(
                json.dumps(hook_file("copilot")) if harness == "copilot" else "x"
            )
            rows.append(
                f'[[link]]\nsrc = "{src}"\ndest = "~/{dest}"\nharness = "{harness}"\n'
            )
        (self.repo / "links.toml").write_text("\n".join(rows))
        self._p("setup_check.REPO", self.repo)
        self._p("setup_check.shutil.which", lambda cli: self.which(cli))
        self._p("setup_check.cli_common.binary_version", lambda _cli: self.version)
        # setup_check probes namespace creation through llm_backends; stub it
        # so no test triggers a real unshare subprocess under the sandbox.
        self._p("llm_backends.containment_available", lambda: True)
        env = {"HOME": str(self.home), "SHELL": "/bin/zsh"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("GUARD_RAILS_OFF", None)
        self.missing: set[str] = set()
        self.version = "1.0.128"

    def _p(self, target: str, value: object) -> None:
        patcher = mock.patch(target, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def which(self, cli: str) -> str | None:
        return None if cli in self.missing else f"/bin/{cli}"

    def install(self, *harnesses: str) -> None:
        for harness in harnesses:
            src, dest = LINKS[harness]
            link = self.home / dest
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(self.repo / src)
            if harness in ("claude", "agy"):
                self.hooks(harness).parent.mkdir(parents=True, exist_ok=True)
                self.hooks(harness).write_text(json.dumps(hook_file(harness)))

    def hooks(self, harness: str) -> Path:
        return self.home / setup_check._HOOK_FILES[harness]

    def check(self, *argv: str) -> tuple[int, str]:
        out, code = io.StringIO(), 0
        with contextlib.redirect_stdout(out):
            try:
                setup_check.main(list(argv))
            except SystemExit as exc:
                code = int(exc.code or 0)
        return code, out.getvalue()

    def assert_fixed(self, out: str, mark: str, name: str) -> None:
        """``name`` is reported with ``mark``, and the next line is its fix."""
        lines = out.splitlines()
        hits = [i for i, line in enumerate(lines) if line.startswith(f"{mark} {name}")]
        self.assertTrue(hits, out)
        self.assertTrue(lines[hits[0] + 1].startswith("    fix: "), out)


class SetupCheckTests(Fixture):
    def setUp(self) -> None:
        super().setUp()
        self.calls: list[list[str]] = []
        self.python_code = self.alias_code = 0
        self.guard_denies = lambda command: "--no-verify" in command
        self.guard_reply: str | None = None
        self.copilot_deny_code = 2
        self.probe = '{"probes": []}'
        self._p("setup_check._run", self.fake_run)

    def fake_run(
        self, argv: list[str], *, stdin: str = "", **_kw: object
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        code, out = 0, ""
        if argv[1] == "-c":
            code = self.python_code
        elif argv[1] == "-ic":
            code = self.alias_code
            if code == 124:
                raise subprocess.TimeoutExpired(argv, 10)
        elif "probe" in argv:
            out = self.probe
        else:
            denied = self.guard_denies(stdin + " ".join(argv))
            if "claude" in argv:
                section = {"hookEventName": "PreToolUse"}
                if denied:
                    section["permissionDecision"] = "deny"
                out = json.dumps({"hookSpecificOutput": section})
            else:
                out = json.dumps({"decision": "deny" if denied else "allow"})
            if not denied and self.guard_reply is not None:
                out = self.guard_reply
            code = self.copilot_deny_code if denied and "copilot" in argv else 0
        return subprocess.CompletedProcess(argv, code, out, "")

    def test_healthy_install_ends_with_what_to_type(self) -> None:
        self.install("claude", "copilot", "agy", "pi", "codex")
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertNotRegex(out, "[✗⚠]")
        self.assertRegex(out, r"`copilot-work`.*: /dashboard")
        self.assertRegex(out, r"`codex`.*: \$dashboard")
        guide = re.search(r"\S+copilot-getting-started\.md", out)
        assert guide is not None, out
        page = Path(guide.group()).relative_to(self.repo)
        self.assertTrue((Path(__file__).parents[1] / page).is_file(), page)

    def test_the_copilot_guide_is_offered_only_with_copilot(self) -> None:
        self.install("claude")
        out = self.check()[1]
        self.assertIn("/dashboard", out)
        self.assertNotIn("copilot-getting-started", out)

    def test_nothing_installed_fails(self) -> None:
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assert_fixed(out, "✗", "Agents")
        self.assertNotIn("/dashboard", out)

    def test_old_python_on_path_fails(self) -> None:
        self.install("pi")
        self.python_code = 1
        code, out = self.check("--models")
        self.assertEqual(code, 1)
        self.assert_fixed(out, "✗", "Python")
        # Everything else runs python3 too, so only that one command was started.
        self.assertEqual(len(self.calls), 1, self.calls)

    def test_missing_command_warns_until_no_agent_can_start(self) -> None:
        self.install("claude", "pi")
        self.missing = {"pi"}
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assert_fixed(out, "⚠", "Pi")
        self.assertNotIn("`pi`, then", out)
        self.missing = {"pi", "claude"}
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assert_fixed(out, "✗", "Pi")

    def test_broken_link_and_unreadable_table_fail(self) -> None:
        self.install("claude", "pi")
        (self.repo / LINKS["claude"][0]).unlink()
        (self.home / ".claude/b.md").symlink_to(self.repo / LINKS["pi"][0])
        with (self.repo / "links.toml").open("a") as table:
            table.write(
                '\n[[link]]\nsrc = "claude/b.md"\ndest = "~/.claude/b.md"\n'
                'harness = "claude"\n'
            )
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assert_fixed(out, "✗", "Links")
        for bad in ('\n[[managed_dir]]\nignore = "not a list"\n', "\n[[link]]\n"):
            with (self.repo / "links.toml").open("a") as table:
                table.write(bad)
            code, out = self.check()
            self.assertEqual(code, 1)
            self.assert_fixed(out, "✗", "Links")

    def test_settings_the_user_already_had_fail_the_guard(self) -> None:
        self.install("claude")
        guard = hook_file("claude")
        narrowed = copy.deepcopy(guard)
        narrowed["hooks"]["PreToolUse"][0]["matcher"] = "Write"  # type: ignore[index]
        hook = GUARD["claude"]
        flat = {"matcher": hook["matcher"], "command": hook["command"]}  # no "hooks" list
        prompt = copy.deepcopy(guard)
        prompt["hooks"]["PreToolUse"][0]["hooks"][0]["type"] = "prompt"  # type: ignore[index]
        for live in (
            {"theme": "dark"},
            {"hooks": {"PreToolUse": []}},
            {"hooks": {"PreToolUse": [flat]}},
            [],
            narrowed,
            prompt,
        ):
            with self.subTest(live=live):
                self.hooks("claude").write_text(json.dumps(live))
                code, out = self.check()
                self.assertEqual(code, 1)
                self.assert_fixed(out, "✗", "Guard for Claude")
        self.hooks("claude").write_text("{not json")
        self.assertEqual(self.check()[0], 1)

    def test_guard_fix_text_matches_installer_hook_merge_behavior(self) -> None:
        for harness, live in (("claude", {"theme": "dark"}), ("agy", {})):
            path = self.hooks(harness)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(live))
            fix = setup_check.check_guard(harness, self.home).fix
            self.assertTrue("adds" in fix and "when your file has none" in fix)
            self.assertNotIn("keeps a file you already had", fix)
        copilot = self.hooks("copilot")
        copilot.parent.mkdir(parents=True, exist_ok=True)
        copilot.write_text(json.dumps({"version": 1, "hooks": {"preToolUse": []}}))
        fix = setup_check.check_guard("copilot", self.home).fix
        self.assertNotIn("adds the toolkit's hooks", fix)
        self.assertTrue("copy the missing hooks" in fix and "--reseed" in fix)

    def test_a_wider_matcher_still_counts(self) -> None:
        self.install("claude")
        wider = hook_file("claude")
        wider["hooks"]["PreToolUse"][0]["matcher"] += "|Read"  # type: ignore[index]
        self.hooks("claude").write_text(json.dumps(wider))
        self.assertEqual(self.check()[0], 0)

    def test_the_users_own_hooks_do_not_hide_the_guard(self) -> None:
        self.install("claude")
        live = hook_file("claude")
        own: list[object] = [{"matcher": None, "hooks": []}, {"matcher": "Bash"}]
        own.append({"hooks": [{"command": "no type"}]})
        live["hooks"]["PreToolUse"][:0] = own  # type: ignore[index]
        self.hooks("claude").write_text(json.dumps(live))
        code, out = self.check()
        self.assertEqual(code, 0, out)

    def test_missing_guard_extension_fails(self) -> None:
        self.install("pi", "claude")
        (self.home / LINKS["pi"][1]).unlink()
        other = self.home / ".pi/other.ts"
        other.symlink_to(self.repo / "pi/guard.ts")
        with (self.repo / "links.toml").open("a") as table:
            table.write(
                '\n[[link]]\nsrc = "pi/guard.ts"\ndest = "~/.pi/other.ts"\n'
                'harness = "pi"\n'
            )
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assert_fixed(out, "✗", "Guard for Pi")

    def test_guard_must_refuse_the_bad_and_allow_the_harmless(self) -> None:
        self.install("claude", "copilot", "agy", "pi")
        for answer in (False, True):
            with self.subTest(denies_everything=answer):
                self.guard_denies = lambda _command, answer=answer: answer
                code, out = self.check()
                self.assertEqual(code, 1)
                self.assertEqual(out.count("✗ Guard for"), 4, out)

    def test_guard_reply_without_a_decision_fails(self) -> None:
        self.install("claude", "pi")
        for reply in ("{}", "[]", "", '{"decision": "maybe"}'):
            with self.subTest(reply=reply):
                self.guard_reply = reply
                code, out = self.check()
                self.assertEqual(code, 1)
                self.assertEqual(out.count("✗ Guard for"), 2, out)

    def test_copilot_deny_that_exits_zero_fails(self) -> None:
        self.install("copilot")
        self.copilot_deny_code = 0
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assert_fixed(out, "✗", "Guard for GitHub Copilot")

    def test_guard_switched_off_is_named(self) -> None:
        self.install("claude")
        with mock.patch.dict(os.environ, {"GUARD_RAILS_OFF": "1"}):
            code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("GUARD_RAILS_OFF", out)

    def test_copilot_problems_are_warnings(self) -> None:
        self.install("copilot")
        for version in ("1.0.127", "0.9.999", "nightly"):
            with self.subTest(version=version):
                self.version = version
                code, out = self.check()
                self.assertEqual(code, 0, out)
                self.assert_fixed(out, "⚠", "Copilot version")
        self.version = "1.1.0"
        self.assertNotIn("⚠", self.check()[1])
        for alias_code in (1, 124):
            with self.subTest(alias_code=alias_code):
                self.alias_code = alias_code
                code, out = self.check()
                self.assertEqual(code, 0, out)
                self.assert_fixed(out, "⚠", "copilot-work")
                self.assertRegex(out, "`copilot`, then")

    def test_unknown_shell_is_not_started(self) -> None:
        self.install("copilot")
        with mock.patch.dict(os.environ, {"SHELL": "/usr/bin/fish"}):
            code, out = self.check()
        self.assertEqual(code, 0)
        self.assert_fixed(out, "⚠", "copilot-work")
        self.assertFalse([c for c in self.calls if "-ic" in c])

    def test_models_are_called_only_when_asked(self) -> None:
        self.install("claude")
        self.check()
        self.assertFalse([c for c in self.calls if "probe" in c])
        row = {"backend": "pi", "model": "m-1", "pool_var": "POOL", "detail": "gone"}
        rows = [row | {"status": "ok"}, row | {"model": "m-2", "status": "unavailable"}]
        self.probe = json.dumps({"probes": rows})
        code, out = self.check("--models")
        self.assertEqual(code, 0, out)
        self.assertTrue([c for c in self.calls if "probe" in c])
        self.assertRegex(out, "✓ Review model: pi m-1")
        self.assert_fixed(out, "⚠", "Review model: pi m-2")

    def test_model_report_that_is_empty_or_unreadable(self) -> None:
        self.install("claude")
        self.probe = '{"probes": [{"backend": "pi", "status": "not_installed"}]}'
        code, out = self.check("--models")
        self.assertEqual(code, 0)
        self.assert_fixed(out, "⚠", "Review models")
        odd = json.dumps({"probes": [{"backend": "pi", "model": "m", "status": "?"}]})
        nameless = '{"probes": [{"status": "not_installed"}]}'
        for report in ("", "[]", '{"probes": {}}', '{"probes": [{}]}', nameless, odd):
            with self.subTest(report=report):
                self.probe = report
                code, out = self.check("--models")
                self.assertEqual(code, 1)
                self.assert_fixed(out, "✗", "Review models")

    def test_fix_commands_carry_the_work_profile(self) -> None:
        self.assertNotIn("--profile=work", self.check()[1])
        marker = self.home / "profile"
        marker.write_text("work\n")
        self._p("settings_seed_drift_check.PROFILE_MARKER", marker)
        self.assertIn("--profile=work", self.check()[1])

    def test_verbose_lists_link_problems(self) -> None:
        self.install("claude")
        (self.repo / LINKS["claude"][0]).unlink()
        self.install("pi")
        self.assertNotIn(".claude/a.md", self.check()[1])
        self.assertIn(".claude/a.md", self.check("--verbose")[1])

    def test_review_sandbox_note_is_reported_only_when_missing(self) -> None:
        self.install("claude")
        healthy_code, healthy_out = self.check()
        self.assertEqual(healthy_code, 0, healthy_out)
        self.assertNotIn("Reviews:", healthy_out)
        self._p("llm_backends.containment_available", lambda: False)
        code, out = self.check()
        self.assertEqual(code, 0, out)
        # The note is the instruction the user reads: name the fallback and
        # the plan-critique retry option, and stay a note (hidden by --quiet).
        self.assertRegex(out, r"(?m)^· Reviews: .*same-model")
        self.assertRegex(out, r"(?m)^· Reviews: .*--text-only")
        quiet_code, quiet_out = self.check("--quiet")
        self.assertEqual(quiet_code, 0, quiet_out)
        self.assertNotIn("Reviews:", quiet_out)

    def test_quiet_keeps_problems_and_the_result(self) -> None:
        self.install("claude", "pi")
        self.missing = {"pi"}
        _code, out = self.check("--quiet")
        self.assertNotRegex(out, "[✓·]")
        self.assert_fixed(out, "⚠", "Pi")
        self.assertIn("/dashboard", out)


@pytest.mark.allow_real_subprocess  # git and guard_rails.py, in temporary dirs
class RealGuardTests(Fixture):
    def test_real_guard_passes_and_leaves_no_trace(self) -> None:
        self.install("claude", "copilot", "agy", "pi", "opencode")
        toolkit = self.home / ".agent-toolkit"
        toolkit.mkdir()
        (toolkit / "scripts").symlink_to(SCRIPTS)
        # A repository named by the caller's environment must not be used.
        elsewhere = {"GIT_DIR": str(self.home / "nowhere"), "SHELL": "none"}
        with mock.patch.dict(os.environ, elsewhere):
            code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("✓ Guard for"), 5, out)
        self.assertEqual([p.name for p in toolkit.iterdir()], ["scripts"])
        self.assertFalse((self.home / ".local").exists())
        self.assertFalse((self.home / "nowhere").exists())

    def test_old_python_gets_a_message_before_any_import(self) -> None:
        code = (
            "import runpy, sys; sys.version_info = (3, 9, 0); "
            "sys.modules['argparse'] = None; "  # any later import would raise
            f"runpy.run_path({str(SCRIPTS / 'setup_check.py')!r})"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=False
        )
        self.assertEqual(result.returncode, 1)
        self.assertTrue(result.stderr.startswith("✗ Python: "), result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_missing_guard_script_fails(self) -> None:
        self.install("claude")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assert_fixed(out, "✗", "Guard for Claude")


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
