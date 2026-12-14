#!/usr/bin/env python3
"""Tests for settings_seed_drift_check.py. Run with: python3 test_settings_seed_drift_check.py

Covers the redesign (additive-only ``fix``, denylist cosmetics, loud-fail
on JSONC parse errors, refusal while a Claude Code session is active).
"""

import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402
from pytest_shim import pytest  # noqa: E402
import harness_spec
import settings_seed_drift_check as ssdc

REPO_ROOT = Path(__file__).resolve().parent.parent

# ── committed seed key coverage (class guard) — expectation sets ────────────
# Deliberately hardcoded, not derived from ssdc.SETTINGS_COSMETIC_KEYS /
# ssdc.OPENCODE_COSMETIC_KEYS: deriving from those would make the coverage
# test below tautological (the test's expectation and the checker's actual
# behavior would come from the identical source, so a silent
# misclassification in production could never fail the test). This is a
# second, independent source of truth, hand-maintained alongside the
# production constants.
EXPECTED_SETTINGS_COSMETIC = frozenset(
    {
        "tui",
        "voice",
        "theme",
        "statusLine",
        "model",
        "agentPushNotifEnabled",
    }
)
EXPECTED_SETTINGS_NONCOSMETIC = frozenset(
    {
        "permissions",
        "hooks",
        "skipDangerousModePermissionPrompt",
        "autoCompactEnabled",
        "skillOverrides",
        "deniedMcpServers",
    }
)
EXPECTED_OPENCODE_COSMETIC = frozenset({"$schema", "agent"})
EXPECTED_OPENCODE_NONCOSMETIC = frozenset({"permission"})

_DRIFT_SENTINEL = "__drift_sentinel__"


def _drift_perturb(value: object) -> object:
    """Return a value guaranteed to differ from ``value`` under ``!=``,
    while staying JSON-serializable, for any JSON scalar/structure type."""
    if isinstance(value, dict):
        return {**value, _DRIFT_SENTINEL: True}
    if isinstance(value, list):
        return [*value, _DRIFT_SENTINEL]
    if isinstance(value, bool):
        return not value
    if isinstance(value, str):
        return value + _DRIFT_SENTINEL
    if isinstance(value, (int, float)):
        return value + 1
    return _DRIFT_SENTINEL  # None or any other JSON scalar type


def _assert_no_key_name_collisions(keys: frozenset[str]) -> None:
    """Fail loudly if any key name is a substring of another — the
    behavioral check in ``_assert_seed_key_coverage`` uses plain substring
    matching against ``cmd_check``'s output, which would become ambiguous
    if that ever holds. Not expected to fire against today's committed
    keys; it's a tripwire for a future key addition."""
    for a in keys:
        for b in keys:
            if a != b and a in b:
                raise AssertionError(
                    f"key {a!r} is a substring of key {b!r} — substring-based "
                    "drift assertions in _assert_seed_key_coverage would be "
                    "ambiguous for this pair; rename or use a more precise "
                    "output match"
                )


class SettingsSeedDriftCheckTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        self.home = Path(self.tmpdir) / "home"
        self.home.mkdir()
        self.repo_root = Path(self.tmpdir) / "seed-repo"
        self.claude_dir = self.repo_root / "claude"
        self.claude_dir.mkdir(parents=True)
        self.opencode_dir = self.repo_root / "opencode"
        self.opencode_dir.mkdir(parents=True)
        self.pi_dir = self.repo_root / "pi"
        self.pi_dir.mkdir(parents=True)
        self.state_dir = self.home / ".local" / "state" / "agent-toolkit"
        self.state_dir.mkdir(parents=True)

        self._patches = [
            patch.object(ssdc, "HOME", self.home),
            patch.object(ssdc, "REPO_ROOT", self.repo_root),
            patch.object(ssdc, "PROFILE_MARKER", self.state_dir / "profile"),
            # SessionStart refusal gate must not fire from any test that
            # isn't explicitly exercising it.
            patch.object(ssdc, "_sessions_active", lambda: 0),
            # This machine is itself a live instance of the WSL VS Code
            # symlink bug (see install.py's _vscode_wsl_user_dir), so the
            # real function resolves here — default it off so unrelated
            # tests don't pick up real machine state; vscode-specific
            # tests override it explicitly.
            patch.object(ssdc, "_vscode_wsl_user_dir", lambda: None),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in self._patches:
            p.stop()
        shutil.rmtree(self.tmpdir)

    # ── setup helpers ──────────────────────────────────────────────────

    def write_settings_seed(
        self, body: dict[str, object], *, name: str = "settings.json"
    ) -> None:
        (self.claude_dir / name).write_text(json.dumps(body, indent=2) + "\n")

    def write_settings_seed_raw(
        self, text: str, *, name: str = "settings.json"
    ) -> None:
        (self.claude_dir / name).write_text(text)

    def write_live_settings(self, body: dict[str, object]) -> None:
        live_dir = self.home / ".claude"
        live_dir.mkdir(parents=True, exist_ok=True)
        (live_dir / "settings.json").write_text(json.dumps(body, indent=2) + "\n")

    def write_live_settings_raw(self, text: str) -> None:
        live_dir = self.home / ".claude"
        live_dir.mkdir(parents=True, exist_ok=True)
        (live_dir / "settings.json").write_text(text)

    def write_opencode_seed(self, body: dict[str, object]) -> None:
        (self.opencode_dir / "opencode.jsonc").write_text(
            json.dumps(body, indent=2) + "\n"
        )

    def write_live_opencode(self, body: dict[str, object]) -> None:
        oc_dir = self.home / ".config" / "opencode"
        oc_dir.mkdir(parents=True, exist_ok=True)
        (oc_dir / "opencode.jsonc").write_text(json.dumps(body, indent=2) + "\n")

    def write_live_opencode_raw(self, text: str) -> None:
        oc_dir = self.home / ".config" / "opencode"
        oc_dir.mkdir(parents=True, exist_ok=True)
        (oc_dir / "opencode.jsonc").write_text(text)

    def write_pi_seed(self, body: dict[str, object]) -> None:
        (self.pi_dir / "settings.json").write_text(json.dumps(body, indent=2) + "\n")

    def write_pi_seed_raw(self, text: str) -> None:
        (self.pi_dir / "settings.json").write_text(text)

    def write_live_pi(self, body: dict[str, object]) -> None:
        pi_live_dir = self.home / ".pi" / "agent"
        pi_live_dir.mkdir(parents=True, exist_ok=True)
        (pi_live_dir / "settings.json").write_text(json.dumps(body, indent=2) + "\n")

    def write_live_pi_raw(self, text: str) -> None:
        pi_live_dir = self.home / ".pi" / "agent"
        pi_live_dir.mkdir(parents=True, exist_ok=True)
        (pi_live_dir / "settings.json").write_text(text)

    def mark_work(self) -> None:
        (self.state_dir / "profile").write_text("work\n")

    def vscode_user_dir(self) -> Path:
        d = self.home / "winappdata"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def write_vscode_seed(self, name: str, text: str) -> None:
        d = self.repo_root / "vscode"
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(text)

    def write_live_vscode(self, name: str, text: str) -> None:
        (self.vscode_user_dir() / name).write_text(text)

    def run_check(self, quiet: bool = False, hook: bool = False) -> tuple[str, int]:
        out = io.StringIO()
        err = io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            # Mirror the two real entry paths: main's plain default, and the
            # explicit --hook flavour the work-profile hook runs.
            code = (
                ssdc.cmd_check(quiet=quiet, hook=True)
                if hook
                else ssdc.cmd_check(quiet=quiet)
            )
        return out.getvalue().strip(), code

    def run_fix(self) -> tuple[str, int]:
        out = io.StringIO()
        err = io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            code = ssdc.cmd_fix()
        return out.getvalue().strip(), code

    def run_sync(self, root: Path | None = None) -> tuple[str, int]:
        out = io.StringIO()
        err = io.StringIO()
        target_root = root if root is not None else self.repo_root
        with patch("sys.stdout", out), patch("sys.stderr", err):
            code = ssdc.cmd_sync_to_seed(target_root)
        return out.getvalue().strip(), code

    def run_push_vscode(
        self, root: Path | None = None, *, yes: bool = False
    ) -> tuple[str, int]:
        out = io.StringIO()
        err = io.StringIO()
        target_root = root if root is not None else self.repo_root
        with patch("sys.stdout", out), patch("sys.stderr", err):
            code = ssdc.cmd_push_vscode(target_root, yes=yes)
        return out.getvalue().strip(), code

    def load_live_settings(self) -> dict[str, object]:
        return json.loads((self.home / ".claude" / "settings.json").read_text())

    def load_live_opencode(self) -> dict[str, object]:
        return json.loads(
            (self.home / ".config" / "opencode" / "opencode.jsonc").read_text()
        )

    def load_settings_seed(self, name: str = "settings.json") -> dict[str, object]:
        return json.loads((self.claude_dir / name).read_text())

    def load_opencode_seed(self) -> dict[str, object]:
        return json.loads((self.opencode_dir / "opencode.jsonc").read_text())

    # ── _non_cosmetic_drift unit (denylist, not allowlist) ──────────────

    def test_non_cosmetic_drift_reports_unknown_future_security_key(self) -> None:
        # skipDangerousModePermissionPrompt is shipped today; the old
        # allowlist silently missed it. The denylist must surface it.
        seed = {"skipDangerousModePermissionPrompt": True, "theme": "light"}
        live = {"skipDangerousModePermissionPrompt": False, "theme": "dark"}
        result = ssdc._non_cosmetic_drift(seed, live, ssdc.SETTINGS_COSMETIC_KEYS)
        self.assertIn("skipDangerousModePermissionPrompt", result)
        self.assertNotIn("theme", result)

    def test_non_cosmetic_drift_silent_on_cosmetic_only(self) -> None:
        seed = {"theme": "light", "model": "x", "voiceEnabled": False}
        live = {"theme": "dark", "model": "y", "voiceEnabled": True}
        result = ssdc._non_cosmetic_drift(seed, live, ssdc.SETTINGS_COSMETIC_KEYS)
        self.assertEqual(result, [])

    def test_non_cosmetic_drift_reports_permissions_and_hooks(self) -> None:
        seed = {"permissions": {"allow": []}, "hooks": {}}
        live = {"permissions": {"allow": ["Bash(x)"]}, "hooks": {"X": []}}
        result = ssdc._non_cosmetic_drift(seed, live, ssdc.SETTINGS_COSMETIC_KEYS)
        self.assertEqual(result, ["hooks", "permissions"])

    def test_non_cosmetic_drift_routes_through_json_key_drift(self) -> None:
        """Regression: the cosmetic filter must consume the shared
        ``json_key_drift`` (settings_seed's canonical key-diff), not
        re-derive the set difference locally and silently re-diverge."""
        seed = {"b": 1, "theme": "x"}
        live = {"b": 2, "theme": "y"}
        with patch.object(
            ssdc, "json_key_drift", return_value=["a", "b"]
        ) as mock_diff:
            result = ssdc._non_cosmetic_drift(
                seed, live, ssdc.SETTINGS_COSMETIC_KEYS
            )
        self.assertEqual(mock_diff.call_count, 1)
        self.assertEqual(result, ["a", "b"])  # filtered by cosmetics only

    # ── profile resolution (unchanged behavior) ─────────────────────────

    def test_resolve_profile_defaults_personal_no_marker(self) -> None:
        self.assertEqual(ssdc.resolve_profile(), "personal")

    def test_resolve_profile_work_when_marker_says_work(self) -> None:
        self.mark_work()
        self.assertEqual(ssdc.resolve_profile(), "work")

    def test_settings_seed_path_personal(self) -> None:
        self.assertEqual(ssdc.settings_seed_path(), self.claude_dir / "settings.json")

    def test_settings_seed_path_work(self) -> None:
        self.mark_work()
        self.assertEqual(
            ssdc.settings_seed_path(), self.claude_dir / "settings.work.json"
        )

    def test_opencode_seed_path_personal(self) -> None:
        self.assertEqual(
            ssdc.opencode_seed_path(), self.opencode_dir / "opencode.jsonc"
        )

    def test_opencode_seed_path_work_is_none(self) -> None:
        self.mark_work()
        self.assertIsNone(ssdc.opencode_seed_path())

    # ── cmd_check end-to-end (denylist reporting) ───────────────────────

    def test_check_silent_when_no_live_settings(self) -> None:
        self.write_settings_seed({"permissions": {"allow": []}})
        out, code = self.run_check()
        self.assertEqual(out, "")
        self.assertEqual(code, 0)

    def test_check_silent_when_critical_keys_match(self) -> None:
        self.write_settings_seed(
            {"permissions": {"allow": ["Bash(x)"]}, "hooks": {}, "theme": "light"}
        )
        self.write_live_settings(
            {"permissions": {"allow": ["Bash(x)"]}, "hooks": {}, "theme": "dark"}
        )
        out, code = self.run_check()
        self.assertEqual(out, "")
        self.assertEqual(code, 0)

    def test_check_reports_settings_critical_drift(self) -> None:
        self.write_settings_seed({"permissions": {"allow": []}, "hooks": {}})
        self.write_live_settings(
            {"permissions": {"allow": ["Bash(BAD)"]}, "hooks": {}, "theme": "light"}
        )
        out, _ = self.run_check()
        self.assertIn("settings.json drifted", out)
        self.assertIn("permissions", out)
        self.assertIn("fix`", out)
        self.assertNotIn("theme", out)  # cosmetic — not reported

    def test_check_reports_hooks_drift(self) -> None:
        # A hook-less event key carries no meaning (the comparison normalizes
        # those away), so the drift fixture uses a real group.
        self.write_settings_seed(
            {
                "permissions": {"allow": []},
                "hooks": {
                    "SessionStart": [
                        {
                            "hooks": [
                                {"type": "command", "command": "python3 seed.py"}
                            ]
                        }
                    ]
                },
            }
        )
        self.write_live_settings({"permissions": {"allow": []}, "hooks": {}})
        out, _ = self.run_check()
        self.assertIn("hooks", out)

    def test_check_reports_unknown_future_security_key_drift(self) -> None:
        # A key that isn't permissions/hooks and isn't in the cosmetic
        # denylist must be reported by default (the plan's whole point).
        self.write_settings_seed({"permissions": {"allow": []}, "autoCompact": True})
        self.write_live_settings({"permissions": {"allow": []}, "autoCompact": False})
        out, _ = self.run_check()
        self.assertIn("autoCompact", out)

    # ── order-insensitive permission lists + honest exit code ──────────

    @pytest.mark.regression(
        "permission-list-order-reads-as-drift",
        "AssertionError: 'settings.json drifted from seed (settings.json) on: permissions",
    )
    def test_check_ignores_permission_list_order(self) -> None:
        # Same rules on both sides, different order — the state `fix`
        # itself produces by appending. Must not read as drift.
        self.write_settings_seed(
            {
                "permissions": {
                    "allow": ["Bash(A)", "Bash(B)"],
                    "deny": ["Bash(D1)", "Bash(D2)"],
                    "ask": ["Bash(K1)", "Bash(K2)"],
                }
            }
        )
        self.write_live_settings(
            {
                "permissions": {
                    "allow": ["Bash(B)", "Bash(A)"],
                    "deny": ["Bash(D2)", "Bash(D1)"],
                    "ask": ["Bash(K2)", "Bash(K1)"],
                }
            }
        )
        out, code = self.run_check()
        self.assertEqual(out, "")
        self.assertEqual(code, 0)

    @pytest.mark.regression(
        "fix-appended-rules-still-read-as-drift",
        "AssertionError: 'settings.json drifted from seed (settings.json) on: permissions",
    )
    def test_check_clean_after_fix_appends_missing_rules(self) -> None:
        # The item's own loop: live is missing a seed rule, `fix` appends it
        # (at the end), and `check` must then report clean.
        self.write_settings_seed(
            {"permissions": {"allow": ["Bash(A)", "Bash(B)", "Bash(C)"]}}
        )
        self.write_live_settings({"permissions": {"allow": ["Bash(C)", "Bash(A)"]}})
        self.run_fix()
        out, code = self.run_check()
        self.assertEqual(out, "")
        self.assertEqual(code, 0)

    @pytest.mark.regression(
        "check-permission-drift-exits-zero", "AssertionError: 0 != 1"
    )
    def test_check_still_reports_missing_or_extra_rules(self) -> None:
        # Both directions, one list at a time: a missing allow rule, an extra
        # allow rule, a removed deny rule, and changed ask rules must each
        # report and exit 1.
        cases = (
            (
                {"allow": ["Bash(A)"]},
                {"allow": []},
            ),
            (
                {"allow": ["Bash(A)"]},
                {"allow": ["Bash(A)", "Bash(EXTRA)"]},
            ),
            (
                {"deny": ["Bash(rm *)"]},
                {"deny": []},
            ),
            (
                {"ask": ["Bash(git commit)"]},
                {"ask": ["Bash(git push)"]},
            ),
        )
        for seed_perm, live_perm in cases:
            with self.subTest(seed=seed_perm, live=live_perm):
                self.write_settings_seed({"permissions": seed_perm})
                self.write_live_settings({"permissions": live_perm})
                out, code = self.run_check()
                self.assertIn("permissions", out)
                self.assertEqual(code, 1)

    @pytest.mark.regression(
        "check-hook-cli-flag-missing",
        "SystemExit: 2",
    )
    def test_check_hook_cli_prints_drift_and_exits_zero(self) -> None:
        # The work profile literally runs `check --hook`, so exercise the
        # argv path end to end: argparse must accept the flag and main must
        # forward it. Claude only keeps a zero-exit hook's stdout as context.
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_live_settings({"permissions": {"allow": ["Bash(BAD)"]}})
        out = io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", io.StringIO()):
            code = ssdc.main(["check", "--hook"])
        self.assertIn("settings.json drifted", out.getvalue())
        self.assertEqual(code, 0)

    @pytest.mark.regression(
        "hook-mode-fails-on-unparseable-live-file",
        "TypeError: cmd_check() got an unexpected keyword argument 'hook'",
    )
    def test_check_hook_mode_keeps_parse_failure_non_fatal(self) -> None:
        # A malformed live file must print its diagnostic but still exit 0 in
        # hook mode, or a work-profile session loses the message from context.
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_live_settings_raw("{ not valid json ")
        out, code = self.run_check(hook=True)
        self.assertIn("cannot parse", out)
        self.assertEqual(code, 0)

    def test_check_hook_mode_prints_drift_and_exits_zero(self) -> None:
        # No regression marker: the CLI test above is the red one; this
        # pins cmd_check's own hook=True contract.
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_live_settings({"permissions": {"allow": ["Bash(BAD)"]}})
        out, code = self.run_check(hook=True)
        self.assertIn("settings.json drifted", out)
        self.assertEqual(code, 0)

    @pytest.mark.regression(
        "bare-check-invocation-exits-zero-on-drift", "AssertionError: 0 != 1"
    )
    def test_check_bare_invocation_exits_nonzero_on_drift(self) -> None:
        # sessionstart_checks.py invokes the script with no subcommand, so
        # the hook flag must not be assumed present on the parsed args.
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_live_settings({"permissions": {"allow": ["Bash(BAD)"]}})
        out = io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", io.StringIO()):
            code = ssdc.main([])
        self.assertIn("settings.json drifted", out.getvalue())
        self.assertEqual(code, 1)

    @pytest.mark.regression("quiet-check-exits-zero-on-drift", "AssertionError: 0 != 1")
    def test_check_quiet_still_exits_nonzero_on_drift(self) -> None:
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_live_settings({"permissions": {"allow": ["Bash(BAD)"]}})
        out, code = self.run_check(quiet=True)
        self.assertEqual(out, "")
        self.assertEqual(code, 1)

    @pytest.mark.regression(
        "opencode-permission-drift-exits-zero", "AssertionError: 0 != 1"
    )
    def test_check_opencode_bash_order_is_clean_and_missing_entry_is_not(
        self,
    ) -> None:
        # permission.bash is a map, so entry order already compares equal
        # (locked in here); a genuinely missing entry must still report, and
        # now exits nonzero.
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed(
            {"permission": {"bash": {"git status*": "allow", "git log*": "allow"}}}
        )
        self.write_live_opencode(
            {"permission": {"bash": {"git log*": "allow", "git status*": "allow"}}}
        )
        out, code = self.run_check()
        self.assertEqual(out, "")
        self.assertEqual(code, 0)
        # A changed verdict on the SAME pattern set is a different permission
        # set, so it must still report (both keys kept, so only the verdict
        # differs).
        self.write_live_opencode(
            {
                "permission": {
                    "bash": {"git log*": "allow", "git status*": "ask"}
                }
            }
        )
        out, code = self.run_check()
        self.assertIn("permission", out)
        self.assertEqual(code, 1)
        self.write_live_opencode({"permission": {"bash": {"git status*": "allow"}}})
        out, code = self.run_check()
        self.assertIn("permission", out)
        self.assertEqual(code, 1)

    def test_fix_restores_stale_hook_command(self) -> None:
        # Upgrade path for an already-installed machine: fix rewrites hooks
        # wholesale from the seed, so the command actually shipped in
        # harness_spec (not a test-only synthetic) lands in the live file.
        # No regression marker: `fix` already overwrote hooks before this
        # change, so this locks in the upgrade path the spec documents rather
        # than failing red.
        work_hooks = {"SessionStart": harness_spec.LIFECYCLE_HOOKS["SessionStart"]["claude-work"]}
        self.assertIn("check --hook", json.dumps(work_hooks))
        old = {
            "SessionStart": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": (
                                "python3 ~/.agent-toolkit/scripts/"
                                "settings_seed_drift_check.py 2>/dev/null"
                            ),
                        }
                    ]
                }
            ]
        }
        self.write_settings_seed({"permissions": {"allow": []}, "hooks": work_hooks})
        self.write_live_settings({"permissions": {"allow": []}, "hooks": old})
        self.run_fix()
        self.assertEqual(self.load_live_settings()["hooks"], work_hooks)

    def test_check_opencode_silent_when_no_live_opencode(self) -> None:
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed({"permission": {"bash": {"git status*": "allow"}}})
        out, code = self.run_check()
        self.assertEqual(out, "")
        self.assertEqual(code, 0)

    def test_check_opencode_reports_permission_drift(self) -> None:
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed({"permission": {"bash": {"git status*": "allow"}}})
        self.write_live_opencode({"permission": {"bash": {"rm -f *": "allow"}}})
        out, code = self.run_check()
        self.assertIn("permission", out)
        self.assertEqual(code, 1)

    def test_check_opencode_drift_message_names_file_and_fix(self) -> None:
        # Regression: the opencode line used to be the bare key list
        # ("model, permission"), with no file name or remediation.
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed({"permission": {"bash": {"git status*": "allow"}}})
        self.write_live_opencode({"permission": {"bash": {"rm -f *": "allow"}}})
        out, _ = self.run_check()
        self.assertIn("opencode.jsonc drifted from seed", out)
        self.assertIn("settings_seed_drift_check.py fix`", out)

    def test_check_opencode_model_is_cosmetic(self) -> None:
        # The top-level model is a per-machine choice, as it is for Claude.
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed({"permission": {"bash": {"git status*": "allow"}}})
        self.write_live_opencode(
            {"model": "opencode/big-pickle", "permission": {"bash": {"git status*": "allow"}}}
        )
        out, code = self.run_check()
        self.assertEqual(out, "")
        self.assertEqual(code, 0)

    def test_check_opencode_reports_security_bypass(self) -> None:
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed({"permission": {"bash": {"git status*": "allow"}}})
        self.write_live_opencode(
            {"permission": {"bash": {"git status*": "allow", "xargs *": "allow"}}}
        )
        out, code = self.run_check()
        self.assertIn("SECURITY:", out)
        self.assertIn("xargs *", out)
        self.assertIn("fix`", out)
        self.assertEqual(code, 1)

    def test_check_opencode_security_uses_settings_seed_bypass_curation(self) -> None:
        # After the un-vendor rewire, check imports opencode_bypass_drift
        # from settings_seed.py, so its bypass curation (19 patterns) is the
        # single canonical list — a live-only newer pattern (uv *, not one of
        # the hook's old vendored xargs/awk two) is surfaced as SECURITY,
        # same as install.py's drift layer reports it. The fix path strips
        # that same reported set, so check and fix cannot drift apart again.
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed({"permission": {"bash": {"git status*": "allow"}}})
        self.write_live_opencode(
            {"permission": {"bash": {"git status*": "allow", "uv *": "allow"}}}
        )
        out, _ = self.run_check()
        self.assertIn("SECURITY:", out)
        self.assertIn("uv *", out)

    def test_check_work_profile_skips_opencode(self) -> None:
        self.mark_work()
        self.write_settings_seed(
            {"permissions": {"allow": []}, "hooks": {}}, name="settings.work.json"
        )
        self.write_live_opencode({"permission": {"bash": {"rm -f *": "allow"}}})
        out, _ = self.run_check()
        self.assertEqual(out, "")

    # ── loud-fail on JSONC / parse failure ──────────────────────────────

    def test_check_loudfails_on_unparseable_opencode_jsonc(self) -> None:
        # A // comment makes json.loads choke — the script must say so,
        # not silently report "no drift" (the silent-no-op bug the
        # redesign fixes).
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed({"permission": {"bash": {"git status*": "allow"}}})
        self.write_live_opencode_raw(
            '{\n  // a comment json.loads cannot parse\n  "permission": {}\n}\n'
        )
        out, code = self.run_check()
        self.assertNotEqual(code, 0)
        self.assertIn("cannot parse", out)
        self.assertIn("opencode", out)

    def test_check_loudfails_on_unparseable_settings_json(self) -> None:
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_live_settings_raw("{ not valid json ")
        out, code = self.run_check()
        self.assertNotEqual(code, 0)
        self.assertIn("cannot parse", out)

    def test_check_stays_silent_when_live_file_missing(self) -> None:
        # Missing-file is NOT a parse failure — it's "nothing to compare",
        # and must remain silent (no false alarm on a fresh machine).
        self.write_settings_seed({"permissions": {"allow": []}})
        out, code = self.run_check()
        self.assertEqual(out, "")
        self.assertEqual(code, 0)

    # ── pi settings drift: report missing seed keys, report-only ────────

    @staticmethod
    def _pi_seed() -> dict[str, object]:
        return {"lastChangelogVersion": "0.84.4", "retry": {"maxRetries": 10}}

    @pytest.mark.regression(
        "pi-settings-drift-unchecked",
        "AssertionError: 'retry.maxRetries' not found in ''",
    )
    def test_check_pi_reports_missing_seed_key(self) -> None:
        # A new seed key (retry.maxRetries) that never reached the live file
        # must be reported with its dotted path. Red before the change: the
        # checker had no pi seed at all, so nothing was reported.
        self.write_pi_seed(self._pi_seed())
        self.write_live_pi({"lastChangelogVersion": "1.1.0"})
        out, code = self.run_check()
        self.assertIn("retry.maxRetries", out)
        self.assertEqual(code, 1)

    def test_check_pi_silent_when_all_seed_keys_plus_extras(self) -> None:
        # A seed key missing from live is reported; the extra live keys
        # (defaultProvider, theme) are pi-maintained and never named.
        self.write_pi_seed(
            {
                "lastChangelogVersion": "0.84.4",
                "retry": {"maxRetries": 10},
                "newKey": 1,
            }
        )
        self.write_live_pi(
            {
                "lastChangelogVersion": "1.1.0",
                "retry": {"maxRetries": 10},
                "defaultProvider": "opencode-go",
                "theme": "dark",
            }
        )
        out, code = self.run_check()
        self.assertIn("newKey", out)
        self.assertNotIn("defaultProvider", out)
        self.assertNotIn("theme", out)
        self.assertEqual(code, 1)

    def test_check_pi_leaves_live_file_byte_identical(self) -> None:
        # Report-only: the drift line is printed (the pi path ran) but the
        # live file is left byte-identical.
        self.write_pi_seed(self._pi_seed())
        self.write_live_pi({"lastChangelogVersion": "1.1.0"})
        live_path = self.home / ".pi" / "agent" / "settings.json"
        before = live_path.read_bytes()
        out, code = self.run_check()
        self.assertIn("retry.maxRetries", out)
        self.assertEqual(live_path.read_bytes(), before)
        self.assertEqual(code, 1)

    def test_check_pi_ignores_last_changelog_version(self) -> None:
        # lastChangelogVersion is pi-maintained and ignored, but a seed key
        # missing from live is still reported.
        self.write_pi_seed(self._pi_seed())
        self.write_live_pi({})
        out, code = self.run_check()
        self.assertIn("retry.maxRetries", out)
        self.assertNotIn("lastChangelogVersion", out)
        self.assertEqual(code, 1)

    def test_check_pi_differing_value_on_present_key_is_silent(self) -> None:
        # Presence is by path, not value: retry.maxRetries present with a
        # different value is silent; a genuinely missing key is reported.
        self.write_pi_seed(
            {
                "lastChangelogVersion": "0.84.4",
                "retry": {"maxRetries": 10},
                "newKey": 1,
            }
        )
        self.write_live_pi(
            {"lastChangelogVersion": "1.1.0", "retry": {"maxRetries": 5}}
        )
        out, code = self.run_check()
        self.assertIn("newKey", out)
        self.assertNotIn("retry.maxRetries", out)
        self.assertEqual(code, 1)

    def test_check_pi_loudfails_on_unparseable_live(self) -> None:
        self.write_pi_seed(self._pi_seed())
        self.write_live_pi_raw("{ not valid json ")
        out, code = self.run_check()
        self.assertNotEqual(code, 0)
        self.assertIn("cannot parse", out)

    # ── cmd_fix: additive union for permissions.allow ──────────────────

    def test_fix_permissions_allow_is_additive_union_preserving_live(self) -> None:
        seed = {"permissions": {"allow": ["Bash(SEED_A)", "Bash(SEED_B)"]}}
        self.write_settings_seed(seed)
        # live already has SEED_A plus a live-only approval Live_USER_X
        live = {
            "permissions": {
                "allow": ["Bash(SEED_A)", "Bash(LIVE_USER_X)"],
                "deny": [],
                "ask": [],
            },
            "theme": "dark",  # cosmetic — must survive
        }
        self.write_live_settings(live)
        self.run_fix()
        repaired = self.load_live_settings()
        allow = repaired["permissions"]["allow"]  # type: ignore[index]
        # Live approval preserved, both seed entries present
        self.assertIn("Bash(LIVE_USER_X)", allow)
        self.assertIn("Bash(SEED_A)", allow)
        self.assertIn("Bash(SEED_B)", allow)
        # cosmetic preserved
        self.assertEqual(repaired["theme"], "dark")

    def test_fix_permissions_deny_restored_when_live_is_weakened_subset(self) -> None:
        # Live deny=[] but seed deny=["Bash(rm *)"] → security regression,
        # wholesale-overwrite from seed.
        seed = {"permissions": {"allow": [], "deny": ["Bash(rm *)"], "ask": []}}
        self.write_settings_seed(seed)
        live = {"permissions": {"allow": [], "deny": [], "ask": []}}
        self.write_live_settings(live)
        self.run_fix()
        repaired = self.load_live_settings()
        self.assertEqual(repaired["permissions"]["deny"], ["Bash(rm *)"])  # type: ignore[index]

    def test_fix_permissions_deny_preserved_when_live_added_entries(self) -> None:
        # Live deny has entries seed lacks → not a weakened subset → preserve.
        seed = {"permissions": {"allow": [], "deny": ["Bash(rm *)"], "ask": []}}
        self.write_settings_seed(seed)
        live = {
            "permissions": {
                "allow": [],
                "deny": ["Bash(rm *)", "Bash(LIVE_EXTRA)"],
                "ask": [],
            }
        }
        self.write_live_settings(live)
        self.run_fix()
        repaired = self.load_live_settings()
        self.assertEqual(
            repaired["permissions"]["deny"],  # type: ignore[index]
            ["Bash(rm *)", "Bash(LIVE_EXTRA)"],
        )

    def test_fix_permissions_ask_union_when_differing(self) -> None:
        # Live ask and seed ask differ → union: the seed's prompts are added,
        # live's own extra prompts kept. Adding an ask can only add a prompt.
        seed = {"permissions": {"allow": [], "ask": ["Bash(git commit)"]}}
        self.write_settings_seed(seed)
        live = {"permissions": {"allow": [], "ask": ["Bash(git push)"]}}
        self.write_live_settings(live)
        out, _ = self.run_fix()
        repaired = self.load_live_settings()
        self.assertEqual(
            repaired["permissions"]["ask"],  # type: ignore[index]
            ["Bash(git push)", "Bash(git commit)"],
        )
        self.assertIn("permissions.ask", out)

    @pytest.mark.regression(
        "fix-keeps-stale-deny-on-same-count-replacement",
        "AssertionError: 'Bash(SEED_DENY)' not found in ['Bash(STALE_DENY)']",
    )
    def test_fix_permissions_deny_union_on_same_count_replacement(self) -> None:
        # Live has one stale deny (an old path), seed has one current deny:
        # equal counts, so the old "weakened subset" test never fired and the
        # current deny never reached live. Deny/ask now merge as seed ∪ live.
        seed = {"permissions": {"allow": [], "deny": ["Bash(SEED_DENY)"], "ask": []}}
        self.write_settings_seed(seed)
        live = {"permissions": {"allow": [], "deny": ["Bash(STALE_DENY)"], "ask": []}}
        self.write_live_settings(live)
        self.run_fix()
        deny = self.load_live_settings()["permissions"]["deny"]  # type: ignore[index]
        self.assertIn("Bash(SEED_DENY)", deny)
        self.assertIn("Bash(STALE_DENY)", deny)

    @pytest.mark.regression(
        "fix-allow-appended-after-live-ask-overrides-it",
        "AssertionError: 3 not less than 1",
    )
    def test_fix_opencode_added_allow_lands_after_catch_all_before_live_ask(
        self,
    ) -> None:
        # Last match wins in opencode. Appending a new seed allow to the end of
        # live put it after a live ask it should never override; inserting it
        # before the catch-all would let "*": "ask" shadow it. It belongs
        # right after the catch-all.
        import gen_permissions

        seed_bash = {
            "*": "ask",
            "ls*": "allow",
            "git commit --dry-run*": "allow",
            "git commit*": "ask",
        }
        self.write_opencode_seed({"permission": {"bash": seed_bash}})
        live_bash = {"*": "ask", "git commit*": "ask"}
        self.write_live_opencode({"permission": {"bash": live_bash}})
        self.run_fix()
        repaired = json.loads(
            (self.home / ".config" / "opencode" / "opencode.jsonc").read_text()
        )["permission"]["bash"]
        keys = list(repaired)
        self.assertEqual(keys[0], "*")
        self.assertLess(keys.index("git commit --dry-run*"), keys.index("git commit*"))
        self.assertEqual(
            gen_permissions.opencode_verdict(repaired, "git commit --dry-run"),
            gen_permissions.opencode_verdict(seed_bash, "git commit --dry-run"),
        )
        self.assertEqual(gen_permissions.opencode_verdict(repaired, "ls -la"), "allow")

    def test_fix_opencode_added_ask_and_deny_go_last(self) -> None:
        seed_bash = {"*": "ask", "git *": "allow", "git push*": "ask", "rm *": "deny"}
        self.write_opencode_seed({"permission": {"bash": seed_bash}})
        self.write_live_opencode({"permission": {"bash": {"*": "ask", "git *": "allow"}}})
        self.run_fix()
        repaired = json.loads(
            (self.home / ".config" / "opencode" / "opencode.jsonc").read_text()
        )["permission"]["bash"]
        self.assertEqual(list(repaired), ["*", "git *", "git push*", "rm *"])

    def _repaired_bash(self) -> dict[str, object]:
        return json.loads(
            (self.home / ".config" / "opencode" / "opencode.jsonc").read_text()
        )["permission"]["bash"]

    @pytest.mark.regression(
        "fix-appended-ask-overrides-live-deny",
        "AssertionError: 'ask' != 'deny'",
    )
    def test_fix_opencode_added_ask_never_weakens_live_deny(self) -> None:
        import gen_permissions

        seed_bash = {"*": "ask", "git commit*": "ask"}
        self.write_opencode_seed({"permission": {"bash": seed_bash}})
        live_bash = {"*": "ask", "git status*": "allow", "git *": "deny"}
        self.write_live_opencode({"permission": {"bash": live_bash}})
        self.run_fix()
        repaired = self._repaired_bash()
        self.assertEqual(gen_permissions.opencode_verdict(repaired, "git commit -m x"), "deny")
        self.assertLess(list(repaired).index("git status*"), list(repaired).index("git commit*"))

    @pytest.mark.regression(
        "fix-appends-missing-catch-all-after-live-allows",
        "AssertionError: 'ask' != 'allow'",
    )
    def test_fix_opencode_missing_catch_all_goes_first(self) -> None:
        import gen_permissions

        self.write_opencode_seed({"permission": {"bash": {"*": "ask", "ls*": "allow"}}})
        self.write_live_opencode({"permission": {"bash": {"git status*": "allow"}}})
        self.run_fix()
        repaired = self._repaired_bash()
        self.assertEqual(gen_permissions.opencode_verdict(repaired, "git status"), "allow")
        self.assertEqual(list(repaired)[0], "*")

    @pytest.mark.regression(
        "fix-adds-allows-over-a-live-deny-catch-all",
        "AssertionError: 'allow' != 'deny'",
    )
    def test_fix_opencode_never_adds_allows_over_live_deny_catch_all(self) -> None:
        import gen_permissions

        self.write_opencode_seed({"permission": {"bash": {"*": "ask", "ls*": "allow"}}})
        self.write_live_opencode({"permission": {"bash": {"*": "deny"}}})
        out, _ = self.run_fix()
        repaired = self._repaired_bash()
        self.assertEqual(gen_permissions.opencode_verdict(repaired, "ls"), "deny")
        self.assertIn("ls*", out)

    @pytest.mark.regression(
        "fix-added-ask-overrides-live-deny-catch-all",
        "AssertionError: 'ask' != 'deny'",
    )
    def test_fix_opencode_never_adds_asks_over_live_deny_catch_all(self) -> None:
        # Same lockdown reasoning as the allow case above: a seed ask placed
        # after a live "*": "deny" catch-all converts deny → ask under
        # last-match-wins, weakening a deliberate lockdown.
        import gen_permissions

        self.write_opencode_seed(
            {"permission": {"bash": {"*": "deny", "git commit*": "ask"}}}
        )
        self.write_live_opencode({"permission": {"bash": {"*": "deny"}}})
        out, _ = self.run_fix()
        repaired = self._repaired_bash()
        self.assertEqual(
            gen_permissions.opencode_verdict(repaired, "git commit -m x"), "deny"
        )
        self.assertIn("git commit*", out)

    @pytest.mark.regression(
        "fix-added-ask-shadowed-by-later-live-allow",
        "AssertionError: 'git commit*' unexpectedly found in {'*': 'ask', "
        "'git commit*': 'ask', 'rm *': 'deny', 'git *': 'allow'}",
    )
    def test_fix_opencode_skips_ask_shadowed_by_later_live_allow(self) -> None:
        # A new ask is inserted before the first live deny so it can never
        # weaken one — but a live allow positioned after that point still
        # decides (last match wins), making the "added" ask inert. Silent
        # insertion would report a repair that never takes effect.
        import gen_permissions

        self.write_opencode_seed(
            {
                "permission": {
                    "bash": {
                        "*": "ask",
                        "rm *": "deny",
                        "git *": "allow",
                        "git commit*": "ask",
                    }
                }
            }
        )
        self.write_live_opencode(
            {"permission": {"bash": {"*": "ask", "rm *": "deny", "git *": "allow"}}}
        )
        out, _ = self.run_fix()
        repaired = self._repaired_bash()
        self.assertNotIn("git commit*", repaired)
        self.assertIn("git commit*", out)
        # live verdict untouched
        self.assertEqual(
            gen_permissions.opencode_verdict(repaired, "git commit -m x"), "allow"
        )

    @pytest.mark.regression(
        "fix-hoists-live-deny-catch-all-and-flips-verdict",
        "AssertionError: 'allow' != 'deny'",
    )
    def test_fix_preserves_live_catch_all_position(self) -> None:
        # Reordering the live rules themselves — hoisting a trailing "*":
        # "deny" backstop to the front — flips commands the user had locked
        # down; adding a seed rule must never do that.
        import gen_permissions

        self.write_opencode_seed(
            {
                "permission": {
                    "bash": {"*": "deny", "git status*": "allow", "rm -rf *": "deny"}
                }
            }
        )
        self.write_live_opencode(
            {"permission": {"bash": {"git status*": "allow", "*": "deny"}}}
        )
        self.run_fix()
        repaired = self._repaired_bash()
        self.assertEqual(
            gen_permissions.opencode_verdict(repaired, "git status"), "deny"
        )

    @pytest.mark.regression(
        "fix-skips-ask-on-unrelated-later-live-allow",
        "AssertionError: 'git commit*' not found in {'*': 'ask', 'git *': "
        "'allow', 'rm *': 'deny', 'ls*': 'allow'}",
    )
    def test_fix_adds_ask_despite_unrelated_later_live_allow(self) -> None:
        # Only an overlapping later live allow can shadow the new ask; an
        # unrelated one (ls* vs git commit*) must not suppress the repair.
        import gen_permissions

        self.write_opencode_seed(
            {
                "permission": {
                    "bash": {
                        "*": "ask",
                        "git commit*": "ask",
                        "rm *": "deny",
                        "ls*": "allow",
                    }
                }
            }
        )
        self.write_live_opencode(
            {
                "permission": {
                    "bash": {
                        "*": "ask",
                        "git *": "allow",
                        "rm *": "deny",
                        "ls*": "allow",
                    }
                }
            }
        )
        self.run_fix()
        repaired = self._repaired_bash()
        self.assertIn("git commit*", repaired)
        self.assertEqual(
            gen_permissions.opencode_verdict(repaired, "git commit -m x"), "ask"
        )

    def test_fix_hooks_wholesale_overwritten_from_seed(self) -> None:
        # hooks are not live-modified by approvals → any divergence is
        # genuine drift → wholesale-overwrite from seed.
        seed = {
            "permissions": {"allow": []},
            "hooks": {
                "SessionStart": [{"hooks": [{"type": "command", "command": "X"}]}]
            },
        }
        self.write_settings_seed(seed)
        live = {"permissions": {"allow": []}, "hooks": {"StaleDrift": []}}
        self.write_live_settings(live)
        self.run_fix()
        repaired = self.load_live_settings()
        self.assertEqual(repaired["hooks"], seed["hooks"])

    def test_fix_hooks_dropped_when_seed_has_none(self) -> None:
        # seed has no hooks key; live has hooks → drop live's hooks
        # (wholesale: live becomes seed's hooks, which is empty). Live's
        # hooks carry no SessionStart groups, so the weakened-seed refusal
        # (see below) does not fire — the pinned drop behavior holds.
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_live_settings(
            {"permissions": {"allow": []}, "hooks": {"StaleDrift": []}}
        )
        self.run_fix()
        repaired = self.load_live_settings()
        self.assertNotIn("hooks", repaired)

    # ── cmd_fix: weakened-seed refusal for hooks (2026-09-04 incident) ──

    # The 22:23:17 shape: the seed (committed at 35fc7f7) had lost the
    # matcher-'*' herdr SessionStart group while live still had it, and a
    # concurrent `fix` wholesale-overwrote live hooks from the corrupted
    # seed — propagating the loss and silencing the drift alarm.
    HERDR_STAR_GROUP = {
        "matcher": "*",
        "hooks": [{"type": "command", "command": "herdr sessionstart"}],
    }
    SESSION_PATH_GROUP = {
        "matcher": "session-path",
        "hooks": [{"type": "command", "command": "echo path"}],
    }

    def _capture_fix_both_streams(self) -> tuple[str, str, int]:
        out = io.StringIO()
        err = io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            code = ssdc.cmd_fix()
        return out.getvalue(), err.getvalue(), code

    def test_fix_refuses_hooks_when_seed_lost_a_sessionstart_group(self) -> None:
        # Seed missing the matcher-'*' group live still has → refuse the
        # wholesale overwrite: live hooks byte-identical, loud warning.
        self.write_settings_seed(
            {
                "permissions": {"allow": []},
                "hooks": {"SessionStart": [self.SESSION_PATH_GROUP]},
            }
        )
        live_hooks = {"SessionStart": [self.SESSION_PATH_GROUP, self.HERDR_STAR_GROUP]}
        self.write_live_settings({"permissions": {"allow": []}, "hooks": live_hooks})
        out, err, code = self._capture_fix_both_streams()
        self.assertEqual(code, 0)
        self.assertEqual(self.load_live_settings()["hooks"], live_hooks)
        self.assertIn("refus", out.lower())
        self.assertIn("'*'", out)
        # _print_loud: the warning survives both a 2>/dev/null hook wiring
        # and stdout-only capture.
        self.assertIn("refus", err.lower())
        self.assertIn("sync-to-seed", out)

    def test_fix_refusal_is_hooks_scoped_permissions_still_repaired(self) -> None:
        # The refusal covers hooks only; permissions drift alongside it is
        # still repaired and backed up, and exit stays 0.
        self.write_settings_seed(
            {
                "permissions": {"allow": ["Bash(SEED)"]},
                "hooks": {"SessionStart": [self.SESSION_PATH_GROUP]},
            }
        )
        live_hooks = {"SessionStart": [self.HERDR_STAR_GROUP]}
        self.write_live_settings(
            {"permissions": {"allow": ["Bash(LIVE)"]}, "hooks": live_hooks}
        )
        out, _err, code = self._capture_fix_both_streams()
        self.assertEqual(code, 0)
        repaired = self.load_live_settings()
        self.assertEqual(repaired["hooks"], live_hooks)
        self.assertIn("Bash(SEED)", repaired["permissions"]["allow"])  # type: ignore[index]
        self.assertIn("repaired", out)
        backups = list((self.home / ".claude").glob("settings.json.bak.*"))
        self.assertEqual(len(backups), 1)

    def test_fix_refuses_when_multiple_matchers_lost(self) -> None:
        # Multiset loss across several matchers: both are named.
        group_a = {
            "matcher": "a",
            "hooks": [{"type": "command", "command": "a"}],
        }
        self.write_settings_seed(
            {"permissions": {"allow": []}, "hooks": {"SessionStart": [group_a]}}
        )
        live_hooks = {
            "SessionStart": [group_a, self.HERDR_STAR_GROUP, self.SESSION_PATH_GROUP]
        }
        self.write_live_settings({"permissions": {"allow": []}, "hooks": live_hooks})
        out, _err, _code = self._capture_fix_both_streams()
        self.assertEqual(self.load_live_settings()["hooks"], live_hooks)
        self.assertIn("'*'", out)
        self.assertIn("'session-path'", out)

    def test_fix_refuses_on_mixed_divergence(self) -> None:
        # Seed dropped group B but added group C: the loss of B alone must
        # trigger refusal — a plain strict-subset test would miss it.
        group_b = {
            "matcher": "b",
            "hooks": [{"type": "command", "command": "b"}],
        }
        group_c = {
            "matcher": "c",
            "hooks": [{"type": "command", "command": "c"}],
        }
        self.write_settings_seed(
            {
                "permissions": {"allow": []},
                "hooks": {"SessionStart": [self.SESSION_PATH_GROUP, group_c]},
            }
        )
        live_hooks = {"SessionStart": [self.SESSION_PATH_GROUP, group_b]}
        self.write_live_settings({"permissions": {"allow": []}, "hooks": live_hooks})
        out, _err, _code = self._capture_fix_both_streams()
        self.assertEqual(self.load_live_settings()["hooks"], live_hooks)
        self.assertIn("'b'", out)

    def test_fix_refuses_when_seed_sessionstart_malformed(self) -> None:
        # Structural corruption counts as zero groups → refuse.
        self.write_settings_seed(
            {"permissions": {"allow": []}, "hooks": {"SessionStart": "oops"}}
        )
        live_hooks = {"SessionStart": [self.HERDR_STAR_GROUP]}
        self.write_live_settings({"permissions": {"allow": []}, "hooks": live_hooks})
        out, _err, _code = self._capture_fix_both_streams()
        self.assertEqual(self.load_live_settings()["hooks"], live_hooks)
        self.assertIn("refus", out.lower())

    def test_fix_still_overwrites_when_live_hooks_not_a_dict(self) -> None:
        # Live's hooks isn't countable — nothing to lose, today's
        # wholesale overwrite proceeds.
        self.write_settings_seed(
            {
                "permissions": {"allow": []},
                "hooks": {"SessionStart": [self.HERDR_STAR_GROUP]},
            }
        )
        self.write_live_settings(
            {"permissions": {"allow": []}, "hooks": ["not-a-dict"]}
        )
        _out, _err, _code = self._capture_fix_both_streams()
        repaired = self.load_live_settings()
        self.assertEqual(repaired["hooks"], {"SessionStart": [self.HERDR_STAR_GROUP]})

    def test_fix_still_overwrites_when_counts_equal_contents_differ(self) -> None:
        # Wrapper-collapse shape: same matcher counts, differing contents —
        # contents are deliberately not compared (per the commit guard), so
        # the overwrite proceeds.
        seed_group = {
            "matcher": "*",
            "hooks": [{"type": "command", "command": "collapsed-wrapper"}],
        }
        self.write_settings_seed(
            {"permissions": {"allow": []}, "hooks": {"SessionStart": [seed_group]}}
        )
        live_hooks = {"SessionStart": [self.HERDR_STAR_GROUP]}
        self.write_live_settings({"permissions": {"allow": []}, "hooks": live_hooks})
        _out, _err, _code = self._capture_fix_both_streams()
        self.assertEqual(
            self.load_live_settings()["hooks"], {"SessionStart": [seed_group]}
        )

    def test_fix_still_overwrites_in_restore_direction(self) -> None:
        # Seed has a group live lacks — the core fix job — overwrite
        # proceeds (live gains the lost group back).
        self.write_settings_seed(
            {
                "permissions": {"allow": []},
                "hooks": {
                    "SessionStart": [self.SESSION_PATH_GROUP, self.HERDR_STAR_GROUP]
                },
            }
        )
        self.write_live_settings(
            {
                "permissions": {"allow": []},
                "hooks": {"SessionStart": [self.SESSION_PATH_GROUP]},
            }
        )
        _out, _err, _code = self._capture_fix_both_streams()
        self.assertEqual(
            self.load_live_settings()["hooks"],
            {"SessionStart": [self.SESSION_PATH_GROUP, self.HERDR_STAR_GROUP]},
        )

    def test_sync_still_mirrors_intentional_live_side_removal(self) -> None:
        # Reverse direction stays wholesale: live deliberately dropped the
        # matcher-'*' group → sync-to-seed mirrors the removal into the
        # seed (the weakened-seed refusal must never fire live->seed).
        self.write_settings_seed(
            {
                "permissions": {"allow": []},
                "hooks": {
                    "SessionStart": [self.SESSION_PATH_GROUP, self.HERDR_STAR_GROUP]
                },
            }
        )
        self.write_live_settings(
            {
                "permissions": {"allow": []},
                "hooks": {"SessionStart": [self.SESSION_PATH_GROUP]},
            }
        )
        out, code = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(
            self.load_settings_seed()["hooks"],
            {"SessionStart": [self.SESSION_PATH_GROUP]},
        )
        self.assertIn("mirrored from live", out)

    def test_refusal_fires_even_when_only_null_matcher_group_lost(self) -> None:
        # Groups with a missing/null matcher count under None, same as the
        # commit guard.
        no_matcher_group = {"hooks": [{"type": "command", "command": "startup"}]}
        self.write_settings_seed(
            {
                "permissions": {"allow": []},
                "hooks": {"SessionStart": [self.SESSION_PATH_GROUP]},
            }
        )
        live_hooks = {"SessionStart": [self.SESSION_PATH_GROUP, no_matcher_group]}
        self.write_live_settings({"permissions": {"allow": []}, "hooks": live_hooks})
        out, _err, _code = self._capture_fix_both_streams()
        self.assertEqual(self.load_live_settings()["hooks"], live_hooks)
        self.assertIn("(no matcher)", out)

    def test_fix_creates_backup(self) -> None:
        self.write_settings_seed({"permissions": {"allow": ["Bash(SEED)"]}})
        self.write_live_settings({"permissions": {"allow": ["Bash(BAD)"]}})
        self.run_fix()
        backups = list((self.home / ".claude").glob("settings.json.bak.*"))
        self.assertEqual(len(backups), 1)
        backup_content = json.loads(backups[0].read_text())
        self.assertEqual(backup_content["permissions"], {"allow": ["Bash(BAD)"]})

    def test_fix_atomic_write_preserves_other_live_keys(self) -> None:
        # Cosmetic + unknown future keys are preserved by fix.
        self.write_settings_seed(
            {"permissions": {"allow": ["Bash(SEED)"]}, "autoCompact": True}
        )
        self.write_live_settings(
            {
                "permissions": {"allow": ["Bash(BAD)"]},
                "autoCompact": False,
                "theme": "dark",
            }
        )
        self.run_fix()
        repaired = self.load_live_settings()
        # autoCompact and theme untouched (autoCompact isn't permissions/hooks)
        self.assertFalse(repaired["autoCompact"])
        self.assertEqual(repaired["theme"], "dark")
        # permissions.allow additive: BAD retained, SEED appended
        self.assertIn("Bash(BAD)", repaired["permissions"]["allow"])  # type: ignore[index]
        self.assertIn("Bash(SEED)", repaired["permissions"]["allow"])  # type: ignore[index]

    def test_fix_silent_when_no_critical_drift(self) -> None:
        self.write_settings_seed(
            {"permissions": {"allow": []}, "hooks": {}, "theme": "light"}
        )
        self.write_live_settings(
            {"permissions": {"allow": []}, "hooks": {}, "theme": "dark"}
        )
        out, _ = self.run_fix()
        self.assertIn("no auto-repairable drift", out)
        live = self.load_live_settings()
        self.assertEqual(live["theme"], "dark")

    # ── cmd_fix opencode (additive + bypass removal) ────────────────────

    def test_fix_opencode_bash_additive_preserves_live_patterns(self) -> None:
        seed_oc = {
            "permission": {"bash": {"git status*": "allow", "npm run*": "allow"}}
        }
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed(seed_oc)
        # live has git status* (matches seed) plus a live-only approval that
        # is not a curated bypass (copilot * is covered by the strip test)
        self.write_live_opencode(
            {"permission": {"bash": {"git status*": "allow", "rm -f *": "allow"}}}
        )
        self.run_fix()
        repaired = self.load_live_opencode()
        bash = repaired["permission"]["bash"]  # type: ignore[index]
        self.assertIn("git status*", bash)
        self.assertIn("npm run*", bash)  # appended from seed
        self.assertIn("rm -f *", bash)  # live-only preserved

    def test_fix_opencode_strips_bypass_patterns_even_under_additive(self) -> None:
        # Curated patterns present live but not seed → stripped even though
        # additive policy would otherwise preserve live-only entries. Cover
        # both the old two-pattern strip and a pattern it never handled.
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed({"permission": {"bash": {"git status*": "allow"}}})
        self.write_live_opencode(
            {
                "permission": {
                    "bash": {
                        "git status*": "allow",
                        "xargs *": "allow",
                        "copilot *": "allow",
                    }
                }
            }
        )
        self.run_fix()
        repaired = self.load_live_opencode()
        bash = repaired["permission"]["bash"]  # type: ignore[index]
        self.assertNotIn("xargs *", bash)
        self.assertNotIn("copilot *", bash)
        self.assertIn("git status*", bash)

    def test_check_only_reports_allow_verdicts_as_bypasses(self) -> None:
        # A deny or ask on a curated key is not an allow bypass. The second
        # fixture is the positive control: an allow on another curated key
        # must still produce a SECURITY line, so silence cannot pass this test.
        self.write_settings_seed({"permissions": {"allow": []}})
        seed_oc = {"permission": {"bash": {"git status*": "allow"}}}
        self.write_opencode_seed(seed_oc)
        self.write_live_opencode(
            {
                "permission": {
                    "bash": {
                        "git status*": "allow",
                        "xargs *": "deny",
                        "awk *": "ask",
                    }
                }
            }
        )
        out, code = self.run_check()
        self.assertNotIn("SECURITY:", out)
        self.assertEqual(code, 1)  # generic permission-key drift remains

        live = self.load_live_opencode()
        live["permission"]["bash"]["DEVSTATUS_AGENT=1 python3 *"] = "allow"  # type: ignore[index]
        self.write_live_opencode(live)
        out, _ = self.run_check()
        self.assertIn("SECURITY:", out)
        self.assertIn("DEVSTATUS_AGENT=1 python3 *", out)

    def test_fix_removes_every_reported_bypass_and_recheck_is_clean(self) -> None:
        # check and fix must agree on the same fixture: every curated allow
        # check reports is removed by fix; deny and seed-present keys survive.
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed(
            {"permission": {"bash": {"git status*": "allow", "awk *": "allow"}}}
        )
        self.write_live_opencode(
            {
                "permission": {
                    "bash": {
                        "git status*": "allow",
                        "awk *": "allow",  # seed-present: exempt
                        "DEVSTATUS_AGENT=1 python3 *": "allow",
                        "WORK_TRACKER_AGENT=1 python3 *": "allow",
                        "xargs *": "deny",  # not a bypass, must survive
                        "sed -n *": "ask",  # live-only ask, must survive
                        "rm -f *": "allow",  # ordinary live-only approval
                    }
                }
            }
        )
        out, _ = self.run_check()
        security = next(line for line in out.splitlines() if "SECURITY:" in line)
        self.assertIn("DEVSTATUS_AGENT=1 python3 *", security)
        self.assertIn("WORK_TRACKER_AGENT=1 python3 *", security)
        self.assertNotIn("xargs *", security)

        fix_out, _ = self.run_fix()
        for pat in ("DEVSTATUS_AGENT=1 python3 *", "WORK_TRACKER_AGENT=1 python3 *"):
            self.assertEqual(
                fix_out.count(f"-[{pat!r}]"), 1
            )
        bash = self.load_live_opencode()["permission"]["bash"]  # type: ignore[index]
        self.assertNotIn("DEVSTATUS_AGENT=1 python3 *", bash)
        self.assertNotIn("WORK_TRACKER_AGENT=1 python3 *", bash)
        self.assertEqual(bash["xargs *"], "deny")
        self.assertEqual(bash["sed -n *"], "ask")
        self.assertEqual(bash["awk *"], "allow")
        self.assertEqual(bash["rm -f *"], "allow")

        out2, _ = self.run_check()
        self.assertNotIn("SECURITY:", out2)

    def test_fix_with_missing_seed_permission_still_removes_reported_bypass(
        self,
    ) -> None:
        # check reports a curated allow against a seed with no permission
        # block; fix must still repair it rather than exiting with no-op.
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed({})
        self.write_live_opencode(
            {"permission": {"bash": {"uv *": "allow", "git status*": "allow"}}}
        )
        out, _ = self.run_check()
        self.assertIn("SECURITY:", out)
        self.assertIn("uv *", out)
        fix_out, _ = self.run_fix()
        self.assertIn("uv *", fix_out)
        bash = self.load_live_opencode()["permission"]["bash"]  # type: ignore[index]
        self.assertNotIn("uv *", bash)
        self.assertEqual(bash["git status*"], "allow")
        out2, _ = self.run_check()
        self.assertNotIn("SECURITY:", out2)

    def test_fix_unrelated_repair_does_not_materialize_empty_bash(self) -> None:
        # A seed with an empty bash map plus a non-bash repair must not add
        # a `bash: {}` key to live — nothing in bash was repaired.
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed(
            {"permission": {"bash": {}, "edit": "ask"}}
        )
        self.write_live_opencode({"permission": {"read": "allow"}})
        self.run_fix()
        perm = self.load_live_opencode()["permission"]  # type: ignore[index]
        self.assertEqual(perm["edit"], "ask")
        self.assertNotIn("bash", perm)

    def test_seed_present_curated_key_exempts_live_allow(self) -> None:
        # Exact-key seed presence exempts a curated pattern whatever the
        # seed's verdict — pre-existing diff-gating, documented here.
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed(
            {"permission": {"bash": {"xargs *": "deny"}}}
        )
        self.write_live_opencode(
            {"permission": {"bash": {"xargs *": "allow", "git status*": "allow"}}}
        )
        out, _ = self.run_check()
        self.assertNotIn("SECURITY:", out)
        fix_out, _ = self.run_fix()
        self.assertNotIn("-['xargs *']", fix_out)
        bash = self.load_live_opencode()["permission"]["bash"]  # type: ignore[index]
        self.assertEqual(bash["xargs *"], "allow")

    def test_fix_seed_ask_shadowed_by_stripped_broad_allow_lands_in_one_pass(
        self,
    ) -> None:
        # The seed asks a narrower key that overlaps the live broad allow.
        # Removing the broad allow before the overlap guard must let the ask
        # be added in the same pass (xargs * is already stripped by old fix,
        # so this isolates moving the strip earlier, not widening the list).
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed(
            {"permission": {"bash": {"xargs -0 *": "ask"}}}
        )
        self.write_live_opencode(
            {
                "permission": {
                    "bash": {
                        "git status*": "allow",
                        "rm -rf *": "deny",
                        "xargs *": "allow",
                    }
                }
            }
        )
        self.run_fix()
        bash = self.load_live_opencode()["permission"]["bash"]  # type: ignore[index]
        self.assertNotIn("xargs *", bash)
        self.assertEqual(bash["xargs -0 *"], "ask")
        keys = list(bash)
        self.assertLess(keys.index("xargs -0 *"), keys.index("rm -rf *"))

    def test_fix_strip_before_catch_all_keeps_added_allow_ahead_of_deny(
        self,
    ) -> None:
        # A stripped allow before "*" must not shift star_pos: the seed
        # allow belongs right after "*", before the surviving live deny.
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed({"permission": {"bash": {"ls *": "allow"}}})
        self.write_live_opencode(
            {
                "permission": {
                    "bash": {
                        "xargs *": "allow",
                        "*": "ask",
                        "rm -rf *": "deny",
                    }
                }
            }
        )
        self.run_fix()
        bash = self.load_live_opencode()["permission"]["bash"]  # type: ignore[index]
        self.assertNotIn("xargs *", bash)
        keys = list(bash)
        self.assertEqual(keys[0], "*")
        self.assertLess(keys.index("ls *"), keys.index("rm -rf *"))

    def test_fix_opencode_bash_flag_and_skip_differing_verdicts(self) -> None:
        # shared pattern with differing verdict → preserve live, report.
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed({"permission": {"bash": {"rm -f *": "ask"}}})
        self.write_live_opencode({"permission": {"bash": {"rm -f *": "allow"}}})
        out, _ = self.run_fix()
        repaired = self.load_live_opencode()
        # live verdict preserved
        self.assertEqual(repaired["permission"]["bash"]["rm -f *"], "allow")  # type: ignore[index]
        self.assertIn("verdict differs", out)

    def test_fix_opencode_external_directory_additive_union(self) -> None:
        seed_oc = {
            "permission": {
                "bash": {},
                "external_directory": {"~/Workspace/**": "allow"},
            }
        }
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed(seed_oc)
        self.write_live_opencode(
            {"permission": {"bash": {}, "external_directory": {"/tmp/**": "allow"}}}
        )
        self.run_fix()
        repaired = self.load_live_opencode()
        ed = repaired["permission"]["external_directory"]  # type: ignore[index]
        self.assertIn("/tmp/**", ed)  # live-only preserved
        self.assertIn("~/Workspace/**", ed)  # seed appended

    # ── cmd_fix refusal while a Claude Code session is active ───────────

    def test_fix_refuses_when_sessions_active(self) -> None:
        self.write_settings_seed({"permissions": {"allow": ["Bash(SEED)"]}})
        self.write_live_settings({"permissions": {"allow": ["Bash(BAD)"]}})
        with patch.object(ssdc, "_sessions_active", lambda: 1):
            out, code = self.run_fix()
        self.assertNotEqual(code, 0)
        self.assertIn("refusing to fix", out)
        # Live file unchanged
        live = self.load_live_settings()
        self.assertEqual(live["permissions"], {"allow": ["Bash(BAD)"]})

    def test_fix_runs_when_no_sessions_active(self) -> None:
        self.write_settings_seed({"permissions": {"allow": ["Bash(SEED)"]}})
        self.write_live_settings({"permissions": {"allow": ["Bash(BAD)"]}})
        with patch.object(ssdc, "_sessions_active", lambda: 0):
            _, code = self.run_fix()
        self.assertEqual(code, 0)
        live = self.load_live_settings()
        self.assertIn("Bash(SEED)", live["permissions"]["allow"])  # type: ignore[index]

    def test_fix_is_no_op_when_live_settings_missing(self) -> None:
        self.write_settings_seed({"permissions": {"allow": []}})
        out, code = self.run_fix()
        self.assertEqual(code, 0)
        self.assertNotIn("repaired", out)

    def test_fix_loudfails_on_unparseable_settings(self) -> None:
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_live_settings_raw("{ broken json")
        out, code = self.run_fix()
        self.assertNotEqual(code, 0)
        self.assertIn("cannot fix", out)

    # ── cmd_sync_to_seed: reverse direction (live -> seed) ──────────────

    def test_sync_hooks_wholesale_mirrored_live_to_seed(self) -> None:
        self.write_settings_seed({"permissions": {"allow": []}})
        live_hooks = {
            "SessionStart": [{"hooks": [{"type": "command", "command": "X"}]}]
        }
        self.write_live_settings({"permissions": {"allow": []}, "hooks": live_hooks})
        out, code = self.run_sync()
        self.assertEqual(code, 0)
        seed = self.load_settings_seed()
        self.assertEqual(seed["hooks"], live_hooks)
        self.assertIn("mirrored from live", out)
        backups = list(self.claude_dir.glob("settings.json.bak.*"))
        self.assertEqual(len(backups), 1)

    def test_sync_hooks_dropped_when_live_has_none(self) -> None:
        # A hook-less event key is normalized away (it means nothing), so the
        # stale value has to be a real group for the drop to be observable.
        self.write_settings_seed(
            {
                "permissions": {"allow": []},
                "hooks": {
                    "StaleDrift": [
                        {"hooks": [{"type": "command", "command": "python3 stale.py"}]}
                    ]
                },
            }
        )
        self.write_live_settings({"permissions": {"allow": []}})
        out, code = self.run_sync()
        self.assertEqual(code, 0)
        seed = self.load_settings_seed()
        self.assertNotIn("hooks", seed)
        self.assertIn("dropped from seed", out)

    def test_sync_is_no_op_when_hooks_already_match(self) -> None:
        shared_hooks = {
            "SessionStart": [{"hooks": [{"type": "command", "command": "python3 x.py"}]}]
        }
        self.write_settings_seed({"permissions": {"allow": []}, "hooks": shared_hooks})
        self.write_live_settings({"permissions": {"allow": []}, "hooks": shared_hooks})
        out, code = self.run_sync()
        self.assertEqual(out, "")
        self.assertEqual(code, 0)
        backups = list(self.claude_dir.glob("settings.json.bak.*"))
        self.assertEqual(len(backups), 0)

    def test_sync_settings_permissions_never_written_only_reported(self) -> None:
        self.write_settings_seed(
            {"permissions": {"allow": ["Bash(SEED)"]}, "hooks": {}}
        )
        self.write_live_settings(
            {
                "permissions": {"allow": ["Bash(SEED)", "Bash(LIVE_ONLY)"]},
                "hooks": {},
            }
        )
        out, code = self.run_sync()
        self.assertEqual(code, 0)
        seed = self.load_settings_seed()
        self.assertEqual(seed["permissions"]["allow"], ["Bash(SEED)"])  # type: ignore[index]
        self.assertIn("permissions live-only", out)
        self.assertIn("Bash(LIVE_ONLY)", out)
        backups = list(self.claude_dir.glob("settings.json.bak.*"))
        self.assertEqual(len(backups), 0)

    def test_sync_opencode_permission_bash_missing_key_reported(self) -> None:
        seed_oc = {"permission": {"bash": {"git status*": "allow"}}}
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed(seed_oc)
        self.write_live_opencode(
            {"permission": {"bash": {"git status*": "allow", "npm run*": "allow"}}}
        )
        out, code = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(self.load_opencode_seed(), seed_oc)
        self.assertIn("live-only", out)
        self.assertIn("npm run*", out)

    def test_sync_opencode_permission_bash_value_mismatch_reported(self) -> None:
        seed_oc = {"permission": {"bash": {"rm -f *": "ask"}}}
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed(seed_oc)
        self.write_live_opencode({"permission": {"bash": {"rm -f *": "allow"}}})
        out, code = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(self.load_opencode_seed(), seed_oc)
        self.assertIn("differs", out)
        self.assertIn("live=", out)
        self.assertIn("seed=", out)

    def test_sync_opencode_no_hooks_equivalent_written(self) -> None:
        seed_oc = {"$schema": "x"}
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_opencode_seed(seed_oc)
        self.write_live_opencode({"$schema": "y", "agent": "z"})
        _out, code = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(self.load_opencode_seed(), seed_oc)

    def test_sync_creates_backup_before_write(self) -> None:
        self.write_settings_seed({"permissions": {"allow": []}, "hooks": {}})
        self.write_live_settings(
            {
                "permissions": {"allow": []},
                "hooks": {
                    "X": [{"hooks": [{"type": "command", "command": "python3 live.py"}]}]
                },
            }
        )
        self.run_sync()
        backups = list(self.claude_dir.glob("settings.json.bak.*"))
        self.assertEqual(len(backups), 1)
        backup_content = json.loads(backups[0].read_text())
        self.assertEqual(backup_content["hooks"], {})

    def test_sync_silent_when_nothing_to_sync(self) -> None:
        self.write_settings_seed({"permissions": {"allow": ["Bash(X)"]}, "hooks": {}})
        self.write_live_settings({"permissions": {"allow": ["Bash(X)"]}, "hooks": {}})
        out, code = self.run_sync()
        self.assertEqual(out, "")
        self.assertEqual(code, 0)

    def test_sync_loudfails_on_unparseable_live_settings(self) -> None:
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_live_settings_raw("{ broken json")
        out, code = self.run_sync()
        self.assertNotEqual(code, 0)
        self.assertIn("cannot sync", out)

    def test_sync_loudfails_on_unparseable_seed(self) -> None:
        self.write_settings_seed_raw("{ broken json")
        self.write_live_settings({"permissions": {"allow": []}})
        out, code = self.run_sync()
        self.assertNotEqual(code, 0)
        self.assertIn("cannot sync", out)
        self.assertIn("seed", out)

    def test_sync_missing_seed_file_is_silent_noop(self) -> None:
        self.write_live_settings({"permissions": {"allow": []}})
        out, code = self.run_sync()
        self.assertEqual(out, "")
        self.assertEqual(code, 0)
        self.assertFalse((self.claude_dir / "settings.json").exists())

    def test_sync_missing_live_file_is_silent_noop(self) -> None:
        seed = {"permissions": {"allow": []}, "hooks": {}}
        self.write_settings_seed(seed)
        out, code = self.run_sync()
        self.assertEqual(out, "")
        self.assertEqual(code, 0)
        self.assertEqual(self.load_settings_seed(), seed)

    def test_sync_respects_repo_root_override(self) -> None:
        custom_root = Path(self.tmpdir) / "other-root"
        (custom_root / "claude").mkdir(parents=True)
        (custom_root / "claude" / "settings.json").write_text(
            json.dumps({"permissions": {"allow": []}})
        )
        live_hooks = {
            "X": [{"hooks": [{"type": "command", "command": "python3 live.py"}]}]
        }
        self.write_live_settings(
            {"permissions": {"allow": []}, "hooks": live_hooks}
        )
        _out, code = self.run_sync(root=custom_root)
        self.assertEqual(code, 0)
        seed_after = json.loads((custom_root / "claude" / "settings.json").read_text())
        self.assertEqual(seed_after["hooks"], live_hooks)
        self.assertFalse((self.claude_dir / "settings.json").exists())

    def test_sync_rejects_missing_repo_root(self) -> None:
        nonexistent_root = Path(self.tmpdir) / "does-not-exist"
        out, code = self.run_sync(root=nonexistent_root)
        self.assertEqual(code, 1)
        self.assertIn("does not exist", out)
        self.assertFalse(nonexistent_root.exists())

    def test_settings_seed_path_accepts_root_override(self) -> None:
        custom_root = Path(self.tmpdir) / "alt"
        (custom_root / "claude").mkdir(parents=True)
        self.assertEqual(
            ssdc.settings_seed_path(custom_root),
            custom_root / "claude" / "settings.json",
        )
        self.mark_work()
        self.assertEqual(
            ssdc.settings_seed_path(custom_root),
            custom_root / "claude" / "settings.work.json",
        )

    def test_opencode_seed_path_accepts_root_override(self) -> None:
        custom_root = Path(self.tmpdir) / "alt2"
        self.assertEqual(
            ssdc.opencode_seed_path(custom_root),
            custom_root / "opencode" / "opencode.jsonc",
        )
        self.mark_work()
        self.assertIsNone(ssdc.opencode_seed_path(custom_root))

    def test_main_dispatches_sync_to_seed_via_argparse(self) -> None:
        custom_root = Path(self.tmpdir) / "argparse-root"
        with patch.object(ssdc, "cmd_sync_to_seed") as mock_cmd:
            mock_cmd.return_value = 0
            ssdc.main(["sync-to-seed", "--repo-root", str(custom_root)])
        mock_cmd.assert_called_once_with(custom_root, quiet=False)

    def test_verbosity_flags_parse_after_every_leaf_subcommand(self) -> None:
        # A leaf added later without an entry here silently loses coverage.
        custom_root = Path(self.tmpdir) / "argparse-root-quiet"
        cases = {
            "check": (ssdc, "cmd_check", []),
            "fix": (ssdc, "cmd_fix", []),
            "sync-to-seed": (
                ssdc,
                "cmd_sync_to_seed",
                ["--repo-root", str(custom_root)],
            ),
            "push-vscode": (
                ssdc,
                "cmd_push_vscode",
                ["--repo-root", str(custom_root)],
            ),
        }
        for cmd, (module, target, extra) in cases.items():
            with patch.object(module, target) as mock_cmd:
                mock_cmd.return_value = 0
                ssdc.main([cmd, *extra, "-q"])
            self.assertEqual(mock_cmd.call_args.kwargs.get("quiet"), True)

    # ── vscode_drift ─────────────────────────────────────────────────────

    def test_vscode_drift_identical_content_is_no_drift(self) -> None:
        seed = Path(self.tmpdir) / "seed.json"
        live = Path(self.tmpdir) / "live.json"
        seed.write_text('{"a": 1}')
        live.write_text('{"a": 1}')
        self.assertEqual(ssdc.vscode_drift(seed, live), "")

    def test_vscode_drift_dict_key_diff(self) -> None:
        seed = Path(self.tmpdir) / "seed.json"
        live = Path(self.tmpdir) / "live.json"
        seed.write_text(json.dumps({"a": 1, "b": 2}))
        live.write_text(json.dumps({"a": 1, "b": 3}))
        self.assertEqual(ssdc.vscode_drift(seed, live), "b")

    def test_vscode_drift_list_length_diff(self) -> None:
        seed = Path(self.tmpdir) / "seed.json"
        live = Path(self.tmpdir) / "live.json"
        seed.write_text(json.dumps([{"key": "a"}]))
        live.write_text(json.dumps([{"key": "a"}, {"key": "b"}]))
        self.assertEqual(ssdc.vscode_drift(seed, live), "2 bindings live vs 1 in seed")

    def test_vscode_drift_list_same_length_content_differs(self) -> None:
        seed = Path(self.tmpdir) / "seed.json"
        live = Path(self.tmpdir) / "live.json"
        seed.write_text(json.dumps([{"key": "a"}]))
        live.write_text(json.dumps([{"key": "b"}]))
        self.assertEqual(
            ssdc.vscode_drift(seed, live), "binding definitions differ (1 bindings)"
        )

    def test_vscode_drift_jsonc_comment_still_reports_generic_fallback(self) -> None:
        """A live file with `//` comments fails to parse as JSON, but the
        raw-text compare must still catch the drift rather than silently
        returning "" just because the parse step failed."""
        seed = Path(self.tmpdir) / "seed.json"
        live = Path(self.tmpdir) / "live.json"
        seed.write_text(json.dumps({"a": 1}))
        live.write_text('// a comment\n{"a": 1, "b": 2}')
        self.assertEqual(
            ssdc.vscode_drift(seed, live), "content differs from the repo copy"
        )

    def test_vscode_drift_missing_file_is_nothing_to_compare(self) -> None:
        seed = Path(self.tmpdir) / "seed.json"
        live = Path(self.tmpdir) / "live.json"
        seed.write_text('{"a": 1}')
        self.assertEqual(ssdc.vscode_drift(seed, live), "")

    def test_vscode_drift_delegates_to_describe_vscode_drift(self) -> None:
        """Regression: vscode_drift must delegate to settings_seed's
        describe_vscode_drift rather than reimplement the text-first,
        parse-to-enrich logic locally (the silent-re-divergence hazard)."""
        seed = Path(self.tmpdir) / "seed.json"
        live = Path(self.tmpdir) / "live.json"
        seed.write_text('{"a": 1}')
        live.write_text('{"a": 2}')
        with patch.object(
            ssdc, "describe_vscode_drift", return_value="SHARED-HELPER"
        ) as mock_describe:
            result = ssdc.vscode_drift(seed, live)
        self.assertEqual(mock_describe.call_count, 1)
        self.assertEqual(mock_describe.call_args.args, (seed, live))
        self.assertEqual(result, "SHARED-HELPER")

    # ── vscode_seed_path ─────────────────────────────────────────────────

    def test_vscode_seed_path_no_profile_split(self) -> None:
        self.assertEqual(
            ssdc.vscode_seed_path("settings.json"),
            self.repo_root / "vscode" / "settings.json",
        )
        self.mark_work()
        self.assertEqual(
            ssdc.vscode_seed_path("settings.json"),
            self.repo_root / "vscode" / "settings.json",
        )

    def test_vscode_seed_path_accepts_root_override(self) -> None:
        custom_root = Path(self.tmpdir) / "alt3"
        self.assertEqual(
            ssdc.vscode_seed_path("keybindings.json", custom_root),
            custom_root / "vscode" / "keybindings.json",
        )

    # ── cmd_check: VS Code block ─────────────────────────────────────────

    def test_check_vscode_silent_when_user_dir_none(self) -> None:
        self.write_vscode_seed("settings.json", '{"a": 1}')
        self.write_live_vscode("settings.json", '{"a": 2}')
        with patch.object(ssdc, "_vscode_wsl_user_dir", lambda: None):
            out, code = self.run_check()
        self.assertEqual(out, "")
        self.assertEqual(code, 0)

    def test_check_vscode_silent_when_no_drift(self) -> None:
        self.write_vscode_seed("settings.json", '{"a": 1}\n')
        self.write_live_vscode("settings.json", '{"a": 1}\n')
        with patch.object(ssdc, "_vscode_wsl_user_dir", lambda: self.vscode_user_dir()):
            out, code = self.run_check()
        self.assertEqual(out, "")
        self.assertEqual(code, 0)

    def test_check_vscode_reports_drift_with_direction_neutral_wording(self) -> None:
        """`check` can't know which side of a whole-file VS Code diff is
        "correct", so it must name both directions (push-vscode and
        sync-to-seed) rather than recommending one by default — and must
        never recommend `fix`, which doesn't cover VS Code at all."""
        self.write_vscode_seed("settings.json", '{"a": 1}')
        self.write_live_vscode("settings.json", '{"a": 2}')
        with patch.object(ssdc, "_vscode_wsl_user_dir", lambda: self.vscode_user_dir()):
            out, code = self.run_check()
        self.assertIn("settings.json", out)
        self.assertIn("push-vscode", out)
        self.assertIn("sync-to-seed", out)
        self.assertNotRegex(out, r"run `[^`]*\bfix`")
        self.assertEqual(code, 1)

    # ── cmd_sync_to_seed: VS Code block ──────────────────────────────────

    def test_sync_vscode_writes_seed_from_live_with_backup(self) -> None:
        self.write_vscode_seed("settings.json", '{"a": 1}\n')
        self.write_live_vscode("settings.json", '{"a": 2}\n')
        with patch.object(ssdc, "_vscode_wsl_user_dir", lambda: self.vscode_user_dir()):
            out, code = self.run_sync()
        self.assertEqual(code, 0)
        self.assertIn("synced", out)
        self.assertEqual(
            (self.repo_root / "vscode" / "settings.json").read_text(), '{"a": 2}\n'
        )
        backups = list((self.repo_root / "vscode").glob("settings.json.bak.*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), '{"a": 1}\n')

    def test_sync_vscode_jsonc_comments_succeed_where_json_parse_would_fail(
        self,
    ) -> None:
        self.write_vscode_seed("settings.json", '{"a": 1}\n')
        live_text = '// user comment\n{"a": 1, "b": 2}\n'
        self.write_live_vscode("settings.json", live_text)
        with patch.object(ssdc, "_vscode_wsl_user_dir", lambda: self.vscode_user_dir()):
            _out, code = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(
            (self.repo_root / "vscode" / "settings.json").read_text(), live_text
        )

    def test_sync_vscode_noop_when_user_dir_none(self) -> None:
        self.write_vscode_seed("settings.json", '{"a": 1}\n')
        with patch.object(ssdc, "_vscode_wsl_user_dir", lambda: None):
            out, code = self.run_sync()
        self.assertEqual(out, "")
        self.assertEqual(code, 0)
        self.assertEqual(
            (self.repo_root / "vscode" / "settings.json").read_text(), '{"a": 1}\n'
        )

    def test_sync_vscode_noop_when_live_missing(self) -> None:
        self.write_vscode_seed("settings.json", '{"a": 1}\n')
        with patch.object(ssdc, "_vscode_wsl_user_dir", lambda: self.vscode_user_dir()):
            out, code = self.run_sync()
        self.assertEqual(out, "")
        self.assertEqual(code, 0)
        self.assertEqual(
            (self.repo_root / "vscode" / "settings.json").read_text(), '{"a": 1}\n'
        )

    def test_sync_vscode_respects_repo_root_override(self) -> None:
        custom_root = Path(self.tmpdir) / "vscode-alt-root"
        (custom_root / "vscode").mkdir(parents=True)
        (custom_root / "vscode" / "settings.json").write_text('{"a": 1}\n')
        self.write_live_vscode("settings.json", '{"a": 2}\n')
        with patch.object(ssdc, "_vscode_wsl_user_dir", lambda: self.vscode_user_dir()):
            _out, code = self.run_sync(root=custom_root)
        self.assertEqual(code, 0)
        self.assertEqual(
            (custom_root / "vscode" / "settings.json").read_text(), '{"a": 2}\n'
        )
        self.assertFalse((self.repo_root / "vscode" / "settings.json").exists())

    # ── autoMode cosmetic key ────────────────────────────────────────────

    def test_autoMode_is_cosmetic_not_reported_as_drift(self) -> None:
        self.write_settings_seed({"permissions": {"allow": []}, "autoMode": "on"})
        self.write_live_settings({"permissions": {"allow": []}, "autoMode": "off"})
        out, code = self.run_check()
        self.assertEqual(out, "")
        self.assertEqual(code, 0)

    # ── _vscode_process_running ─────────────────────────────────────────

    def test_vscode_process_running_true_on_match(self) -> None:
        # Non-English sample string confirms the regex matches the image
        # name directly, not the (per-locale) "no tasks found" phrasing a
        # substring check would have relied on.
        stdout = (
            "イメージ名                       PID セッション名\n"
            "========================= ======== ================\n"
            "Code.exe                     1234 Console\n"
        )
        with patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=0, stdout=stdout, stderr=""
            ),
        ):
            self.assertTrue(ssdc._vscode_process_running())

    def test_vscode_process_running_false_on_no_match(self) -> None:
        stdout = "INFO: No tasks are running which match the specified criteria.\n"
        with patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=0, stdout=stdout, stderr=""
            ),
        ):
            self.assertFalse(ssdc._vscode_process_running())

    def test_vscode_process_running_none_on_timeout(self) -> None:
        with patch(
            "subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="tasklist.exe", timeout=5),
        ):
            self.assertIsNone(ssdc._vscode_process_running())

    def test_vscode_process_running_none_when_tasklist_missing(self) -> None:
        with patch("subprocess.run", side_effect=FileNotFoundError()):
            self.assertIsNone(ssdc._vscode_process_running())

    # ── _push_vscode_to_live ────────────────────────────────────────────

    def test_push_vscode_to_live_identical_returns_none(self) -> None:
        seed = Path(self.tmpdir) / "seed.json"
        live = Path(self.tmpdir) / "live.json"
        seed.write_text('{"a": 1}\n')
        live.write_text('{"a": 1}\n')
        self.assertIsNone(ssdc._push_vscode_to_live(seed, live))

    def test_push_vscode_to_live_differing_returns_diff(self) -> None:
        seed = Path(self.tmpdir) / "seed.json"
        live = Path(self.tmpdir) / "live.json"
        seed.write_text('{"a": 2}\n')
        live.write_text('{"a": 1}\n')
        result = ssdc._push_vscode_to_live(seed, live)
        self.assertIsNotNone(result)
        live_exists, diff = result  # type: ignore[misc]
        self.assertTrue(live_exists)
        self.assertIn('"a": 1', diff)
        self.assertIn('"a": 2', diff)

    def test_push_vscode_to_live_missing_live_shows_creation_no_bak_implied(
        self,
    ) -> None:
        seed = Path(self.tmpdir) / "seed.json"
        live = Path(self.tmpdir) / "live-missing.json"
        seed.write_text('{"a": 1}\n')
        result = ssdc._push_vscode_to_live(seed, live)
        self.assertIsNotNone(result)
        live_exists, diff = result  # type: ignore[misc]
        self.assertFalse(live_exists)
        self.assertIn('"a": 1', diff)

    # ── cmd_push_vscode ──────────────────────────────────────────────────

    def test_push_vscode_wsl_dir_none_is_explicit_error_not_silent(self) -> None:
        with patch.object(ssdc, "_vscode_wsl_user_dir", lambda: None):
            out, code = self.run_push_vscode()
        self.assertEqual(code, 1)
        self.assertIn("WSL", out)

    def test_push_vscode_both_identical_is_noop_no_process_check_no_prompt(
        self,
    ) -> None:
        self.write_vscode_seed("settings.json", '{"a": 1}\n')
        self.write_live_vscode("settings.json", '{"a": 1}\n')
        self.write_vscode_seed("keybindings.json", "[]\n")
        self.write_live_vscode("keybindings.json", "[]\n")
        with (
            patch.object(ssdc, "_vscode_wsl_user_dir", lambda: self.vscode_user_dir()),
            patch.object(ssdc, "_vscode_process_running") as mock_proc,
            patch("builtins.input") as mock_input,
        ):
            out, code = self.run_push_vscode()
        self.assertEqual(code, 0)
        self.assertIn("nothing to push", out)
        mock_proc.assert_not_called()
        mock_input.assert_not_called()

    def test_push_vscode_confirmed_and_process_not_running_writes_with_backup(
        self,
    ) -> None:
        self.write_vscode_seed("settings.json", '{"a": 2}\n')
        self.write_live_vscode("settings.json", '{"a": 1}\n')
        self.write_vscode_seed("keybindings.json", "[]\n")
        self.write_live_vscode("keybindings.json", "[]\n")
        with (
            patch.object(ssdc, "_vscode_wsl_user_dir", lambda: self.vscode_user_dir()),
            patch.object(ssdc, "_vscode_process_running", lambda: False),
            patch("builtins.input", return_value="y"),
            patch("sys.stdin.isatty", return_value=True),
        ):
            out, code = self.run_push_vscode()
        self.assertEqual(code, 0)
        live_text = (self.vscode_user_dir() / "settings.json").read_text()
        self.assertEqual(live_text, '{"a": 2}\n')
        backups = list(self.vscode_user_dir().glob("settings.json.bak.*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), '{"a": 1}\n')

        # second run is a no-op — seed and live now match
        with (
            patch.object(ssdc, "_vscode_wsl_user_dir", lambda: self.vscode_user_dir()),
            patch.object(ssdc, "_vscode_process_running") as mock_proc,
            patch("builtins.input") as mock_input,
        ):
            out2, code2 = self.run_push_vscode()
        self.assertEqual(code2, 0)
        self.assertIn("nothing to push", out2)
        mock_proc.assert_not_called()
        mock_input.assert_not_called()

    def test_push_vscode_process_running_refuses_writes_neither_file(self) -> None:
        self.write_vscode_seed("settings.json", '{"a": 2}\n')
        self.write_live_vscode("settings.json", '{"a": 1}\n')
        self.write_vscode_seed("keybindings.json", '[{"key": "new"}]\n')
        self.write_live_vscode("keybindings.json", '[{"key": "old"}]\n')
        with (
            patch.object(ssdc, "_vscode_wsl_user_dir", lambda: self.vscode_user_dir()),
            patch.object(ssdc, "_vscode_process_running", lambda: True),
            patch("builtins.input", return_value="y"),
            patch("sys.stdin.isatty", return_value=True),
        ):
            out, code = self.run_push_vscode()
        self.assertEqual(code, 1)
        self.assertIn("close it first", out)
        # neither file written — confirms no-partial-write property
        self.assertEqual(
            (self.vscode_user_dir() / "settings.json").read_text(), '{"a": 1}\n'
        )
        self.assertEqual(
            (self.vscode_user_dir() / "keybindings.json").read_text(),
            '[{"key": "old"}]\n',
        )
        self.assertEqual(
            list(self.vscode_user_dir().glob("*.bak.*")),
            [],
        )

    def test_push_vscode_process_running_unknown_refuses_writes_neither_file(
        self,
    ) -> None:
        # Tightened behavior: an undetermined process check (None) now
        # refuses the push too, not just a confirmed-running (True) check —
        # unlike the old collapsed-bool contract, where a timeout/missing
        # tasklist.exe silently permitted the write.
        self.write_vscode_seed("settings.json", '{"a": 2}\n')
        self.write_live_vscode("settings.json", '{"a": 1}\n')
        self.write_vscode_seed("keybindings.json", "[]\n")
        self.write_live_vscode("keybindings.json", "[]\n")
        with (
            patch.object(ssdc, "_vscode_wsl_user_dir", lambda: self.vscode_user_dir()),
            patch.object(ssdc, "_vscode_process_running", lambda: None),
            patch("builtins.input", return_value="y"),
            patch("sys.stdin.isatty", return_value=True),
        ):
            out, code = self.run_push_vscode()
        self.assertEqual(code, 1)
        self.assertIn("close it first", out)
        self.assertEqual(
            (self.vscode_user_dir() / "settings.json").read_text(), '{"a": 1}\n'
        )

    def test_push_vscode_noninteractive_stdin_without_yes_aborts_nothing_written(
        self,
    ) -> None:
        self.write_vscode_seed("settings.json", '{"a": 2}\n')
        self.write_live_vscode("settings.json", '{"a": 1}\n')
        self.write_vscode_seed("keybindings.json", "[]\n")
        self.write_live_vscode("keybindings.json", "[]\n")
        with (
            patch.object(ssdc, "_vscode_wsl_user_dir", lambda: self.vscode_user_dir()),
            patch("sys.stdin.isatty", return_value=False),
        ):
            out, code = self.run_push_vscode()
        self.assertEqual(code, 1)
        self.assertIn("stdin is not interactive", out)
        self.assertEqual(
            (self.vscode_user_dir() / "settings.json").read_text(), '{"a": 1}\n'
        )

    def test_push_vscode_noninteractive_stdin_with_yes_proceeds_without_prompt(
        self,
    ) -> None:
        self.write_vscode_seed("settings.json", '{"a": 2}\n')
        self.write_live_vscode("settings.json", '{"a": 1}\n')
        self.write_vscode_seed("keybindings.json", "[]\n")
        self.write_live_vscode("keybindings.json", "[]\n")
        with (
            patch.object(ssdc, "_vscode_wsl_user_dir", lambda: self.vscode_user_dir()),
            patch.object(ssdc, "_vscode_process_running", lambda: False),
            patch("sys.stdin.isatty", return_value=False),
            patch("builtins.input") as mock_input,
        ):
            out, code = self.run_push_vscode(yes=True)
        self.assertEqual(code, 0)
        mock_input.assert_not_called()
        self.assertEqual(
            (self.vscode_user_dir() / "settings.json").read_text(), '{"a": 2}\n'
        )

    # ── committed seed key coverage (class guard) ───────────────────────

    def _assert_seed_key_coverage(
        self,
        *,
        real_seed_path: Path,
        expected_cosmetic: frozenset[str],
        expected_noncosmetic: frozenset[str],
        write_seed: Callable[[dict[str, object]], None],
        write_live: Callable[[dict[str, object]], None],
        check_stale: bool = True,
    ) -> None:
        real_seed = json.loads(real_seed_path.read_text())

        # The two expected sets must be disjoint — otherwise a key in both
        # would only ever exercise the cosmetic branch below, silently
        # skipping its non-cosmetic assertion.
        overlap = expected_cosmetic & expected_noncosmetic
        self.assertEqual(
            overlap,
            set(),
            f"key(s) {overlap!r} listed as both cosmetic and non-cosmetic in "
            "the EXPECTED_* sets",
        )
        _assert_no_key_name_collisions(expected_cosmetic | expected_noncosmetic)

        # Exhaustiveness: every committed key must be in exactly one
        # expected set. check_stale additionally requires every expected
        # key to still exist in the file — skip it for a file that's an
        # intentional subset of a larger expected-key universe (e.g.
        # settings.work.json vs. settings.json).
        committed_keys = set(real_seed.keys())
        expected_keys = expected_cosmetic | expected_noncosmetic
        unclassified = committed_keys - expected_keys
        self.assertEqual(
            unclassified,
            set(),
            f"seed key(s) {unclassified!r} in {real_seed_path} have no test "
            "classification — add to EXPECTED_*_COSMETIC or "
            "EXPECTED_*_NONCOSMETIC and confirm the intended drift behavior",
        )
        if check_stale:
            stale = expected_keys - committed_keys
            self.assertEqual(
                stale,
                set(),
                f"expected key(s) {stale!r} no longer exist in "
                f"{real_seed_path} — remove from the EXPECTED_* set",
            )

        # Behavioral: for each key, drift it and check the checker's
        # actual runtime output against the test's own expectation.
        for key in sorted(committed_keys):
            with self.subTest(key=key):
                live = dict(real_seed)
                live[key] = _drift_perturb(real_seed[key])
                write_seed(dict(real_seed))
                write_live(live)
                out, _code = self.run_check()
                if key in expected_cosmetic:
                    self.assertNotIn(
                        key, out, f"{key} expected cosmetic (silent) but was reported"
                    )
                else:
                    self.assertIn(key, out, f"{key} expected reported but was silent")

    def test_every_settings_seed_key_has_explicit_drift_coverage(self) -> None:
        self._assert_seed_key_coverage(
            real_seed_path=REPO_ROOT / "claude" / "settings.json",
            expected_cosmetic=EXPECTED_SETTINGS_COSMETIC,
            expected_noncosmetic=EXPECTED_SETTINGS_NONCOSMETIC,
            write_seed=self.write_settings_seed,
            write_live=self.write_live_settings,
        )

    def test_every_settings_work_seed_key_has_explicit_drift_coverage(self) -> None:
        self.mark_work()
        self._assert_seed_key_coverage(
            real_seed_path=REPO_ROOT / "claude" / "settings.work.json",
            expected_cosmetic=EXPECTED_SETTINGS_COSMETIC,
            expected_noncosmetic=EXPECTED_SETTINGS_NONCOSMETIC,
            write_seed=lambda body: self.write_settings_seed(
                body, name="settings.work.json"
            ),
            write_live=self.write_live_settings,
            check_stale=False,  # settings.work.json is an intentional subset
        )

    def test_every_opencode_seed_key_has_explicit_drift_coverage(self) -> None:
        self._assert_seed_key_coverage(
            real_seed_path=REPO_ROOT / "opencode" / "opencode.jsonc",
            expected_cosmetic=EXPECTED_OPENCODE_COSMETIC,
            expected_noncosmetic=EXPECTED_OPENCODE_NONCOSMETIC,
            write_seed=self.write_opencode_seed,
            write_live=self.write_live_opencode,
        )


    # ── herdr owns its hook wiring ─────────────────────────────────────

    HERDR_COMMAND = "bash ~/.claude/hooks/herdr-agent-state.sh session"
    TOOLKIT_GROUP = {
        "hooks": [
            {
                "type": "command",
                "command": "python3 ~/.agent-toolkit/scripts/sessionstart_checks.py",
            }
        ]
    }

    def install_herdr_script(self, relative: str = ".claude/hooks/herdr-agent-state.sh") -> None:
        script = self.home / relative
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("# installed by herdr\n# HERDR_INTEGRATION_ID=claude\n")

    def herdr_group(self, command: str | None = None) -> dict[str, object]:
        return {
            "matcher": "^(startup|resume)$",
            "hooks": [
                {
                    "type": "command",
                    "command": command or self.HERDR_COMMAND,
                    "timeout": 10,
                }
            ],
        }

    def test_check_silent_on_a_herdr_managed_hook_group(self) -> None:
        self.install_herdr_script()
        self.write_settings_seed(
            {"permissions": {"allow": []}, "hooks": {"SessionStart": [self.TOOLKIT_GROUP]}}
        )
        self.write_live_settings(
            {
                "permissions": {"allow": []},
                "hooks": {"SessionStart": [self.TOOLKIT_GROUP, self.herdr_group()]},
            }
        )
        out, code = self.run_check()
        self.assertEqual((out, code), ("", 0))

    def test_check_still_reports_a_changed_toolkit_hook(self) -> None:
        """Positive control for the filter above: it must not excuse everything."""
        self.install_herdr_script()
        moved = {
            "hooks": [
                {
                    "type": "command",
                    "command": "python3 ~/.agent-toolkit/scripts/other.py",
                }
            ]
        }
        self.write_settings_seed(
            {"permissions": {"allow": []}, "hooks": {"SessionStart": [self.TOOLKIT_GROUP]}}
        )
        self.write_live_settings(
            {
                "permissions": {"allow": []},
                "hooks": {"SessionStart": [moved, self.herdr_group()]},
            }
        )
        out, code = self.run_check()
        self.assertIn("hooks", out)
        self.assertEqual(code, 1)

    def test_check_ignores_the_retired_toolkit_herdr_command(self) -> None:
        """It runs a herdr script, so it is herdr's wiring, not drift.

        The one-time install migration removes the duplicate; the checks must
        not keep alarming about it in the meantime.
        """
        self.install_herdr_script()
        self.write_settings_seed(
            {"permissions": {"allow": []}, "hooks": {"SessionStart": [self.TOOLKIT_GROUP]}}
        )
        self.write_live_settings(
            {
                "permissions": {"allow": []},
                "hooks": {
                    "SessionStart": [
                        self.TOOLKIT_GROUP,
                        self.herdr_group(harness_spec.RETIRED_HOOK_COMMANDS[0]),
                    ]
                },
            }
        )
        out, code = self.run_check()
        self.assertEqual((out, code), ("", 0))


    def test_fix_keeps_every_herdr_script_entry_and_restores_ours(self) -> None:
        """fix repairs the toolkit's hooks and carries herdr's wiring over."""
        self.install_herdr_script()
        seed_hooks = {"SessionStart": [self.TOOLKIT_GROUP]}
        self.write_settings_seed({"permissions": {"allow": []}, "hooks": seed_hooks})
        live_herdr = self.herdr_group()
        legacy = self.herdr_group(harness_spec.RETIRED_HOOK_COMMANDS[0])
        self.write_live_settings(
            {
                "permissions": {"allow": []},
                "hooks": {
                    "SessionStart": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "python3 stale-but-ours.py",
                                }
                            ]
                        },
                        legacy,
                        live_herdr,
                    ]
                },
            }
        )
        out, code = self.run_fix()
        self.assertEqual(code, 0)
        live = self.load_live_settings()
        self.assertEqual(
            live["hooks"], {"SessionStart": [seed_hooks["SessionStart"][0], legacy, live_herdr]}
        )
        self.assertNotIn("REFUSING", out)

    def test_fix_never_empties_live_hooks_when_the_seed_has_none(self) -> None:
        self.install_herdr_script()
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_live_settings(
            {
                "permissions": {"allow": []},
                "hooks": {"SessionStart": [self.herdr_group()]},
            }
        )
        self.run_fix()
        live = self.load_live_settings()
        self.assertEqual(live["hooks"], {"SessionStart": [self.herdr_group()]})

    def test_sync_never_mirrors_herdr_or_retired_entries_into_the_seed(self) -> None:
        self.install_herdr_script()
        seed_hooks = {"SessionStart": [self.TOOLKIT_GROUP]}
        self.write_settings_seed({"permissions": {"allow": []}, "hooks": seed_hooks})
        self.write_live_settings(
            {
                "permissions": {"allow": []},
                "hooks": {
                    "SessionStart": [
                        self.TOOLKIT_GROUP,
                        self.herdr_group(),
                        self.herdr_group(harness_spec.RETIRED_HOOK_COMMANDS[0]),
                    ]
                },
            }
        )
        code = self.run_sync()[1]
        self.assertEqual(code, 0)
        self.assertEqual(self.load_settings_seed()["hooks"], seed_hooks)

    def test_check_silent_on_a_herdr_block_in_agy_hooks(self) -> None:
        script = self.home / ".gemini" / "config" / "hooks" / "herdr-agent-state.sh"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("# installed by herdr\n# HERDR_INTEGRATION_ID=antigravity-cli\n")
        seed = {
            "notify-on-stop": {
                "Stop": [
                    {
                        "command": "python3 ~/.agent-toolkit/scripts/notify.py",
                        "type": "command",
                    }
                ]
            }
        }
        agy_seed_dir = self.repo_root / "agy"
        agy_seed_dir.mkdir(parents=True, exist_ok=True)
        (agy_seed_dir / "hooks.json").write_text(json.dumps(seed, indent=2) + "\n")
        live = dict(seed)
        live["herdr"] = {
            "PreInvocation": [
                {
                    "command": "bash ~/.gemini/config/hooks/herdr-agent-state.sh session",
                    "type": "command",
                }
            ]
        }
        self.write_live_agy_hooks(live)
        out, code = self.run_check()
        self.assertEqual((out, code), ("", 0))

        # Positive control: a real toolkit block change is still reported.
        live["notify-on-stop"]["Stop"][0]["command"] = "python3 something-else.py"
        self.write_live_agy_hooks(live)
        out, code = self.run_check()
        self.assertIn("agy hooks.json drifted", out)
        self.assertIn("antigravity-cli", out)
        self.assertEqual(code, 1)

    def write_live_agy_hooks(self, body: dict[str, object]) -> None:
        config_dir = self.home / ".gemini" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "hooks.json").write_text(json.dumps(body, indent=2) + "\n")



    def test_fix_does_not_rewrite_live_when_neither_side_has_hooks(self) -> None:
        self.write_settings_seed({"permissions": {"allow": []}})
        self.write_live_settings({"permissions": {"allow": []}})
        out, code = self.run_fix()
        self.assertEqual(code, 0)
        self.assertNotIn("hooks cleared", out)
        self.assertEqual(list(self.claude_dir.glob("settings.json.bak.*")), [])


class SettingsSeedDriftCheckDefaultRootTestCase(unittest.TestCase):
    def test_repo_root_default_derives_from_script_location_not_home(self) -> None:
        # Regression: REPO_ROOT used to be hardcoded to a fixed
        # home-anchored checkout path, which breaks the moment the checkout
        # has any other name (e.g. a worktree, or the `~/.` rename a
        # GitHub-blocked work machine's zip-based transfer workflow
        # produces). It must be derived from the script's own location
        # instead, same convention install.py already uses.
        self.assertEqual(ssdc.REPO_ROOT, REPO_ROOT)


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
