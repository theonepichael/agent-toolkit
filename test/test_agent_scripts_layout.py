#!/usr/bin/env python3
"""Regression tests for the harness-neutral scripts directory layout.

The cross-harness runtime scripts moved from ``claude/scripts/`` to
``agent-scripts/``, and their install dest is the toolkit home's
``~/.agent-toolkit/scripts/`` — these tests pin that: every links.toml
``src`` must live under ``agent-scripts/`` and resolve on disk, and the
dest set must stay identical to the frozen set (no dest may drift,
appear, or vanish).

They also sweep tracked text for dead repo-path references —
``claude/scripts`` not preceded by a runtime-path marker — so the old
name cannot creep back through edits. Structural checks are the
load-bearing guard; the text sweep is belt-and-braces against prose.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MANAGED_DIR_DEST = "~/.agent-toolkit/scripts"

# Frozen dest set (the script links; the managed_dir entry is checked apart), updated
# in lockstep with each deliberate new agent-scripts/ addition -- a drift
# here must be an intentional edit to this list, never a silent add/remove.
# agent-toolkit's links.toml must keep exactly these dests under the
# toolkit home's scripts directory.
FROZEN_SCRIPT_DESTS = frozenset(
    f"{MANAGED_DIR_DEST}/{name}"
    for name in (
        "agy_workspace_trust.py",
        "agent_toolkit_paths.py",
        "analyze_sessions.py",
        "ci_status.py",
        "cli_common.py",
        "failure_contract.py",
        "fault_checkpoint.py",
        "migration_lock.py",
        "dev_status.py",  # rename-transition: remove after the clean-break renames
        "work_tracker.py",
        "work_tracker_commands.py",
        "work_tracker_formatting.py",
        "work_tracker_impl.py",
        "work_tracker_mutation.py",
        "work_tracker_read.py",
        "work_tracker_storage.py",
        "work_tracker_types.py",
        "bundle_drift_check.py",
        "gen_hooks.py",
        "gen_interfaces.py",
        "gen_keybinds.py",
        "gen_permissions.py",
        "gen_adversarial_review.py",
        "gen_shell_completion.py",
        "gen_skills.py",
        "gen_skills_params.py",
        "grill.py",
        "guard_rails.py",
        "guard_rails_report.py",
        "quota_status.py",
        "backlog_claim_lookup.py",
        "copilot_author_model.py",
        "copilot-work-python",
        "foreman_authority.py",
        "foreman_queue.py",
        "foreman_land.py",
        "foreman_watch_check.py",
        "harness_discovery_check.py",
        "harness_spec.py",
        "herdr_queue_runner.py",
        "link_drift_check.py",
        "link_inspect.py",
        "llm_backends.py",
        "notify.py",
        "stale_cache_check.py",
        "opencode_trust.py",
        "outlook_calendar.py",
        "outlook_email.py",
        "permission_matrix.py",
        "guidance_audit.py",
        "rename_transition.py",  # rename-transition: remove after the clean-break renames
        "adversarial_review.py",
        "sessionstart_checks.py",
        "settings_seed.py",
        "settings_seed_drift_check.py",
        "setup_check.py",
        "standup.py",
        "standup_adapters.py",
        "statusline.py",
        "ticket_artifacts.py",
        "seed_hook_subset_guard.py",
        "to_tickets_runner.py",
        "decision_registry.py",
        "toolkit_checkout.py",
        "worker_invariant_audit.py",
        "worker_run_metrics.py",
        "worktree.py",
        "worktree_provenance.py",
        "worker_policy.py",
    )
)

# Files where a bare `claude/scripts` mention is legitimate: this file's own
# patterns, frozen dest literals and failure messages necessarily contain the
# old-path spelling.
TEXT_SWEEP_ALLOWLIST: frozenset[Path] = frozenset(
    {
        Path("test/test_agent_scripts_layout.py"),
    }
)


def _tracked_files() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [Path(p) for p in out.split("\0") if p]


def _load_links() -> list[dict[str, object]]:
    with open(REPO_ROOT / "links.toml", "rb") as f:
        data = tomllib.load(f)
    return data.get("link", [])


@pytest.mark.allow_real_subprocess  # reads the git index; writes nothing
def test_no_claude_scripts_dir_is_tracked() -> None:
    assert not (REPO_ROOT / "claude" / "scripts").exists(), (
        "claude/scripts/ still exists; cross-harness scripts live in agent-scripts/ now"
    )
    tracked = _tracked_files()
    stale = [p for p in tracked if p.parts[:2] == ("claude", "scripts")]
    assert not stale, f"tracked files still under claude/scripts/: {stale[:5]}"
    moved = [p for p in tracked if p.parts[0] == "agent-scripts"]
    assert moved, "agent-scripts/ has no tracked files"


def test_links_toml_srcs_live_in_agent_scripts() -> None:
    links = _load_links()
    script_links = [
        entry
        for entry in links
        if isinstance(entry.get("src"), str)
        and str(entry.get("dest", "")).startswith(f"{MANAGED_DIR_DEST}/")
    ]
    assert len(script_links) == 69, f"expected 69 script links, got {len(script_links)}"
    bad = [
        entry["src"]
        for entry in script_links
        if not str(entry["src"]).startswith("agent-scripts/")
    ]
    assert not bad, f"script links whose src is not under agent-scripts/: {bad}"
    missing = [
        entry["src"]
        for entry in script_links
        if not (REPO_ROOT / str(entry["src"])).is_file()
    ]
    assert not missing, f"script links whose src does not resolve: {missing}"


def test_script_dests_frozen() -> None:
    links = _load_links()
    dests = {
        str(entry["dest"])
        for entry in links
        if isinstance(entry.get("dest"), str)
        and str(entry["dest"]).startswith(MANAGED_DIR_DEST)
    }
    script_dests = frozenset(d for d in dests if d != MANAGED_DIR_DEST)
    assert script_dests == FROZEN_SCRIPT_DESTS, (
        f"dest drift: added={sorted(script_dests - FROZEN_SCRIPT_DESTS)} "
        f"removed={sorted(FROZEN_SCRIPT_DESTS - script_dests)}"
    )
    with open(REPO_ROOT / "links.toml", "rb") as f:
        data = tomllib.load(f)
    managed = [
        m for m in data.get("managed_dir", []) if m.get("dest") == MANAGED_DIR_DEST
    ]
    assert managed, f"managed_dir entry for {MANAGED_DIR_DEST} disappeared"


@pytest.mark.allow_real_subprocess  # reads the git index; writes nothing
def test_no_dead_repo_path_references() -> None:
    # Matches `claude/scripts` only when it starts a path segment in repo
    # context: any preceding `.` means a home-anchored runtime form
    # (`~/.claude/scripts`, `$HOME/.claude/scripts`,
    # `${process.env.HOME}/.claude/scripts`, fake-home `".claude/scripts`
    # fixtures) — the installed location, must stay. Everything else is a
    # dead repo-path reference.
    pattern = re.compile(r"(?<!\.)claude/scripts")
    offenders: list[tuple[Path, int]] = []
    for path in _tracked_files():
        if path in TEXT_SWEEP_ALLOWLIST:
            continue
        full = REPO_ROOT / path
        if not full.is_file():
            continue
        try:
            text = full.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue  # binary
        for lineno, line in enumerate(text.splitlines(), start=1):
            if pattern.search(line):
                offenders.append((path, lineno))
    assert not offenders, (
        "dead repo-path references to claude/scripts/ (runtime-path forms "
        f"~/.claude/scripts are fine): {offenders[:10]}"
    )


# Repo-root modules an agent-scripts/ module may import; everything else that is
# neither standard library nor a sibling is a third-party dependency.
REPO_ROOT_MODULES = frozenset({"install"})


def _third_party_imports(source: str, siblings: frozenset[str]) -> list[str]:
    """Return the import roots in ``source`` that need an installed package."""
    allowed = sys.stdlib_module_names | siblings | REPO_ROOT_MODULES
    roots: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            roots.add(node.module.split(".")[0])
    return sorted(roots - allowed)


def test_agent_scripts_import_only_the_standard_library() -> None:
    """The scripts must run on a machine that has never run ``uv sync``."""
    scripts = sorted((REPO_ROOT / "agent-scripts").glob("*.py"))
    siblings = frozenset(path.stem for path in scripts)
    offenders = {
        path.name: found
        for path in scripts
        if (found := _third_party_imports(path.read_text(encoding="utf-8"), siblings))
    }
    assert not offenders, f"third-party imports in agent-scripts/: {offenders}"


def test_third_party_import_check_sees_nested_imports() -> None:
    source = (
        "import json\nimport sibling\n"
        "def f():\n    import requests.adapters\n    from yaml import safe_load\n"
    )
    assert _third_party_imports(source, frozenset({"sibling"})) == ["requests", "yaml"]


def test_agent_scripts_have_module_docstrings() -> None:
    """INTERFACES.md is generated from these docstrings."""
    missing = [
        path.name
        for path in sorted((REPO_ROOT / "agent-scripts").glob("*.py"))
        if not ast.get_docstring(ast.parse(path.read_text(encoding="utf-8")))
    ]
    assert not missing, f"agent-scripts/ modules without a docstring: {missing}"


if __name__ == "__main__":
    sys.exit(__import__("pytest").main([__file__, "-v"]))
