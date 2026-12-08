#!/usr/bin/env python3
"""Herdr owns its own agent-integration hook wiring — the toolkit does not.

Two properties are asserted here:

* the structural recognition the drift checks and the seed writers share
  (``settings_seed.is_herdr_entry`` / ``filter_hook_entries`` /
  ``preserve_herdr_entries``), and
* the repo-level invariants that make herdr's installer the only writer of
  those entries: no toolkit seed references a herdr-owned script, and agy's
  hooks config is no longer a symlink into the checkout.
"""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "agent-scripts"))

import harness_spec  # noqa: E402
import settings_seed  # noqa: E402

HERDR_CLAUDE = "~/.claude/hooks/herdr-agent-state.sh"
TOOLKIT_ENTRY = {
    "type": "command",
    "command": "python3 ~/.agent-toolkit/scripts/sessionstart_checks.py",
}


def _herdr_entry() -> dict[str, object]:
    return {"type": "command", "command": f"bash {HERDR_CLAUDE} session"}


# ── structural recognition ───────────────────────────────────────────────────


def test_recognises_herdrs_own_installed_script_path(tmp_path: Path) -> None:
    # Both spellings count: the absolute path herdr writes, and the
    # `~`-relative one this toolkit used to seed.
    assert settings_seed.is_herdr_entry(
        {"command": f"bash '{tmp_path / HERDR_CLAUDE[2:]}' session"}, home=tmp_path
    )
    assert settings_seed.is_herdr_entry(
        {"bash": harness_spec.RETIRED_HOOK_COMMANDS[0]}, home=tmp_path
    )


def test_a_toolkit_command_is_not_herdr_managed(tmp_path: Path) -> None:
    assert not settings_seed.is_herdr_entry(
        {"command": "python3 ~/.agent-toolkit/scripts/guard_rails.py"},
        home=tmp_path,
    )
    assert not settings_seed.is_herdr_entry({"matcher": "*"}, home=tmp_path)


# ── strip / merge ────────────────────────────────────────────────────────────


def _sessionstart(*groups: dict[str, object]) -> dict[str, object]:
    return {"hooks": {"SessionStart": list(groups)}}


def test_strip_removes_only_the_herdr_group(tmp_path: Path) -> None:
    seed = _sessionstart({"hooks": [TOOLKIT_ENTRY]})
    live = _sessionstart(
        {"hooks": [TOOLKIT_ENTRY]}, {"matcher": "^(startup|resume)$", "hooks": [_herdr_entry()]}
    )
    assert settings_seed.filter_hook_entries(
        live, layout="settings", home=tmp_path
    ) == settings_seed.filter_hook_entries(seed, layout="settings", home=tmp_path)
    # Positive control: a real toolkit change is still visible.
    changed = _sessionstart(
        {"hooks": [{"type": "command", "command": "python3 other.py"}]},
        {"matcher": "^(startup|resume)$", "hooks": [_herdr_entry()]},
    )
    assert settings_seed.filter_hook_entries(
        changed, layout="settings", home=tmp_path
    ) != settings_seed.filter_hook_entries(seed, layout="settings", home=tmp_path)



def test_strip_splits_a_mixed_group_instead_of_keeping_it(tmp_path: Path) -> None:
    """A group holding both a toolkit and a herdr entry loses only the herdr one.

    The kept side is what adopt and sync-to-seed write into the tracked seed,
    so leaving the herdr entry in a mixed group would re-seed herdr's wiring.
    """
    live = _sessionstart({"matcher": "*", "hooks": [TOOLKIT_ENTRY, _herdr_entry()]})
    assert settings_seed.filter_hook_entries(
        live, layout="settings", home=tmp_path
    ) == _sessionstart({"matcher": "*", "hooks": [TOOLKIT_ENTRY]})


def test_strip_handles_the_agy_layout_and_both_group_shapes(tmp_path: Path) -> None:
    document = {
        "herdr": {
            "PreInvocation": [
                {
                    "command": "bash ~/.gemini/config/hooks/herdr-agent-state.sh session",
                    "type": "command",
                }
            ]
        },
        "notify-on-stop": {
            "Stop": [{"command": "python3 ~/.agent-toolkit/scripts/notify.py"}]
        },
        "worktree-guard": {
            "PreToolUse": [
                {
                    "matcher": "run_command",
                    "hooks": [
                        {"command": "python3 ~/.agent-toolkit/scripts/guard_rails.py"}
                    ],
                }
            ]
        },
    }
    stripped = settings_seed.filter_hook_entries(
        document, layout="agy", home=tmp_path
    )
    assert set(stripped) == {"notify-on-stop", "worktree-guard"}


def test_strip_leaves_a_malformed_container_alone(tmp_path: Path) -> None:
    document = {"hooks": "not-a-dict"}
    assert (
        settings_seed.filter_hook_entries(document, layout="settings", home=tmp_path)
        == document
    )


def test_merge_restores_a_live_herdr_group_with_its_matcher(tmp_path: Path) -> None:
    seed = _sessionstart({"hooks": [TOOLKIT_ENTRY]})
    live = _sessionstart(
        {"matcher": "^(startup|resume)$", "hooks": [_herdr_entry()]},
        {"hooks": [TOOLKIT_ENTRY]},
    )
    merged = json.loads(
        settings_seed.preserve_herdr_entries(
            json.dumps(seed), json.dumps(live), layout="settings", home=tmp_path
        )
    )
    groups = merged["hooks"]["SessionStart"]
    assert groups == [{"hooks": [TOOLKIT_ENTRY]}, {"matcher": "^(startup|resume)$", "hooks": [_herdr_entry()]}]


def test_merge_keeps_a_mixed_groups_herdr_entry(tmp_path: Path) -> None:
    """A group holding both a toolkit and a herdr entry keeps the herdr one."""
    seed = _sessionstart({"hooks": [TOOLKIT_ENTRY]})
    live = _sessionstart({"matcher": "*", "hooks": [TOOLKIT_ENTRY, _herdr_entry()]})
    merged = json.loads(
        settings_seed.preserve_herdr_entries(
            json.dumps(seed), json.dumps(live), layout="settings", home=tmp_path
        )
    )
    assert merged["hooks"]["SessionStart"] == [
        {"hooks": [TOOLKIT_ENTRY]},
        {"matcher": "*", "hooks": [_herdr_entry()]},
    ]


def test_merge_refuses_unparseable_input() -> None:
    assert (
        settings_seed.preserve_herdr_entries("{not json", "{}", layout="settings")
        is None
    )


# ── repo-level invariants ────────────────────────────────────────────────────


@pytest.mark.parametrize("relative", ["claude/settings.json", "claude/settings.work.json", "agy/hooks.json"])
def test_repo_seeds_reference_no_herdr_owned_script(relative: str) -> None:
    """No seed may duplicate what herdr's installer writes into the live copy."""
    text = (REPO_ROOT / relative).read_text(encoding="utf-8")
    for script in settings_seed.HERDR_HOOK_SCRIPTS:
        assert script not in text


def test_agy_hooks_is_no_longer_symlinked_into_the_checkout() -> None:
    """A third-party installer must never write through into a tracked file."""
    links = tomllib.loads((REPO_ROOT / "links.toml").read_text(encoding="utf-8"))
    sources = {row["src"] for row in links.get("link", [])}
    assert "agy/hooks.json" not in sources
