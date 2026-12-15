#!/usr/bin/env python3
"""Tests for notify.py. Run with: python3 test_notify.py"""

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402
import notify


class NotifyTestCase(unittest.TestCase):
    def test_build_parser_defaults(self) -> None:
        parser = notify.build_parser()
        args = parser.parse_args([])
        self.assertEqual(args.title, "Agent Notification")
        self.assertIsNone(args.message)
        self.assertIsNone(args.positional_message)
        self.assertIsNone(args.harness)
        self.assertEqual(args.urgency, "normal")
        self.assertEqual(args.type, "completed")

    def test_build_parser_custom_args(self) -> None:
        parser = notify.build_parser()
        args = parser.parse_args([
            "Positional message",
            "--title", "Custom Title",
            "--harness", "Claude",
            "--icon", "/tmp/custom.png",
            "--urgency", "critical",
            "--type", "error",
            "-q",
        ])
        self.assertEqual(args.title, "Custom Title")
        self.assertEqual(args.positional_message, "Positional message")
        self.assertEqual(args.harness, "Claude")
        self.assertEqual(args.icon, "/tmp/custom.png")
        self.assertEqual(args.urgency, "critical")
        self.assertEqual(args.type, "error")
        self.assertTrue(args.quiet)

    def test_escape_powershell_string(self) -> None:
        raw = "Claude's Task: don't fail"
        escaped = notify._escape_powershell_string(raw)
        self.assertEqual(escaped, "Claude''s Task: don''t fail")

    @patch("shutil.which", return_value="/usr/bin/powershell.exe")
    @patch("subprocess.run")
    def test_toast_text_cannot_end_the_powershell_string(
        self, mock_run: MagicMock, mock_which: MagicMock
    ) -> None:
        # PowerShell ends a single-quoted string at any of these four too, so
        # each must reach it doubled, in the title as well as the message.
        mock_run.return_value = MagicMock(returncode=0)
        for quote in "\u2018\u2019\u201a\u201b":
            with self.subTest(quote=hex(ord(quote))):
                notify.send_wsl_toast(f"t{quote}t", f"m{quote}m")
                script = mock_run.call_args.args[0][6]
                self.assertIn(f"t{quote}{quote}t", script)
                self.assertIn(f"m{quote}{quote}m", script)

    def test_escape_xml(self) -> None:
        # Deliberate wording test: the exact escaped output (each XML entity)
        # is the behavior under test, not an incidental message.
        raw = 'Fish & Chips <"tasty">'
        escaped = notify._escape_xml(raw)
        self.assertEqual(escaped, "Fish &amp; Chips &lt;&quot;tasty&quot;&gt;")

    def test_get_harness_icon(self) -> None:
        claude_icon = notify.get_harness_icon("Claude")
        self.assertIsNotNone(claude_icon)
        self.assertTrue(claude_icon.name.endswith("claude.png"))

        agy_icon = notify.get_harness_icon("AGY")
        self.assertIsNotNone(agy_icon)

        pi_icon = notify.get_harness_icon("Pi")
        self.assertIsNotNone(pi_icon)

        copilot_icon = notify.get_harness_icon("Copilot")
        self.assertIsNotNone(copilot_icon)

        opencode_icon = notify.get_harness_icon("OpenCode")
        self.assertIsNotNone(opencode_icon)

    def _icon_dirs(self) -> tuple[Path, Path, Path]:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        repo_icons, toolkit, home = root / "repo-icons", root / "tk", root / "home"
        repo_icons.mkdir()
        (toolkit / "icons").mkdir(parents=True)
        (home / ".claude" / "icons").mkdir(parents=True)
        return repo_icons, toolkit, home

    def test_icon_fallback_is_the_toolkit_home_not_claude(self) -> None:
        repo_icons, toolkit, home = self._icon_dirs()
        name = notify.APP_REGISTRATIONS["claude"]["icon"]
        (home / ".claude" / "icons" / name).write_bytes(b"legacy")
        with (
            patch.object(notify, "ICONS_DIR", repo_icons),
            patch.object(Path, "home", return_value=home),
            patch.dict(os.environ, {"AGENT_TOOLKIT_HOME": str(toolkit)}),
        ):
            self.assertIsNone(notify.get_harness_icon("Claude"))
            (toolkit / "icons" / name).write_bytes(b"png")
            self.assertEqual(
                notify.get_harness_icon("Claude"), toolkit / "icons" / name
            )

    def test_icon_fallback_skips_an_invalid_override(self) -> None:
        repo_icons, _toolkit, home = self._icon_dirs()
        name = notify.APP_REGISTRATIONS["claude"]["icon"]
        with (
            patch.object(notify, "ICONS_DIR", repo_icons),
            patch.object(Path, "home", return_value=home),
            patch.dict(os.environ, {"AGENT_TOOLKIT_HOME": "relative/dir"}),
        ):
            self.assertIsNone(notify.get_harness_icon("Claude"))
            (repo_icons / name).write_bytes(b"png")
            self.assertEqual(notify.get_harness_icon("Claude"), repo_icons / name)

    @patch("shutil.which", return_value="/usr/bin/powershell.exe")
    @patch("subprocess.run")
    def test_send_wsl_toast_invokes_powershell(self, mock_run: MagicMock, mock_which: MagicMock) -> None:
        mock_run.return_value = MagicMock(returncode=0)
        success = notify.send_wsl_toast("Test Title", "Test Message")
        self.assertTrue(success)
        mock_run.assert_called_once()
        args, kwargs = mock_run.call_args
        cmd = args[0]
        self.assertEqual(cmd[0], "/usr/bin/powershell.exe")
        self.assertIn("-NoProfile", cmd)
        self.assertIn("-NonInteractive", cmd)
        self.assertIn("-InputFormat", cmd)
        self.assertIn("| Out-Null", cmd[6])
        self.assertIn("Test Title", cmd[6])
        self.assertIn("Test Message", cmd[6])

    @patch("shutil.which", return_value=None)
    @patch("os.path.exists", return_value=False)
    def test_send_wsl_toast_missing_powershell(self, mock_exists: MagicMock, mock_which: MagicMock) -> None:
        success = notify.send_wsl_toast("Test Title", "Test Message")
        self.assertFalse(success)

    @patch("subprocess.run")
    def test_send_macos_notification(self, mock_run: MagicMock) -> None:
        mock_run.return_value = MagicMock(returncode=0)
        success = notify.send_macos_notification('Title with "quotes"', 'Msg with "quotes"')
        self.assertTrue(success)
        mock_run.assert_called_once()
        args, _ = mock_run.call_args
        self.assertEqual(args[0][0], "osascript")
        self.assertIn('\\"quotes\\"', args[0][2])

    @patch("shutil.which", return_value="/usr/bin/notify-send")
    @patch("subprocess.run")
    def test_send_linux_notification(self, mock_run: MagicMock, mock_which: MagicMock) -> None:
        mock_run.return_value = MagicMock(returncode=0)
        success = notify.send_linux_notification("Linux Title", "Linux Message", urgency="low")
        self.assertTrue(success)
        mock_run.assert_called_once_with(
            ["notify-send", "-u", "low", "Linux Title", "Linux Message"],
            capture_output=True,
            timeout=3,
            check=False,
        )

    @patch("notify.is_wsl", return_value=True)
    @patch("notify.send_terminal_osc")
    @patch("notify.send_wsl_toast")
    def test_dispatch_notification_wsl(
        self,
        mock_wsl_toast: MagicMock,
        mock_osc: MagicMock,
        mock_is_wsl: MagicMock,
    ) -> None:
        notify.dispatch_notification(
            title="Task Done",
            message="All tests pass",
            harness="Pi",
        )
        mock_osc.assert_called_once_with("Pi · Task Done", "All tests pass", verbose=False)
        self.assertTrue(mock_wsl_toast.called)


    @patch("shutil.which", return_value="/usr/bin/powershell.exe")
    @patch("subprocess.run")
    def test_send_wsl_toast_nonzero_exit_code(self, mock_run: MagicMock, mock_which: MagicMock) -> None:
        mock_run.return_value = MagicMock(returncode=1, stderr="Error: Toast failed")
        success = notify.send_wsl_toast("Test Title", "Test Message")
        self.assertFalse(success)

    def test_clean_osc_text(self) -> None:
        raw = "Hello;\033[31mworld\007!\nHow are\ryou?"
        cleaned = notify._clean_osc_text(raw)
        self.assertEqual(cleaned, "Hello [31mworld! How are you?")

    def test_parse_codex_payload_truncation(self) -> None:
        import json
        payload = json.dumps({
            "type": "agent-turn-complete",
            "last-assistant-message": "Line 1\n\nLine 2 with " + "word " * 50,
        })
        msg = notify.parse_codex_payload(payload, max_length=60)
        self.assertTrue(msg.endswith("…"))
        self.assertLessEqual(len(msg), 60)
        self.assertNotIn("\n", msg)

    @patch("notify.is_wsl", return_value=True)
    @patch("notify.send_terminal_osc")
    @patch("notify.send_wsl_toast")
    def test_dispatch_notification_agy_no_stutter(
        self,
        mock_wsl_toast: MagicMock,
        mock_osc: MagicMock,
        mock_is_wsl: MagicMock,
    ) -> None:
        notify.dispatch_notification(
            title="Antigravity",
            message="Run completed",
            harness="AGY",
        )
        mock_osc.assert_called_once_with("Antigravity", "Run completed", verbose=False)
        mock_wsl_toast.assert_called_once_with(
            title="Antigravity",
            message="Run completed",
            harness="AGY",
            icon_path=mock_wsl_toast.call_args[1]["icon_path"],
            verbose=False,
        )


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
