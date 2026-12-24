#!/usr/bin/env python3
"""Fast-tier tests for install.py — no packages, no subprocesses, no real HOME.

Run with: ``uv run --with pytest pytest test/test_install.py`` (or
``pytest test/test_install.py`` in an environment that already has pytest).

Everything here runs against a throwaway home directory under ``tmp_path``
and a stubbed :func:`install.run_command`, so nothing touches the machine.
The container-based lifecycle suite (``test/run.sh`` → ``scenarios.sh``)
still owns the slow tier: real package managers, real service enablement.

Requires Python 3.12+.
"""

import inspect
import io
import json
import os
import shutil
import subprocess
import sys
import threading
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "agent-scripts"))

# Matches install.py's own build_context()/Context.state_dir -- "agent-toolkit",
# so this repo's manifest never collides with the origin repo's own
# ~/.local/state/dotfiles/history.jsonl (see install.py's build_context
# docstring comment for the orphan-cleanup collision this prevents).
STATE_DIR_NAME = "agent-toolkit"


import settings_seed_drift_check  # noqa: E402 — must follow sys.path.insert above

import uninstall_state  # noqa: E402 — must follow sys.path.insert above
import uninstall_exec  # noqa: E402 — must follow sys.path.insert above
import cli_common  # noqa: E402
import install  # noqa: E402 — must follow sys.path.insert above
import agent_toolkit_paths  # noqa: E402 — must follow sys.path.insert above
import link_inspect  # noqa: E402 — must follow sys.path.insert above
import harness_spec  # noqa: E402
import gen_permissions  # noqa: E402 — must follow sys.path.insert above
import settings_seed  # noqa: E402 — must follow sys.path.insert above

# ── fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def no_subprocesses(monkeypatch):
    """Fail loudly if any test path tries to shell out for real."""

    def _forbidden(*args, **kwargs):
        raise AssertionError(f"unexpected subprocess call: {args!r}")

    monkeypatch.setattr(install, "run_command", _forbidden)


@pytest.fixture(autouse=True)
def no_real_fsync(monkeypatch):
    """Manifest._append fsyncs on every record, which dominates this module's
    wall time under a real disk. Stub os.fsync to a no-op for the duration of
    each test (returns None, like the real syscall)."""

    def _no_fsync(fd):
        return None

    monkeypatch.setattr(os, "fsync", _no_fsync)


@pytest.fixture
def home(tmp_path):
    """A throwaway home directory, handed to Context instead of the real one.

    Context carries its home explicitly (rather than calling Path.home()
    per use), so pointing it here is enough to keep every test off the real
    machine — no HOME monkeypatching needed.
    """
    path = tmp_path / "home"
    path.mkdir()
    return path


def make_ctx(
    home,
    *,
    harnesses=("claude",),
    profile="personal",
    dry_run=False,
    force=False,
    wipe=False,
    reseed=False,
    adopt=False,
    uninstall=False,
    yes=False,
    check_links=False,
    report_uninstalled=True,
    system="Linux",
    is_wsl=False,
    repo_root=REPO_ROOT,
    force_harness=True,
):
    """Build a Context pointed at a throwaway home and the real repo."""
    opts = install.Options(
        harnesses=tuple(harnesses),
        profile=profile,
        dry_run=dry_run,
        force=force,
        wipe=wipe,
        reseed=reseed,
        adopt=adopt,
        uninstall=uninstall,
        yes=yes,
        check_links=check_links,
        report_uninstalled=report_uninstalled,
        force_harness=force_harness,
    )
    state_dir = home / ".local" / "state" / STATE_DIR_NAME
    return install.Context(
        repo_root=repo_root,
        home=home,
        opts=opts,
        manifest=install.Manifest(state_dir / "history.jsonl", dry_run=dry_run),
        reporter=install.Reporter(),
        system=system,
        is_wsl=is_wsl,
    )


def history(ctx):
    """Return the recorded history entries, oldest first."""
    if not ctx.manifest.path.is_file():
        return []
    return ctx.manifest.entries()


def kinds(ctx, kind):
    """Return every history entry of one kind."""
    return [e for e in history(ctx) if e["kind"] == kind]


@pytest.fixture
def offline_install(monkeypatch):
    """Neuter every step that would install software or touch a service.

    Leaves the file-level steps (symlinks, seeds, marker, history) real, so
    a full ``run_install`` can be exercised end to end.
    """
    for name in (
        "capture_service_baseline",
        "enable_managed_services",
        "capture_git_hooks_path_baseline",
        "install_global_git_hooks_path",
    ):
        if hasattr(install, name):
            monkeypatch.setattr(install, name, lambda *a, **k: None)


@pytest.fixture
def links():
    """The repo's real links.toml, parsed."""
    return install.load_links(REPO_ROOT / "links.toml")


# ── CLI validation ────────────────────────────────────────────────────────────


def parse_error(argv, capsys):
    """Run parse_args expecting a refusal; return (exit code, stderr)."""
    with pytest.raises(SystemExit) as excinfo:
        install.parse_args(argv)
    return excinfo.value.code, capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--harness="], "empty value"),
        (["--harness=claude,"], "empty value"),
        (["--harness=bogus"], "unknown harness: bogus"),
        ([], "no --harness specified"),
        (["--bogus"], "unknown argument: --bogus"),
        # The pre-harness flags were a hard cutover with no back-compat
        # shims, so they fall through to the generic unknown-argument path.
        (["--work"], "unknown argument: --work"),
        (["--copilot"], "unknown argument: --copilot"),
        (["--profile=nope", "--harness=claude"], "invalid --profile: nope"),
        (
            ["--profile=work", "--harness=opencode"],
            "--harness=opencode is not allowed with --profile=work",
        ),
        (
            ["--profile=work", "--harness=copilot,opencode"],
            "--harness=opencode is not allowed with --profile=work",
        ),
        (["--rollback", "--harness=claude"], "must be used alone"),
        (["--rollback", "--profile=work"], "must be used alone"),
        (["--rollback", "--force"], "must be used alone"),
        (["--rollback", "--reseed"], "must be used alone"),
        (["--rollback", "--adopt"], "must be used alone"),
        (["--adopt", "--reseed", "--harness=claude"], "cannot be used together"),
        (["--reseed"], "no --harness specified"),
        # No --harness alongside --wipe, deliberately: exercises the
        # parse_args ordering fix (the --wipe-without-rollback check must
        # fire before the missing-harness check, not after).
        (["--wipe"], "--wipe can only be used with --rollback"),
        (["--uninstall", "--harness=claude"], "--uninstall must be used alone"),
        (["--uninstall", "--rollback"], "--uninstall must be used alone"),
        (["--uninstall", "--wipe"], "--uninstall must be used alone"),
        (["--uninstall", "--profile=work"], "--uninstall must be used alone"),
        (["--uninstall", "--force"], "--uninstall must be used alone"),
        (["--uninstall", "--reseed"], "--uninstall must be used alone"),
        (["--uninstall", "--adopt"], "--uninstall must be used alone"),
        (["--check-links", "--adopt"], "--check-links must be used alone"),
        (
            ["--report-uninstalled"],
            "--report-uninstalled can only be used with --check-links",
        ),
        (
            ["--report-uninstalled", "--harness=claude"],
            "--report-uninstalled can only be used with --check-links",
        ),
        # --uninstall --rollback names the --uninstall conflict, not rollback's —
        # the --uninstall-alone check runs first.
        (["--rollback", "--uninstall"], "--uninstall must be used alone"),
        (["--yes"], "--yes can only be used with --uninstall"),
        (["--yes", "--harness=claude"], "--yes can only be used with --uninstall"),
        (["--harness=all,claude"], "--harness=all cannot be combined"),
        (["--harness=all", "--harness=claude"], "--harness=all cannot be combined"),
        # The mix is reported ahead of the unknown name.
        (["--harness=all,bogus"], "--harness=all cannot be combined"),
        (["--harness=all,"], "empty value"),
        (["--harness=ALL"], "unknown harness: ALL"),
        (["--rollback", "--harness=all"], "must be used alone"),
        (["--uninstall", "--harness=all"], "--uninstall must be used alone"),
        (["--report-legacy-env", "--harness=all"], "--report-legacy-env must be used alone"),
    ],
)
def test_argument_errors_exit_2(argv, expected, capsys):
    code, err = parse_error(argv, capsys)
    assert code == 2
    assert expected in err


def test_help_exits_zero_with_usage(capsys):
    with pytest.raises(SystemExit) as excinfo:
        install.parse_args(["--help"])
    assert excinfo.value.code == 0
    assert capsys.readouterr().out.startswith("usage:")


def test_unknown_argument_reported_before_bad_value(capsys):
    """A typo'd flag names the typo, not the downstream validation failure."""
    _, err = parse_error(["--bogus", "--profile=nope"], capsys)
    assert "unknown argument: --bogus" in err
    assert "invalid --profile" not in err


def test_repeated_harness_flags_accumulate():
    opts = install.parse_args(["--harness=claude", "--harness=copilot"])
    assert opts.harnesses == ("claude", "copilot")


def test_comma_separated_harnesses():
    opts = install.parse_args(["--harness=claude,opencode,agy"])
    assert opts.harnesses == ("claude", "opencode", "agy")


def test_harness_all_selects_every_harness_in_order():
    opts = install.parse_args(["--harness=all"])
    assert opts.harnesses == ("claude", "copilot", "opencode", "agy", "pi", "codex")
    assert opts.harness_all is True


def test_named_harnesses_are_not_harness_all():
    assert install.parse_args(["--harness=claude"]).harness_all is False


def test_repeated_harness_all_collapses():
    opts = install.parse_args(["--harness=all,all", "--harness=all"])
    assert opts.harnesses == ("claude", "copilot", "opencode", "agy", "pi", "codex")


def test_harness_all_under_work_profile_leaves_out_opencode():
    opts = install.parse_args(["--profile=work", "--harness=all"])
    assert opts.harnesses == ("claude", "copilot", "agy", "pi", "codex")


def test_error_messages_name_all(capsys):
    _, err = parse_error(["--harness=bogus"], capsys)
    assert "or all" in err
    _, err = parse_error([], capsys)
    assert "or all" in err


def test_uninstall_alone_parses():
    opts = install.parse_args(["--uninstall"])
    assert opts.uninstall is True
    assert opts.yes is False


def test_uninstall_with_yes_and_dry_run_parses():
    opts = install.parse_args(["--uninstall", "--yes", "--dry-run"])
    assert opts.uninstall is True
    assert opts.yes is True
    assert opts.dry_run is True


def test_usage_documents_uninstall(capsys):
    with pytest.raises(SystemExit):
        install.parse_args(["--help"])
    assert "--uninstall" in capsys.readouterr().out


def test_legacy_depart_flag_is_rejected(capsys):
    code, err = parse_error(["--depart"], capsys)
    assert code == 2
    assert "unknown argument: --depart" in err


def test_duplicate_harness_is_collapsed():
    opts = install.parse_args(["--harness=claude,claude", "--harness=claude"])
    assert opts.harnesses == ("claude",)


def test_rollback_allows_only_dry_run():
    opts = install.parse_args(["--rollback", "--dry-run"])
    assert opts.rollback and opts.dry_run and opts.harnesses == ()


def test_rollback_wipe_parses():
    opts = install.parse_args(["--rollback", "--wipe"])
    assert opts.rollback and opts.wipe and not opts.dry_run


def test_rollback_wipe_dry_run_parses():
    opts = install.parse_args(["--rollback", "--wipe", "--dry-run"])
    assert opts.rollback and opts.wipe and opts.dry_run


def test_defaults():
    opts = install.parse_args(["--harness=claude"])
    assert opts.profile == "personal"
    assert not (opts.rollback or opts.force or opts.dry_run)


def test_reseed_flag_parses():
    opts = install.parse_args(["--harness=claude", "--reseed"])
    assert opts.reseed


def test_adopt_flag_parses():
    opts = install.parse_args(["--harness=claude", "--adopt"])
    assert opts.adopt


# ── links.toml ────────────────────────────────────────────────────────────────


def test_links_table_parses_and_sources_exist(links):
    assert links, "links.toml should not be empty"
    for spec in links:
        assert (REPO_ROOT / spec.src).exists(), f"missing repo source: {spec.src}"
        assert spec.dest.startswith("~/")


def test_every_claude_script_has_a_links_entry(links):
    """Every production (non-test) script in agent-scripts/ must have a
    links.toml entry, or ~/.agent-toolkit/scripts/<name> silently never exists at
    install time -- caught live twice already (test_dev_status.py's
    pre-existing manual symlink papering over a missing entry, then
    decision_registry.py shipping with no entry at all, found via a live
    grill-me spot-check). Test files are excluded: they're always run
    in-repo (``python3 test_X.py`` from test/), never invoked via
    the deployed ~/.agent-toolkit/scripts/ path by any skill or production script.
    """
    linked_srcs = {spec.src for spec in links}
    scripts = sorted((REPO_ROOT / "agent-scripts").glob("*.py"))
    production_scripts = [p for p in scripts if not p.name.startswith("test_")]
    missing = [
        p.name
        for p in production_scripts
        if f"agent-scripts/{p.name}" not in linked_srcs
    ]
    assert not missing, f"agent-scripts scripts missing a links.toml entry: {missing}"


def test_no_test_file_has_a_links_entry(links):
    """The inverse of the coverage rule above: some test files had
    accumulated links.toml entries with no functional reason -- nothing
    in the repo ever invokes a test via the deployed ~/.agent-toolkit/scripts/
    path, only via ``python3 test_X.py`` inside the checkout. Removed as
    unnecessary state; this guards against the pattern creeping back."""
    linked_test_files = [
        spec.src
        for spec in links
        if (spec.src.startswith("agent-scripts/test_") or spec.src.startswith("test/test_"))
        and spec.src.endswith(".py")
    ]
    assert not linked_test_files, (
        f"unnecessary test-file links.toml entries: {linked_test_files}"
    )


def test_claude_script_links_use_correct_dest(links):
    """A typo'd dest is as broken as a missing entry -- the src still
    exists so test_links_table_parses_and_sources_exist won't catch it, but
    ~/.agent-toolkit/scripts/<name> never gets the right symlink."""
    dest_overrides = {
        "agent-scripts/copilot_work_python.py": (
            "~/.agent-toolkit/scripts/copilot-work-python"
        ),
    }
    for spec in links:
        if spec.src.startswith("agent-scripts/") and spec.src.endswith(".py"):
            name = Path(spec.src).name
            expected = dest_overrides.get(
                spec.src, f"~/.agent-toolkit/scripts/{name}"
            )
            assert spec.dest == expected, spec.src


def test_no_links_target_legacy_claude_dirs(links):
    """No links.toml row may target legacy ~/.claude/{scripts,hooks,icons}.

    A downstream fork merging Release 1 catches leftover rows right after
    the merge, before running the migration.
    """
    legacy_prefixes = ("~/.claude/scripts", "~/.claude/hooks", "~/.claude/icons")
    offenders = [
        (spec.src, spec.dest)
        for spec in links
        if any(
            spec.dest == prefix or spec.dest.startswith(prefix + "/")
            for prefix in legacy_prefixes
        )
    ]
    assert not offenders, f"links.toml rows targeting legacy dirs: {offenders}"


def test_every_claude_command_has_a_links_entry(links):
    """The command-dir twin of test_every_claude_script_has_a_links_entry.
    swarm.md shipped as a generated command with no links.toml entry while
    the origin repo still linked its hand-authored original -- the toolkit's copy
    was silently never installable, one of the two half-owned states the
    swarm/herdr source-of-truth verdict cleaned up. Every generated command
    must be linked, or it exists only in the checkout."""
    linked_srcs = {spec.src for spec in links}
    commands = sorted((REPO_ROOT / "claude" / "commands").glob("*.md"))
    missing = [
        p.name for p in commands if f"claude/commands/{p.name}" not in linked_srcs
    ]
    assert not missing, (
        f"claude/commands commands missing a links.toml entry: {missing}"
    )


def test_links_reject_unknown_key(tmp_path):
    bad = tmp_path / "links.toml"
    bad.write_text('[[link]]\nsrc = "a"\ndest = "~/a"\nharnes = "claude"\n')
    with pytest.raises(ValueError, match="unknown key"):
        install.load_links(bad)


def test_links_reject_unknown_harness(tmp_path):
    bad = tmp_path / "links.toml"
    bad.write_text('[[link]]\nsrc = "a"\ndest = "~/a"\nharness = "nope"\n')
    with pytest.raises(ValueError, match="unknown harness"):
        install.load_links(bad)


def test_harness_gate(home, links):
    claude_only = make_ctx(home, harnesses=("claude",))
    dests = {s.dest for s in links if install.link_applies(s, claude_only)}
    assert "~/.claude/CLAUDE.md" in dests
    assert "~/.copilot/copilot-instructions.md" not in dests
    assert "~/.gemini/GEMINI.md" not in dests
    # Shared scripts stay linked no matter which harness was picked.
    assert "~/.agent-toolkit/scripts/dev_status.py" in dests


def test_platform_and_profile_gates(home, links):
    linux_personal = make_ctx(home, system="Linux")
    dests = {s.dest for s in links if install.link_applies(s, linux_personal)}
    assert "~/.agent-toolkit/scripts/dev_status.py" in dests

    linux_work = make_ctx(home, system="Linux", profile="work")
    work_dests = {s.dest for s in links if install.link_applies(s, linux_work)}
    # The work profile still gets every shared script; its only exclusions
    # were the (now-removed) personal sync endpoint.
    assert "~/.agent-toolkit/scripts/dev_status.py" in work_dests

    mac = make_ctx(home, system="Darwin", harnesses=("copilot",))
    mac_dests = {s.dest for s in links if install.link_applies(s, mac)}
    assert "~/.copilot/hooks/session-start.json" in mac_dests


def test_copilot_hook_platform_split(home, links):
    """The Copilot sessionStart hook is bash-only, so links.toml carries two
    same-destination entries gated mac/linux (the VS Code mutually-exclusive
    platform pattern) instead of one unqualified entry: on any given machine
    exactly one applies, and nothing installs the hook where the bash
    handler could not dispatch."""
    hook = "~/.copilot/hooks/session-start.json"
    entries = [s for s in links if s.dest == hook]
    assert len(entries) == 2
    assert {s.platform for s in entries} == {"mac", "linux"}
    assert all(s.harness == "copilot" for s in entries)

    for system in ("Linux", "Darwin"):
        ctx = make_ctx(home, harnesses=("copilot",), system=system)
        applying = [s for s in entries if install.link_applies(s, ctx)]
        assert len(applying) == 1, system
    # No copilot in --harness: neither entry links, on either platform.
    for system in ("Linux", "Darwin"):
        ctx = make_ctx(home, harnesses=("claude",), system=system)
        assert not any(install.link_applies(s, ctx) for s in entries)


def test_expand_dest(home):
    assert install.expand_dest("~/.agent-tools.zsh", home) == home / ".agent-tools.zsh"
    assert install.expand_dest("/etc/hosts", home) == Path("/etc/hosts")


# ── symlink engine ────────────────────────────────────────────────────────────


def test_symlink_creates_and_records(home):
    ctx = make_ctx(home)
    src = REPO_ROOT / "shell" / "agent-tools.zsh"
    dest = home / ".agent-tools.zsh"

    assert install.symlink(ctx, src, dest)

    assert dest.is_symlink()
    assert Path(str(dest.resolve())) == src.resolve()
    assert kinds(ctx, "symlink-created") == [
        {"kind": "symlink-created", "dest": str(dest), "src": str(src)}
    ]


def test_symlink_backs_up_existing_file(home):
    ctx = make_ctx(home)
    src = REPO_ROOT / "shell" / "agent-tools.zsh"
    dest = home / ".agent-tools.zsh"
    dest.write_text("sentinel-content\n")

    install.symlink(ctx, src, dest)

    assert dest.is_symlink()
    backup = home / ".agent-tools.zsh.bak"
    assert backup.read_text() == "sentinel-content\n"
    assert kinds(ctx, "file-backed-up") == [
        {"kind": "file-backed-up", "dest": str(dest), "backup": str(backup)}
    ]
    assert len(kinds(ctx, "symlink-created")) == 1


def test_symlink_rerun_is_a_noop_and_not_rerecorded(home):
    ctx = make_ctx(home)
    src = REPO_ROOT / "shell" / "agent-tools.zsh"
    dest = home / ".agent-tools.zsh"

    install.symlink(ctx, src, dest)
    install.symlink(ctx, src, dest)

    assert len(kinds(ctx, "symlink-created")) == 1


def test_symlink_replaces_a_link_pointing_elsewhere(home):
    ctx = make_ctx(home)
    src = REPO_ROOT / "shell" / "agent-tools.zsh"
    dest = home / ".agent-tools.zsh"
    dest.symlink_to("/etc/hostname")

    install.symlink(ctx, src, dest)

    assert Path(str(dest.readlink())) == src
    # It was already a symlink, so the run that first created it owns the
    # history entry — this one must not add a second.
    assert kinds(ctx, "symlink-created") == []


def test_symlink_dry_run_changes_nothing(home, capsys):
    ctx = make_ctx(home, dry_run=True)
    src = REPO_ROOT / "shell" / "agent-tools.zsh"
    dest = home / ".agent-tools.zsh"

    install.symlink(ctx, src, dest)

    assert not dest.exists()
    assert not ctx.manifest.path.exists()
    assert "would link" in capsys.readouterr().out


def test_symlink_directory_source(home):
    """A symlinked directory re-links in place, never nesting inside itself."""
    ctx = make_ctx(home)
    src = REPO_ROOT / "nvim"
    dest = home / ".config" / "nvim"

    install.symlink(ctx, src, dest)
    install.symlink(ctx, src, dest)

    assert dest.is_symlink()
    assert not (src / "nvim").exists()


CORE_REL = "claude/CORE_INSTRUCTIONS.md"
INSTRUCTION_DESTS = (
    ".claude/CLAUDE.md",
    ".codex/AGENTS.md",
    ".copilot/copilot-instructions.md",
    ".gemini/GEMINI.md",
    ".pi/agent/AGENTS.md",
)
# Every harness that links CORE_INSTRUCTIONS.md (opencode reads Claude's).
INSTRUCTION_HARNESSES = ("claude", "codex", "copilot", "agy", "pi")


def _overlay(home, text="## Personal Policy\n\nmine\n"):
    path = home / ".agent-toolkit" / "personal-instructions.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _composed(home):
    return home / ".agent-toolkit" / "generated" / "CORE_INSTRUCTIONS.md"


def test_run_install_links_core_beside_a_personal_checkout_and_no_overlay(
    home, links, offline_install, monkeypatch
):
    """The 2026-09-07 guard is gone: a direct run on a machine that also has
    a personal checkout links the instruction destinations itself, with no wrapper
    marker, and with no overlay they link the repo's core as before."""
    (home / "dotfiles").mkdir()
    ctx = make_ctx(home, harnesses=("claude",))

    assert install.run_install(ctx, links) == 0

    assert (home / ".claude" / "CLAUDE.md").readlink() == REPO_ROOT / CORE_REL
    assert not _composed(home).exists()


def test_run_install_composes_overlay_into_every_instruction_destination(
    home, links, offline_install
):
    overlay = _overlay(home)
    ctx = make_ctx(home, harnesses=INSTRUCTION_HARNESSES)

    assert install.run_install(ctx, links) == 0

    composed = _composed(home).read_text()
    core = (REPO_ROOT / CORE_REL).read_text().rstrip("\n")
    assert composed.startswith(core + "\n\n<!-- Composed by agent-toolkit")
    assert composed.endswith("\n\n## Personal Policy\n\nmine\n")
    for rel in INSTRUCTION_DESTS:
        assert (home / rel).readlink() == _composed(home), rel
    assert overlay.read_text() == "## Personal Policy\n\nmine\n"


def test_rerun_recomposes_an_edited_overlay_and_relinks_core_once_removed(
    home, links, offline_install
):
    overlay = _overlay(home, "first\n")
    dest = home / ".claude" / "CLAUDE.md"
    install.run_install(make_ctx(home), links)
    assert _composed(home).read_text().endswith("\n\nfirst\n")

    overlay.write_text("second\n")
    assert install.run_install(make_ctx(home), links) == 0
    assert _composed(home).read_text().endswith("\n\nsecond\n")

    overlay.unlink()
    assert install.run_install(make_ctx(home), links) == 0
    assert dest.readlink() == REPO_ROOT / CORE_REL


@pytest.mark.regression(
    "composed-instructions-external-drift",
    "AssertionError: assert 0 == 1",
)
def test_external_drift_in_composed_instructions_is_reported_and_preserved(
    home, links, offline_install, capsys
) -> None:
    _overlay(home)
    ctx = make_ctx(home, harnesses=INSTRUCTION_HARNESSES)
    assert install.run_install(ctx, links) == 0

    composed = _composed(home)
    external = composed.read_text() + "\n<!-- external rtk block -->\n"
    composed.write_text(external)
    capsys.readouterr()

    rerun = make_ctx(home, harnesses=INSTRUCTION_HARNESSES)
    assert install.run_install(rerun, links) == 1

    assert composed.read_text() == external
    skip_text = "\n".join(rerun.reporter.skipped)
    assert "drift" in skip_text
    assert "move only" in skip_text
    assert "remove" in skip_text
    assert "rerun" in skip_text
    for rel in INSTRUCTION_DESTS:
        assert (home / rel).is_symlink()
        assert (home / rel).readlink() == composed
    out = capsys.readouterr().out
    assert "CORE_INSTRUCTIONS.md" in out
    assert "personal-instructions.md" in out


def test_drift_does_not_prune_other_instruction_symlinks(
    home, links, offline_install
) -> None:
    _overlay(home)
    assert install.run_install(
        make_ctx(home, harnesses=INSTRUCTION_HARNESSES),
        links,
    ) == 0

    composed = _composed(home)
    copilot_dest = home / ".copilot" / "copilot-instructions.md"
    assert copilot_dest.is_symlink()
    composed.write_text(composed.read_text() + "\n<!-- external rtk block -->\n")

    assert install.run_install(
        make_ctx(home, harnesses=("claude",)),
        links,
    ) == 1

    assert copilot_dest.is_symlink()
    assert copilot_dest.readlink() == composed


def test_legacy_composed_record_establishes_baseline_without_rewriting(
    home, links, offline_install
) -> None:
    overlay = _overlay(home)
    ctx = make_ctx(home)
    assert install.run_install(ctx, links) == 0

    composed = _composed(home)
    entries: list[dict[str, object]] = []
    for line in ctx.manifest.path.read_text(encoding="utf-8").splitlines():
        entry = json.loads(line)
        if (
            isinstance(entry, dict)
            and entry.get("kind") == "file-copied"
            and entry.get("dest") == str(composed)
        ):
            entry.pop("sha256", None)
        entries.append(entry)
    ctx.manifest.path.write_text(
        "".join(json.dumps(entry) + "\n" for entry in entries),
        encoding="utf-8",
    )

    original_mtime = composed.stat().st_mtime_ns
    assert install.run_install(make_ctx(home), links) == 0
    assert composed.stat().st_mtime_ns == original_mtime

    overlay.write_text("## Personal Policy\n\nchanged\n")
    assert install.run_install(make_ctx(home), links) == 0
    assert composed.read_text().endswith("\n\nchanged\n")


def test_legacy_composed_mismatch_fails_closed(
    home, links, offline_install
) -> None:
    _overlay(home)
    ctx = make_ctx(home)
    assert install.run_install(ctx, links) == 0

    composed = _composed(home)
    external = composed.read_text() + "\n<!-- external rtk block -->\n"
    composed.write_text(external)
    entries: list[dict[str, object]] = []
    for line in ctx.manifest.path.read_text(encoding="utf-8").splitlines():
        entry = json.loads(line)
        if (
            isinstance(entry, dict)
            and entry.get("kind") == "file-copied"
            and entry.get("dest") == str(composed)
        ):
            entry.pop("sha256", None)
        entries.append(entry)
    ctx.manifest.path.write_text(
        "".join(json.dumps(entry) + "\n" for entry in entries),
        encoding="utf-8",
    )

    rerun = make_ctx(home)
    assert install.run_install(rerun, links) == 1
    assert composed.read_text() == external
    skip_text = "\n".join(rerun.reporter.skipped)
    assert "drift" in skip_text
    assert "move only" in skip_text


def test_drifted_dry_run_leaves_file_and_manifest_unchanged(
    home, links, offline_install
) -> None:
    _overlay(home)
    ctx = make_ctx(home)
    assert install.run_install(ctx, links) == 0

    composed = _composed(home)
    external = composed.read_text() + "\n<!-- external rtk block -->\n"
    composed.write_text(external)
    manifest = ctx.manifest.path
    manifest_before = manifest.read_bytes()

    rerun = make_ctx(home, dry_run=True)
    assert install.run_install(rerun, links) == 1
    assert composed.read_text() == external
    assert manifest.read_bytes() == manifest_before


def test_composed_symlink_fails_closed(
    home, links, offline_install
) -> None:
    _overlay(home)
    assert install.run_install(make_ctx(home), links) == 0

    composed = _composed(home)
    composed.unlink()
    target = composed.parent / "external-target.md"
    target.write_text("do not replace\n")
    composed.symlink_to(target)

    rerun = make_ctx(home)
    assert install.run_install(rerun, links) == 1
    assert composed.is_symlink()
    assert composed.readlink() == target


def test_digest_append_failure_is_reported(
    home, links, offline_install, monkeypatch
) -> None:
    _overlay(home)
    assert install.run_install(make_ctx(home), links) == 0

    composed = _composed(home)
    composed.unlink()

    def fail_record_copy(self, dest, *, sha256=None):
        raise OSError("manifest append failed")

    monkeypatch.setattr(install.Manifest, "record_copy", fail_record_copy)
    rerun = make_ctx(home)
    assert install.run_install(rerun, links) == 1
    assert "could not record composed-file digest" in "\n".join(
        rerun.reporter.skipped
    )


def test_unreadable_overlay_fails_the_run_and_leaves_the_links_alone(
    home, links, offline_install
):
    """An overlay entry that cannot be read is a failure, never "no overlay",
    and never a reason to repoint working instructions at a file that was
    not written."""
    install.run_install(make_ctx(home), links)
    dest = home / ".claude" / "CLAUDE.md"
    assert dest.readlink() == REPO_ROOT / CORE_REL
    (home / ".agent-toolkit" / "personal-instructions.md").mkdir(parents=True)
    ctx = make_ctx(home)

    assert install.run_install(ctx, links) == 1

    assert any("personal instructions" in step for step in ctx.reporter.skipped)
    assert dest.readlink() == REPO_ROOT / CORE_REL


def test_rollback_after_adding_an_overlay_later_removes_every_link(
    home, links, offline_install
):
    """Installed bare first, overlay added, reinstalled: the retarget to the
    composed file must be on record, or rollback deletes the composed file
    and leaves the link dangling at it."""
    install.run_install(make_ctx(home), links)
    _overlay(home)
    install.run_install(make_ctx(home), links)
    dest = home / ".claude" / "CLAUDE.md"
    assert dest.readlink() == _composed(home)

    assert install.do_rollback(make_ctx(home)) == 0

    assert not dest.is_symlink()
    assert not _composed(home).exists()


def test_overlay_and_composed_file_follow_agent_toolkit_home(
    home, tmp_path, links, offline_install, monkeypatch
):
    root = tmp_path / "toolkit"
    monkeypatch.setenv("AGENT_TOOLKIT_HOME", str(root))
    (root).mkdir()
    (root / "personal-instructions.md").write_text("mine\n")

    assert install.run_install(make_ctx(home), links) == 0

    composed = root / "generated" / "CORE_INSTRUCTIONS.md"
    assert composed.read_text().endswith("\n\nmine\n")
    assert (home / ".claude" / "CLAUDE.md").readlink() == composed


def test_no_compose_when_no_selected_harness_links_the_instructions(
    home, links, offline_install
):
    """opencode reads Claude's file and has no instruction row of its own: a
    file nothing links is never written, so uninstall never has to find it."""
    _overlay(home)

    install.run_install(make_ctx(home, harnesses=("opencode",)), links)

    assert not _composed(home).exists()


def test_dry_run_previews_the_compose_and_writes_nothing(
    home, links, offline_install, capsys
):
    _overlay(home)

    install.run_install(make_ctx(home, dry_run=True), links)

    assert "would compose" in capsys.readouterr().out
    assert not _composed(home).exists()


@pytest.mark.parametrize("wipe", [False, True])
def test_rollback_removes_composed_file_and_never_the_overlay(
    home, links, offline_install, wipe
):
    overlay = _overlay(home)
    install.run_install(make_ctx(home), links)
    assert _composed(home).is_file()

    assert install.do_rollback(make_ctx(home, wipe=wipe)) == 0

    assert not _composed(home).exists()
    assert not (home / ".claude" / "CLAUDE.md").exists()
    assert overlay.read_text() == "## Personal Policy\n\nmine\n"


def _record_git(monkeypatch, current=None):
    """Stub the git subprocess: record every call, report ``current`` as set."""
    calls = []

    def fake_run(cmd, *, shell=False, capture=False):
        calls.append(list(cmd))
        if "--get" in cmd:
            return install.CommandResult(current is not None, current or "")
        return install.CommandResult(True, "")

    monkeypatch.setattr(install, "run_command", fake_run)
    return calls


HOOKS_KEY = uninstall_state.gitconfig_key(install.GLOBAL_GIT_HOOKS_PATH_KEY)


def test_hooks_path_set_beside_a_personal_checkout(home, monkeypatch):
    """agent-toolkit owns the global hooks path whatever else is checked out."""
    (home / "dotfiles").mkdir()
    calls = _record_git(monkeypatch, current="/elsewhere/githooks-global")
    ctx = make_ctx(home)
    ctx.uninstall_baseline = uninstall_state.Baseline()

    install.capture_git_hooks_path_baseline(ctx)
    install.install_global_git_hooks_path(ctx)

    target = str(REPO_ROOT / "githooks-global")
    expected = ["git", "config", "--global", install.GLOBAL_GIT_HOOKS_PATH_KEY, target]
    assert expected in calls
    assert ctx.uninstall_baseline.value_for(HOOKS_KEY) is not None


def test_hooks_path_work_profile_touches_nothing(home, monkeypatch):
    """Work never manages the global hooks path."""
    calls = _record_git(monkeypatch)
    ctx = make_ctx(home, profile="work")

    install.install_global_git_hooks_path(ctx)

    assert calls == []


def test_uninstall_baseline_records_instruction_destinations_and_composed_file(
    home, links, monkeypatch
):
    """Every instruction destination is ours to restore, a personal
    checkout present or not, and so is the composed file; the overlay never is."""
    (home / "dotfiles").mkdir()
    overlay = _overlay(home)
    ctx = make_ctx(home, harnesses=install.VALID_HARNESSES)

    install.capture_uninstall_baseline(ctx, links)

    baseline = uninstall_state.load_baseline(ctx.state_dir)
    for rel in INSTRUCTION_DESTS:
        assert baseline.value_for(uninstall_state.file_key(home / rel)) is not None
    assert baseline.value_for(uninstall_state.file_key(_composed(home))) is not None
    assert baseline.value_for(uninstall_state.file_key(overlay)) is None


def test_symlink_repoints_directory_symlink_without_nesting(home, tmp_path):
    """Repointing a dest that is a symlink to a directory replaces the link
    itself — rename(2) never follows symlinks, so the old target directory
    is untouched and nothing is created inside it."""
    ctx = make_ctx(home)
    old_dir = tmp_path / "old-config"
    new_dir = tmp_path / "new-config"
    old_dir.mkdir()
    new_dir.mkdir()
    (old_dir / "sentinel").write_text("old\n")
    dest = home / ".config" / "tool"

    install.symlink(ctx, old_dir, dest)
    install.symlink(ctx, new_dir, dest)

    assert dest.is_symlink()
    assert Path(str(dest.readlink())) == new_dir
    assert (old_dir / "sentinel").exists()
    assert not (new_dir / "sentinel").exists()


def test_symlink_repoints_broken_symlink(home, tmp_path):
    """A dangling symlink is repointed through the same path — is_symlink()
    routes it, exists() never gates it, and no backup entry is recorded."""
    ctx = make_ctx(home)
    src = REPO_ROOT / "shell" / "agent-tools.zsh"
    dest = home / ".agent-tools.zsh"
    dest.symlink_to(tmp_path / "gone" / "missing-file")

    assert install.symlink(ctx, src, dest)

    assert Path(str(dest.readlink())) == src
    assert kinds(ctx, "file-backed-up") == []


def test_symlink_leaves_no_temp_litter_on_success(home):
    ctx = make_ctx(home)
    src = REPO_ROOT / "shell" / "agent-tools.zsh"
    other = home / "other.zsh"
    other.write_text("# other\n")
    dest = home / ".agent-tools.zsh"

    install.symlink(ctx, src, dest)
    install.symlink(ctx, other, dest)  # repoint

    assert dest.is_symlink()
    assert list(dest.parent.glob(".*.tmp-*")) == []


def test_symlink_leaves_no_temp_litter_on_failure(home, monkeypatch):
    ctx = make_ctx(home)
    src = REPO_ROOT / "shell" / "agent-tools.zsh"
    other = home / "other.zsh"
    other.write_text("# other\n")
    dest = home / ".agent-tools.zsh"
    install.symlink(ctx, src, dest)

    def _boom(src, dst, **kwargs):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", _boom)
    assert not install.symlink(ctx, other, dest)
    monkeypatch.undo()

    # The old link is untouched by the failed repoint, and no temp litter.
    assert Path(str(dest.readlink())) == src
    assert list(dest.parent.glob(".*.tmp-*")) == []


def test_symlink_moves_a_real_directory_aside(home):
    """A real directory sitting where a link belongs is moved to .bak, then
    linked — the pre-existing behavior, preserved by the atomic path."""
    ctx = make_ctx(home)
    src = REPO_ROOT / "nvim"
    dest = home / ".config" / "nvim"
    dest.mkdir(parents=True)
    (dest / "user-file").write_text("keep me\n")

    assert install.symlink(ctx, src, dest)

    backup = home / ".config" / "nvim.bak"
    assert dest.is_symlink()
    assert (backup / "user-file").read_text() == "keep me\n"
    assert len(kinds(ctx, "file-backed-up")) == 1


# ── atomic relink under concurrent readers ────────────────────────────────────


_READER_SCRIPT = """
import os, stat, sys

dest, stop = sys.argv[1], sys.argv[2]
errors = []
targets = set()
while not os.path.exists(stop):
    try:
        st = os.lstat(dest)            # directory entry: the link itself
        if stat.S_ISLNK(st.st_mode):
            targets.add(os.readlink(dest))
        os.stat(dest)                  # dereference: what a hook runner resolves
    except OSError as e:
        errors.append(repr(e))
print("targets", *sorted(targets))
print("errors", len(errors))
for e in errors[:5]:
    print(e)
"""


def _run_reader(home, dest):
    """Start a subprocess reader loop; returns (proc, stop_file_path).

    A subprocess rather than a thread: the GIL can serialize a thread-based
    reader's Python loop enough to mask the unlink window this test exists
    to catch.
    """
    script = home / "_reader.py"
    script.write_text(_READER_SCRIPT)
    stop = home / "_reader.stop"
    proc = subprocess.Popen(
        [sys.executable, str(script), str(dest), str(stop)],
        stdout=subprocess.PIPE,
        text=True,
    )
    return proc, stop


@pytest.mark.allow_real_subprocess
def test_symlink_relink_never_drops_the_dest(home, tmp_path):
    """A concurrent reader never observes the dest missing across repoints.

    This is the regression test for the live-session breakage: a harness
    hook runner resolving ~/.claude/scripts/guard_rails.py while a land
    gate repoints the link must only ever see the old or the new target —
    never ENOENT from the unlink-first window the old code had.
    """
    ctx = make_ctx(home)
    repo = tmp_path / "repo"
    repo.mkdir()
    src_a = repo / "script-a.py"
    src_b = repo / "script-b.py"
    src_a.write_text("# a\n")
    src_b.write_text("# b\n")
    dest = home / ".claude" / "scripts" / "guard_rails.py"

    install.symlink(ctx, src_a, dest)
    proc, stop = _run_reader(home, dest)
    try:
        for i in range(300):
            install.symlink(ctx, src_b if i % 2 else src_a, dest)
    finally:
        stop.write_text("stop\n")
        out, _ = proc.communicate(timeout=30)

    seen_targets = []
    error_count = -1
    for line in out.splitlines():
        if line.startswith("targets"):
            seen_targets = line.split()[1:]
        if line.startswith("errors"):
            error_count = int(line.split()[1])

    assert error_count == 0, out
    assert sorted(seen_targets) == [str(src_a), str(src_b)]


@pytest.mark.allow_real_subprocess
def test_symlink_real_file_backup_never_drops_the_dest(home, tmp_path):
    """The real-file backup path (copy2 + atomic replace) also leaves no
    window: a reader holding open stat/readlink across the backup sees the
    dest continuously."""
    ctx = make_ctx(home)
    src = REPO_ROOT / "shell" / "agent-tools.zsh"
    dest = home / ".agent-tools.zsh"
    dest.write_text("sentinel\n")

    proc, stop = _run_reader(home, dest)
    try:
        install.symlink(ctx, src, dest)
    finally:
        stop.write_text("stop\n")
        out, _ = proc.communicate(timeout=30)

    error_count = -1
    for line in out.splitlines():
        if line.startswith("errors"):
            error_count = int(line.split()[1])
    assert error_count == 0, out
    assert dest.is_symlink()
    assert (home / ".agent-tools.zsh.bak").read_text() == "sentinel\n"


# ── copy-once seeds and drift ───────────────────────────────────────────────────


def test_settings_seed_copied_once_then_reports_drift(home):
    ctx = make_ctx(home, harnesses=("claude",))
    seed_name, drift = install.seed_claude_settings(ctx)

    dest = home / ".claude" / "settings.json"
    assert seed_name == "settings.json"
    assert drift == ""
    assert dest.is_file() and not dest.is_symlink()
    assert dest.read_text() == (REPO_ROOT / "claude" / "settings.json").read_text()
    assert kinds(ctx, "file-copied") == [{"kind": "file-copied", "dest": str(dest)}]

    # Second run: the live file is edited, and must be reported, not replaced.
    live = json.loads(dest.read_text())
    live["model"] = "some-other-model"
    dest.write_text(json.dumps(live))

    ctx2 = make_ctx(home, harnesses=("claude",))
    _, drift2 = install.seed_claude_settings(ctx2)
    assert "model" in drift2
    assert json.loads(dest.read_text())["model"] == "some-other-model"
    # Still only run 1's copy on record — the second run reported, not rewrote.
    assert len(kinds(ctx2, "file-copied")) == 1


def test_work_profile_uses_the_work_seed(home):
    ctx = make_ctx(home, harnesses=("claude",), profile="work")
    seed_name, _ = install.seed_claude_settings(ctx)
    assert seed_name == "settings.work.json"
    assert (home / ".claude" / "settings.json").read_text() == (
        REPO_ROOT / "claude" / "settings.work.json"
    ).read_text()


def test_settings_seed_skipped_when_claude_not_selected(home):
    ctx = make_ctx(home, harnesses=("opencode",))
    assert install.seed_claude_settings(ctx) == ("", "")
    assert not (home / ".claude" / "settings.json").exists()


def _write_home_file(path, content):
    path.parent.mkdir(parents=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)


def test_existing_claude_settings_gains_missing_hooks_with_backup(home, capsys, monkeypatch):
    seed = json.loads((REPO_ROOT / "claude" / "settings.json").read_text())
    own_hook = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mine"}]}
    live = {"theme": "user-theme", "userKey": {"x": 1}, "fontScale": 1.25, "hooks": {"PreToolUse": [own_hook]}}
    original = json.dumps(live, indent=2) + "\n"
    dest = home / ".claude" / "settings.json"
    _write_home_file(dest, original)
    backup = dest.with_name("settings.json.bak")
    ctx = make_ctx(home, harnesses=("claude",))
    _, drift = install.seed_claude_settings(ctx)
    merged = json.loads(dest.read_text())
    assert merged["theme"] == "user-theme" and merged["userKey"] == {"x": 1} and merged["fontScale"] == 1.25
    assert merged["hooks"]["PreToolUse"][0] == own_hook
    for event, groups in seed["hooks"].items():
        for group in groups:
            assert group in merged["hooks"][event]
    assert backup.read_text() == original
    assert kinds(ctx, "file-backed-up") == [{"kind": "file-backed-up", "dest": str(dest), "backup": str(backup)}]
    guarded = json.loads(dest.read_text())
    guarded["hooks"]["PreToolUse"][1]["matcher"] += "|Read"
    guarded["hooks"].pop("Notification")
    guarded["big"] = 1e5
    merged_text = json.dumps(guarded, indent=2).replace("100000.0", "1e5") + "\n"
    assert "1e5" in merged_text
    dest.write_text(merged_text)
    ctx2 = make_ctx(home, harnesses=("claude",))
    install.seed_claude_settings(ctx2)
    assert dest.read_text() == merged_text
    assert len(kinds(ctx2, "file-backed-up")) == 1
    assert not ctx2.reporter.skipped
    assert install.do_rollback(make_ctx(home)) == 0
    assert dest.read_text() == original
    assert "added the toolkit's hooks to" in capsys.readouterr().out
    monkeypatch.setattr(install.cli_common, "atomic_write_text", _raise_oserror)
    ctx3 = make_ctx(home, harnesses=("claude",))
    install.seed_claude_settings(ctx3)
    assert dest.read_text() == original and len(ctx3.reporter.skipped) == 1


def test_existing_agy_hooks_gains_missing_blocks_with_backup(home):
    seed = json.loads((REPO_ROOT / "agy" / "hooks.json").read_text())
    custom = {"Stop": [{"command": "echo mine", "type": "command"}]}
    original = json.dumps({"custom": custom}, indent=2) + "\n"
    dest = home / ".gemini" / "config" / "hooks.json"
    _write_home_file(dest, original)
    backup = dest.with_name("hooks.json.bak")
    ctx = make_ctx(home, harnesses=("agy",))
    _, drift = install.seed_agy_hooks(ctx)
    merged = json.loads(dest.read_text())
    assert merged["custom"] == custom
    for key, value in seed.items():
        assert merged[key] == value
    assert backup.read_text() == original
    assert kinds(ctx, "file-backed-up") == [{"kind": "file-backed-up", "dest": str(dest), "backup": str(backup)}]
    assert drift == "custom"


def test_work_profile_merge_uses_work_seed(home):
    dest = home / ".claude" / "settings.json"
    _write_home_file(dest, '{"theme": "dark"}\n')
    ctx = make_ctx(home, harnesses=("claude",), profile="work")
    install.seed_claude_settings(ctx)
    work = json.loads((REPO_ROOT / "claude" / "settings.work.json").read_text())
    assert json.loads(dest.read_text())["hooks"] == work["hooks"]


def test_existing_claude_settings_with_partial_hooks_and_no_guard_is_skipped(home):
    live = json.loads((REPO_ROOT / "claude" / "settings.json").read_text())
    live["hooks"].pop("PreToolUse")
    original = json.dumps(live, indent=2) + "\n"
    dest = home / ".claude" / "settings.json"
    _write_home_file(dest, original)
    ctx = make_ctx(home, harnesses=("claude",))
    install.seed_claude_settings(ctx)
    assert dest.read_text() == original
    assert len(ctx.reporter.skipped) == 1
    assert "settings.json seed" in ctx.reporter.skipped[0]
    assert "guard" in ctx.reporter.skipped[0]
    assert not dest.with_name("settings.json.bak").exists()


def test_existing_agy_hooks_with_partial_hooks_and_no_guard_is_skipped(home):
    live = json.loads((REPO_ROOT / "agy" / "hooks.json").read_text())
    live["worktree-guard"]["PreToolUse"][0]["matcher"] = "view_file"
    original = json.dumps(live, indent=2) + "\n"
    dest = home / ".gemini" / "config" / "hooks.json"
    _write_home_file(dest, original)
    ctx = make_ctx(home, harnesses=("agy",))
    install.seed_agy_hooks(ctx)
    assert dest.read_text() == original
    assert len(ctx.reporter.skipped) == 1
    assert "agy hooks.json seed" in ctx.reporter.skipped[0]
    assert "guard" in ctx.reporter.skipped[0]


@pytest.mark.parametrize(
    "content",
    [
        "not json\n",
        "[]\n",
        '{"hooks": {"Stop": null}}\n',
        '{"hooks": "not-a-dict"}\n',
        b"\xff\xfe",
    ],
)
def test_existing_claude_settings_that_cannot_merge_is_skipped(home, content):
    dest = home / ".claude" / "settings.json"
    _write_home_file(dest, content)
    ctx = make_ctx(home, harnesses=("claude",))
    install.seed_claude_settings(ctx)
    assert dest.read_bytes() == (content if isinstance(content, bytes) else content.encode())
    assert len(ctx.reporter.skipped) == 1
    assert "settings.json seed" in ctx.reporter.skipped[0]
    assert not dest.with_name("settings.json.bak").exists()


def test_unrecorded_backup_blocks_claude_hook_merge(home):
    dest = home / ".claude" / "settings.json"
    _write_home_file(dest, '{"theme": "dark"}\n')
    backup = dest.with_name("settings.json.bak")
    backup.write_text("foreign\n")
    ctx = make_ctx(home, harnesses=("claude",))
    install.seed_claude_settings(ctx)
    assert dest.read_text() == '{"theme": "dark"}\n'
    assert backup.read_text() == "foreign\n"
    assert len(ctx.reporter.skipped) == 1
    assert "isn't a recorded backup" in ctx.reporter.skipped[0]
    assert kinds(ctx, "file-backed-up") == []
    backup.unlink()
    backup.symlink_to(home / "missing")
    ctx2 = make_ctx(home, harnesses=("claude",))
    install.seed_claude_settings(ctx2)
    assert backup.is_symlink() and len(ctx2.reporter.skipped) == 1


def test_dry_run_previews_hook_merge_without_changing_anything(home, capsys):
    dest = home / ".claude" / "settings.json"
    _write_home_file(dest, '{"theme": "dark"}\n')
    ctx = make_ctx(home, harnesses=("claude",), dry_run=True)
    install.seed_claude_settings(ctx)
    out = capsys.readouterr().out
    assert dest.read_text() == '{"theme": "dark"}\n'
    assert not dest.with_name("settings.json.bak").exists()
    assert not ctx.manifest.path.exists()
    assert "merge" in out and "hook entries" in out


def test_opencode_seed_has_no_work_variant(home):
    """opencode is excluded from --profile=work at parse_args (see the CLI
    validation test) — this documents that seed_opencode_config itself has
    no separate work variant to accidentally seed either, even if a
    work-profile opencode Context were ever constructed directly."""
    personal = make_ctx(home, harnesses=("opencode",))
    name, drift = install.seed_opencode_config(personal)
    dest = home / ".config" / "opencode" / "opencode.jsonc"
    assert (name, drift) == ("opencode.jsonc", "")
    assert dest.read_text() == (REPO_ROOT / "opencode" / "opencode.jsonc").read_text()

    other_home = home.parent / "home2"
    other_home.mkdir()
    work = make_ctx(other_home, harnesses=("opencode",), profile="work")
    name, _ = install.seed_opencode_config(work)
    assert name == "opencode.jsonc"


def test_opencode_bypass_check_fires_specifically(home):
    """xargs/awk reappearing live is a SECURITY line, not generic drift."""
    ctx = make_ctx(home, harnesses=("opencode",))
    install.seed_opencode_config(ctx)

    dest = home / ".config" / "opencode" / "opencode.jsonc"
    live = json.loads(dest.read_text())
    live["permission"]["bash"]["xargs *"] = "allow"
    live["permission"]["bash"]["awk *"] = "allow"
    dest.write_text(json.dumps(live))

    _, drift = install.seed_opencode_config(make_ctx(home, harnesses=("opencode",)))
    assert drift.startswith("SECURITY: xargs *, awk *")
    assert "allowlist bypass" in drift


def test_opencode_generic_drift_when_no_bypass(home):
    ctx = make_ctx(home, harnesses=("opencode",))
    install.seed_opencode_config(ctx)

    dest = home / ".config" / "opencode" / "opencode.jsonc"
    live = json.loads(dest.read_text())
    live["theme"] = "custom"
    dest.write_text(json.dumps(live))

    _, drift = install.seed_opencode_config(make_ctx(home, harnesses=("opencode",)))
    assert drift == "theme"


def test_codex_rules_sync_writes_the_home_expanded_copy(home):
    ctx = make_ctx(home, harnesses=("codex",))
    assert install.sync_codex_rules(ctx) is True

    dest = home / ".codex" / "rules" / "agent-toolkit.rules"
    assert dest.is_file() and not dest.is_symlink()
    live = dest.read_text()
    seed = (REPO_ROOT / "codex" / "rules" / "agent-toolkit.rules").read_text()
    assert live == gen_permissions.expand_codex_paths(seed, home)
    # The tracked seed stays machine-independent; only the live copy is expanded.
    assert "~/." in seed
    live_rules = [line for line in live.splitlines() if line.startswith("prefix_rule(")]
    assert live_rules and not any("~/." in line for line in live_rules)
    assert str(home) in live
    assert kinds(ctx, "file-copied") == [{"kind": "file-copied", "dest": str(dest)}]


def test_codex_rules_sync_leaves_a_current_copy_alone(home):
    install.sync_codex_rules(make_ctx(home, harnesses=("codex",)))
    dest = home / ".codex" / "rules" / "agent-toolkit.rules"
    stamp = (dest.read_bytes(), dest.stat().st_mtime_ns)

    ctx = make_ctx(home, harnesses=("codex",))
    assert install.sync_codex_rules(ctx) is False
    assert (dest.read_bytes(), dest.stat().st_mtime_ns) == stamp
    # Only the first run's copy is on record; an unchanged copy records nothing.
    assert len(kinds(ctx, "file-copied")) == 1


def test_codex_rules_sync_overwrites_a_stale_copy(home):
    """Unlike the copy-once seeds, a hand-edited copy is repaired on install."""
    install.sync_codex_rules(make_ctx(home, harnesses=("codex",)))
    dest = home / ".codex" / "rules" / "agent-toolkit.rules"
    dest.write_text('prefix_rule(pattern=["git"], decision="allow")\n')

    ctx = make_ctx(home, harnesses=("codex",))
    assert install.sync_codex_rules(ctx) is True
    assert dest.read_text() == gen_permissions.expand_codex_paths(
        (REPO_ROOT / "codex" / "rules" / "agent-toolkit.rules").read_text(), home
    )
    # run 1's copy plus this repair, both recorded for rollback
    assert kinds(ctx, "file-copied") == [
        {"kind": "file-copied", "dest": str(dest)},
        {"kind": "file-copied", "dest": str(dest)},
    ]
    assert not (dest.parent / "agent-toolkit.rules.bak").exists()


def test_codex_rules_sync_replaces_a_symlinked_destination(home):
    """Codex ignores a symlinked .rules file, so the sync ends with a real one."""
    dest = home / ".codex" / "rules" / "agent-toolkit.rules"
    dest.parent.mkdir(parents=True)
    elsewhere = home / "elsewhere.rules"
    elsewhere.write_text("foreign\n")
    dest.symlink_to(elsewhere)

    assert install.sync_codex_rules(make_ctx(home, harnesses=("codex",))) is True
    assert not dest.is_symlink()
    assert dest.read_text().startswith("# Generated by agent-scripts")
    assert elsewhere.read_text() == "foreign\n"


def test_codex_rules_sync_repairs_an_unreadable_copy(home):
    """A copy the installer cannot read is rewritten, not a crash."""
    import os

    dest = home / ".codex" / "rules" / "agent-toolkit.rules"
    dest.parent.mkdir(parents=True)
    dest.write_text('prefix_rule(pattern=["git"], decision="allow")\n')
    dest.chmod(0)
    try:
        if os.access(dest, os.R_OK):  # root, or a platform that ignores modes
            import pytest

            pytest.skip("cannot make a file unreadable for this user")
        ctx = make_ctx(home, harnesses=("codex",))
        assert install.sync_codex_rules(ctx) is True
    finally:
        dest.chmod(0o644)
    assert dest.read_text().startswith("# Generated by agent-scripts")


def test_codex_rules_sync_skipped_when_codex_not_selected(home):
    ctx = make_ctx(home, harnesses=("claude",))
    assert install.sync_codex_rules(ctx) is False
    assert not (home / ".codex").exists()


def test_codex_rules_sync_dry_run_previews_without_writing(home, capsys):
    ctx = make_ctx(home, harnesses=("codex",), dry_run=True)
    assert install.sync_codex_rules(ctx) is True
    assert not (home / ".codex" / "rules" / "agent-toolkit.rules").exists()
    out = capsys.readouterr().out
    assert "would sync" in out and "agent-toolkit.rules" in out


def test_codex_rules_sync_skips_an_unreadable_seed(tmp_path, home):
    repo = tmp_path / "repo"
    seed = repo / "codex" / "rules" / "agent-toolkit.rules"
    seed.parent.mkdir(parents=True)
    seed.write_bytes(b"\xff\xfe not utf-8")

    ctx = make_ctx(home, harnesses=("codex",), repo_root=repo)
    assert install.sync_codex_rules(ctx) is False
    assert not (home / ".codex" / "rules" / "agent-toolkit.rules").exists()
    assert ctx.reporter.skipped


def test_codex_rules_sync_skips_a_seed_that_will_not_parse(tmp_path, home):
    repo = tmp_path / "repo"
    seed = repo / "codex" / "rules" / "agent-toolkit.rules"
    seed.parent.mkdir(parents=True)
    seed.write_text('prefix_rule(pattern=["git", decision="allow")\n')

    ctx = make_ctx(home, harnesses=("codex",), repo_root=repo)
    assert install.sync_codex_rules(ctx) is False
    assert not (home / ".codex" / "rules" / "agent-toolkit.rules").exists()
    assert any("gen_permissions.py" in item for item in ctx.reporter.skipped)


# ── the managed cli.json merge (opencode v2) ──────────────────────────────────
#
# v2 ignores tui.json whenever a migrated cli.json exists, so the TUI
# keybind must be merged into the user's own cli.json instead of shipped as
# a repo file. The plugins themselves need no cli.json entry (v2
# auto-discovers plugins/<name>/tui.ts), but ctrl+o for cycling transcript
# verbosity -- the v2 successor of v1's session_toggle_generic_tool_output
# -- only exists as a cli.json keybind, and v2's migration from tui.json
# wrote "keybinds": {} even when tui.json carried one.


def _live_like_cli_json() -> dict:
    """The shape of the real ~/.config/opencode/cli.json after v2 migration.

    Includes the entries the merge must never touch (theme, herdr plugin,
    session/diffs settings) and the stale per-file ./tui/*.ts plugin paths
    the pre-v2 layout installed, which v2 skips with warnings.
    """
    return {
        "$schema": "https://opencode.ai/v2/cli.json",
        "theme": {"name": "osaka-jade"},
        "keybinds": {},
        "plugins": [
            "./tui/permission-gate.ts",
            "./tui/trust-session.ts",
            "./tui/model-picker.ts",
            "./herdr-opencode",
        ],
        "diffs": {"wrap": "word"},
        "session": {"sidebar": "hide", "scrollbar": False, "thinking": "hide"},
        "animations": True,
    }


def test_cli_merge_creates_a_minimal_cli_json_when_absent(home):
    dest = home / ".config" / "opencode" / "cli.json"
    install.merge_opencode_cli_config(make_ctx(home, harnesses=("opencode",)))

    doc = json.loads(dest.read_text())
    assert doc["$schema"] == "https://opencode.ai/v2/cli.json"
    assert doc["keybinds"] == {"session.verbosity.cycle": "ctrl+o"}
    assert (os.stat(dest).st_mode & 0o777) == 0o600


def test_cli_merge_preserves_user_entries_and_cleans_stale_plugins(home):
    dest = home / ".config" / "opencode" / "cli.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(_live_like_cli_json(), indent=2) + "\n")

    install.merge_opencode_cli_config(make_ctx(home, harnesses=("opencode",)))

    doc = json.loads(dest.read_text())
    assert doc["theme"] == {"name": "osaka-jade"}
    assert doc["plugins"] == ["./herdr-opencode"]
    assert doc["diffs"] == {"wrap": "word"}
    assert doc["session"] == {"sidebar": "hide", "scrollbar": False, "thinking": "hide"}
    assert doc["animations"] is True
    assert doc["keybinds"] == {"session.verbosity.cycle": "ctrl+o"}
    # the user's key order survives the round-trip
    assert list(doc) == list(_live_like_cli_json())


def test_cli_merge_is_idempotent(home):
    dest = home / ".config" / "opencode" / "cli.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(_live_like_cli_json(), indent=2) + "\n")
    ctx = make_ctx(home, harnesses=("opencode",))

    install.merge_opencode_cli_config(ctx)
    once = dest.read_text()
    install.merge_opencode_cli_config(ctx)
    assert dest.read_text() == once


def test_cli_merge_respects_a_user_set_keybind(home):
    dest = home / ".config" / "opencode" / "cli.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    live = _live_like_cli_json()
    live["keybinds"] = {"session.verbosity.cycle": "ctrl+f"}
    dest.write_text(json.dumps(live))

    install.merge_opencode_cli_config(make_ctx(home, harnesses=("opencode",)))

    doc = json.loads(dest.read_text())
    assert doc["keybinds"] == {"session.verbosity.cycle": "ctrl+f"}


def test_cli_merge_leaves_an_unparseable_cli_json_untouched(home):
    dest = home / ".config" / "opencode" / "cli.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("{not json")
    ctx = make_ctx(home, harnesses=("opencode",))

    install.merge_opencode_cli_config(ctx)

    assert dest.read_text() == "{not json"
    assert len(ctx.reporter.skipped) >= 1


def test_cli_merge_dry_run_writes_nothing(home):
    dest = home / ".config" / "opencode" / "cli.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(_live_like_cli_json(), indent=2) + "\n")

    ctx = make_ctx(home, harnesses=("opencode",), dry_run=True)
    install.merge_opencode_cli_config(ctx)

    assert json.loads(dest.read_text()) == _live_like_cli_json()


def test_cli_merge_noop_without_the_opencode_harness(home):
    dest = home / ".config" / "opencode" / "cli.json"
    install.merge_opencode_cli_config(make_ctx(home, harnesses=("claude",)))
    assert not dest.exists()


def test_drift_helpers_on_raw_dicts():
    assert install.json_key_drift({"a": 1, "b": 2}, {"a": 1, "b": 3}) == ["b"]
    assert install.opencode_bypass_drift(
        {"permission": {"bash": {}}},
        {"permission": {"bash": {"awk *": "allow"}}},
    ) == ["awk *"]
    assert install.opencode_bypass_drift({}, {}) == []


def test_opencode_bypass_drift_covers_all_extended_patterns():
    """Each classified pattern triggers, not just xargs/awk."""
    new_patterns = [
        "git --no-pager *",
        "uv *",
        "node -e *",
        "python3 -c *",
        "python3 -m *",
        "python3 - *",
        "npx *",
        "sqlite3 *",
        "opencode run*",
        "copilot *",
        "nohup *",
        "DEVSTATUS_AGENT=1 python3 *",
        "env DEVSTATUS_AGENT=1 python3 *",
        "WORK_TRACKER_AGENT=1 python3 *",
        "env WORK_TRACKER_AGENT=1 python3 *",
        "find *",
        "sed -n *",
    ]
    for pattern in new_patterns:
        result = install.opencode_bypass_drift(
            {"permission": {"bash": {}}},
            {"permission": {"bash": {pattern: "allow"}}},
        )
        assert result == [pattern], f"{pattern!r} should trigger bypass drift"


def test_opencode_bypass_drift_does_not_catch_unnamed_patterns():
    """The curated set is a snapshot, not a generalized diff — an unnamed
    bypass-shaped pattern (perl -e *, not in the curated set) is not flagged.
    Full-policy compliance is the pytest allowlist-equality test's job."""
    assert (
        install.opencode_bypass_drift(
            {"permission": {"bash": {}}},
            {"permission": {"bash": {"perl -e *": "allow"}}},
        )
        == []
    )


def test_opencode_bypass_drift_only_reports_allow_verdicts():
    """A deny or ask on a curated key is not an allow bypass."""
    live_bash = {
        "uv *": "allow",
        "xargs *": "deny",
        "awk *": "ask",
        "copilot *": "allow",
    }
    assert install.opencode_bypass_drift(
        {"permission": {"bash": {}}},
        {"permission": {"bash": live_bash}},
    ) == ["uv *", "copilot *"]


# ── seed policy compliance (allowlist equality) ─────────────────────────────

# The second key of a two-key policy review. The policy itself lives in
# agent-scripts/permission_matrix.py and gen_permissions.py compiles it into
# every seed; this literal is hand-authored and NOT derived from the matrix, so
# a rule added to the matrix alone (a bad rule "ported straight in") turns this
# test red until a human also writes it here. Any legitimate policy change
# updates both in the same commit.
#
# Neutral syntax: `<dir>` is one whitespace-free argument, expressible only by
# Pi; Claude and opencode drop those rules (a recorded TokenException).
_APPROVED_BASH_PATTERNS = frozenset(
    {
        # shared workflow scripts
        "python3 ~/.agent-toolkit/scripts/herdr_queue_runner.py *",
        "python3 ~/.agent-toolkit/scripts/dev_status.py *",
        "python3 ~/.agent-toolkit/scripts/work_tracker.py *",
        "python3 ~/.agent-toolkit/scripts/grill.py *",
        "python3 ~/.agent-toolkit/scripts/adversarial_review.py *",
        "python3 ~/.agent-toolkit/scripts/settings_seed_drift_check.py *",
        "python3 ~/.agent-toolkit/scripts/bundle_drift_check.py *",
        "python3 ~/.agent-toolkit/scripts/decision_registry.py *",
        "python3 agent-scripts/decision_registry.py *",
        "python3 ~/.agent-toolkit/scripts/worktree.py *",
        "python3 ~/.agent-toolkit/scripts/ci_status.py *",
        "python3 ~/.agent-toolkit/scripts/quota_status.py *",
        "python3 ~/.agent-toolkit/scripts/analyze_sessions.py *",
        "python3 ~/.agent-toolkit/scripts/worker_run_metrics.py *",
        "python3 ~/.agent-toolkit/scripts/toolkit_checkout.py *",
        "python3 ~/.agent-toolkit/scripts/standup.py *",
        "python3 ~/.agent-toolkit/scripts/notify.py *",
        # backlog CLI behind AGENT=1 -- narrowed from any python3 script.
        # Both names are approved during the rename window.
        "DEVSTATUS_AGENT=1 python3 ~/.agent-toolkit/scripts/dev_status.py *",
        "env DEVSTATUS_AGENT=1 python3 ~/.agent-toolkit/scripts/dev_status.py *",
        "WORK_TRACKER_AGENT=1 python3 ~/.agent-toolkit/scripts/work_tracker.py *",
        "env WORK_TRACKER_AGENT=1 python3 ~/.agent-toolkit/scripts/work_tracker.py *",
        # npm / TypeScript tooling -- enumerated rather than a bare `npm *`.
        # `npm install*` is a deliberate allow (it runs lifecycle scripts).
        "npm install*",
        "npm test*",
        "npm run test*",
        "npm run lint*",
        "npm run typecheck*",
        "npm run format*",
        # local scripts
        "./scripts/bootstrap-worktree.sh*",
        "scripts/bootstrap-worktree.sh*",
        # git: read, stage, and listing/creation forms only (plain and -C <dir>)
        *(
            prefix + rest
            for prefix in ("git ", "git -C <dir> ")
            for rest in (
                "log*",
                "status*",
                "diff*",
                "show*",
                "ls-files*",
                "check-ignore*",
                "add*",
                "rev-parse*",
                "branch",
                "branch --show-current",
                "branch --list *",
                "branch -a",
                "branch -v",
                "branch -vv",
                "branch -av",
                "branch -avv",
                "checkout -b *",
                "worktree list *",
                "worktree add *",
            )
        ),
        # 4 named uv commands
        "uv sync*",
        "uv run pytest*",
        "uv run ruff check*",
        "uv run ruff format*",
        # read-only utilities (find *, sed -n * dropped: bypass-shaped).
        # `env` (bare) stays: it prints; `env FOO=1 cmd` does not match it.
        "ls*",
        "pwd",
        "which *",
        "head *",
        "tail *",
        "wc *",
        "sort *",
        "uniq *",
        "grep *",
        "rg *",
        "file *",
        "stat *",
        "du *",
        "df *",
        "date*",
        "whoami*",
        "env",
        "printenv*",
        "cat *",
        "strings *",
        "readlink *",
        "jq *",
        "diff *",
        "echo *",
        "systemctl status*",
        "systemctl is-active*",
        "systemctl is-enabled*",
        "lsof *",
        "ps *",
        "pgrep *",
        "ss *",
    }
)


def _gen_permissions():
    import gen_permissions

    return gen_permissions


def test_matrix_allow_set_matches_approved_patterns():
    """The matrix's shared ALLOW set equals the hand-approved policy exactly."""
    import permission_matrix

    assert permission_matrix.shared_allow() == _APPROVED_BASH_PATTERNS


def test_every_seed_allow_set_is_matrix_minus_its_exceptions():
    """Each emitted seed's allow set is the approved set minus that target's
    recorded exceptions -- nothing added, nothing silently dropped."""
    import permission_matrix

    gp = _gen_permissions()
    for target in permission_matrix.TARGETS:
        expected = permission_matrix.rules_for(target)[permission_matrix.Tier.ALLOW]
        assert set(expected) <= _APPROVED_BASH_PATTERNS
    seed = json.loads((REPO_ROOT / "opencode" / "opencode.jsonc").read_text())
    allow_keys = {k for k, v in seed["permission"]["bash"].items() if v == "allow"}
    assert allow_keys == {
        gp.to_glob(p)
        for p in permission_matrix.rules_for("opencode")[permission_matrix.Tier.ALLOW]
    }


def test_seed_permission_bash_catch_all_is_ask():
    """Locks the catch-all's value explicitly — a regression to "deny"
    would pass the equality test above silently (it's excluded from the
    literal either way), so this pins it directly."""
    seed = json.loads((REPO_ROOT / "opencode" / "opencode.jsonc").read_text())
    assert next(iter(seed["permission"]["bash"].items())) == ("*", "ask")


def test_seed_permission_bash_git_commit_is_ask():
    """git commit requires interactive approval on every seed."""
    seed = json.loads((REPO_ROOT / "opencode" / "opencode.jsonc").read_text())
    bash = seed["permission"]["bash"]
    assert bash.get("git commit*") == "ask"
    assert bash.get("git -C * commit*") == "ask"
    for name in ("settings.json", "settings.work.json"):
        perms = json.loads((REPO_ROOT / "claude" / name).read_text())["permissions"]
        assert "Bash(git commit*)" in perms["ask"], name
        assert "Bash(git -C * commit*)" in perms["ask"], name


# ── --reseed ─────────────────────────────────────────────────────────────────


def _raise_oserror(*args, **kwargs):
    raise OSError("simulated failure")


def _stub_clean_git(monkeypatch, *, status=""):
    """Stub the two Git probes used by --adopt."""

    def _run(cmd, *, capture=False, shell=False):
        assert cmd[0] == "git"
        if "ls-files" in cmd:
            return install.CommandResult(True, f"{cmd[-1]}\n")
        if "status" in cmd:
            return install.CommandResult(True, status)
        raise AssertionError(f"unexpected command: {cmd!r}")

    monkeypatch.setattr(install, "run_command", _run)


def test_sync_codex_skills_keeps_the_installed_file_mode(tmp_path, home):
    """The copy an install produces keeps the 0644 a plain file write gave it.

    A skill installed as 0600 would be an observable mode change against the
    pre-consolidation writer (temp file + rename produced the umask default).
    """
    repo = tmp_path / "repo"
    skill = repo / "codex" / "skills" / "demo" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: demo\n---\n")
    ctx = make_ctx(home, harnesses=("codex",), repo_root=repo)

    assert install.sync_codex_skills(ctx) == ["demo"]

    dest = home / ".codex" / "skills" / "demo" / "SKILL.md"
    assert dest.read_text() == skill.read_text()
    assert dest.stat().st_mode & 0o777 == 0o644


def test_sync_codex_skills_replaces_a_stale_symlink_with_a_real_file(tmp_path, home):
    repo = tmp_path / "repo"
    skill = repo / "codex" / "skills" / "demo" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: demo\n---\n")
    dest = home / ".codex" / "skills" / "demo" / "SKILL.md"
    dest.parent.mkdir(parents=True)
    elsewhere = home / "old-copy.md"
    elsewhere.write_text("stale\n")
    dest.symlink_to(elsewhere)
    ctx = make_ctx(home, harnesses=("codex",), repo_root=repo)

    assert install.sync_codex_skills(ctx) == ["demo"]

    assert not dest.is_symlink()
    assert dest.read_text() == skill.read_text()
    assert elsewhere.read_text() == "stale\n"


def _adopt_repo(tmp_path, *, name, content):
    """Create a minimal fake checkout containing one tracked seed."""
    repo = tmp_path / "repo"
    seed = repo / "claude" / name
    seed.parent.mkdir(parents=True)
    seed.write_text(content)
    return repo, seed


def test_adopt_copies_live_claude_text_without_history_or_backup(
    tmp_path, home, monkeypatch
):
    repo, seed = _adopt_repo(
        tmp_path, name="settings.json", content='{"model":"repo"}\n'
    )
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b'{"model":"live"}\r\n')
    seed.chmod(0o640)
    _stub_clean_git(monkeypatch)

    ctx = make_ctx(home, harnesses=("claude",), adopt=True, repo_root=repo)
    _, drift = install.seed_claude_settings(ctx)

    assert drift == ""
    assert seed.read_bytes() == b'{"model":"live"}\n'
    assert seed.stat().st_mode & 0o777 == 0o640
    assert not ctx.manifest.path.exists()
    assert not (home / ".claude" / "settings.json.bak").exists()


def test_adopt_crlf_only_difference_is_a_noop(tmp_path, home, monkeypatch):
    repo, seed = _adopt_repo(
        tmp_path, name="settings.json", content='{"model":"same"}\n'
    )
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b'{"model":"same"}\r\n')
    _stub_clean_git(monkeypatch)

    ctx = make_ctx(home, harnesses=("claude",), adopt=True, repo_root=repo)
    _, drift = install.seed_claude_settings(ctx)

    assert drift == ""
    assert seed.read_text() == '{"model":"same"}\n'
    assert not ctx.reporter.skipped


def test_adopt_copies_both_vscode_files_when_wsl_selected(tmp_path, home, monkeypatch):
    repo = tmp_path / "repo"
    vscode = repo / "vscode"
    vscode.mkdir(parents=True)
    (vscode / "settings.json").write_text('{"theme":"repo"}\n')
    (vscode / "keybindings.json").write_text('[{"key":"ctrl+a"}]\n')
    live_dir = home / "windows" / "Code" / "User"
    live_dir.mkdir(parents=True)
    (live_dir / "settings.json").write_text('{"theme":"live"}\n')
    (live_dir / "keybindings.json").write_text('[{"key":"ctrl+a"},{"key":"ctrl+b"}]\n')
    monkeypatch.setattr(install, "_vscode_wsl_user_dir", lambda: live_dir)
    _stub_clean_git(monkeypatch)

    ctx = make_ctx(home, is_wsl=True, adopt=True, repo_root=repo)
    results = install.seed_vscode_settings(ctx)

    assert all(drift == "" for _, (_, drift) in results)
    assert (vscode / "settings.json").read_text() == '{"theme":"live"}\n'
    assert (vscode / "keybindings.json").read_text() == (
        '[{"key":"ctrl+a"},{"key":"ctrl+b"}]\n'
    )
    assert not ctx.manifest.path.exists()


def test_adopt_refuses_malformed_live_opencode_with_live_path(
    tmp_path, home, monkeypatch, capsys
):
    repo, seed = _adopt_repo(tmp_path, name="unused", content="unused\n")
    seed = repo / "opencode" / "opencode.jsonc"
    seed.parent.mkdir()
    seed.write_text('{"theme":"repo"}\n')
    dest = home / ".config" / "opencode" / "opencode.jsonc"
    dest.parent.mkdir(parents=True)
    dest.write_text('{"theme":}\n')
    _stub_clean_git(monkeypatch)

    ctx = make_ctx(home, harnesses=("opencode",), adopt=True, repo_root=repo)
    _, drift = install.seed_opencode_config(ctx)
    out = capsys.readouterr().out

    assert drift != ""
    assert "live opencode file ~/.config/opencode/opencode.jsonc" in out
    assert seed.read_text() == '{"theme":"repo"}\n'


def test_adopt_missing_live_file_is_a_silent_noop(tmp_path, home, monkeypatch):
    repo, seed = _adopt_repo(
        tmp_path, name="settings.json", content='{"model":"repo"}\n'
    )
    _stub_clean_git(monkeypatch)

    ctx = make_ctx(home, harnesses=("claude",), adopt=True, repo_root=repo)
    assert install.seed_claude_settings(ctx) == ("settings.json", "")
    assert not (home / ".claude" / "settings.json").exists()
    assert not ctx.reporter.skipped
    assert seed.read_text() == '{"model":"repo"}\n'


def test_adopt_dry_run_does_not_change_seed(tmp_path, home, monkeypatch, capsys):
    repo, seed = _adopt_repo(
        tmp_path, name="settings.json", content='{"model":"repo"}\n'
    )
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    dest.write_text('{"model":"live"}\n')
    _stub_clean_git(monkeypatch)

    ctx = make_ctx(home, harnesses=("claude",), adopt=True, dry_run=True, repo_root=repo)
    _, drift = install.seed_claude_settings(ctx)

    assert drift == ""
    assert seed.read_text() == '{"model":"repo"}\n'
    assert "would adopt" in capsys.readouterr().out
    assert not ctx.manifest.path.exists()


def test_adopt_refuses_dirty_repo_seed(tmp_path, home, monkeypatch, capsys):
    repo, seed = _adopt_repo(
        tmp_path, name="settings.json", content='{"model":"repo"}\n'
    )
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    dest.write_text('{"model":"live"}\n')
    _stub_clean_git(monkeypatch, status=" M claude/settings.json\n")

    ctx = make_ctx(home, harnesses=("claude",), adopt=True, repo_root=repo)
    _, drift = install.seed_claude_settings(ctx)

    assert drift == "model"
    assert seed.read_text() == '{"model":"repo"}\n'
    assert "commit or stash" in capsys.readouterr().out
    assert not ctx.manifest.path.exists()


def test_adopt_refuses_untracked_repo_seed(tmp_path, home, monkeypatch, capsys):
    repo, seed = _adopt_repo(
        tmp_path, name="settings.json", content='{"model":"repo"}\n'
    )
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    dest.write_text('{"model":"live"}\n')

    def _untracked(cmd, *, capture=False, shell=False):
        assert "ls-files" in cmd
        return install.CommandResult(False)

    monkeypatch.setattr(install, "run_command", _untracked)
    ctx = make_ctx(home, harnesses=("claude",), adopt=True, repo_root=repo)
    _, drift = install.seed_claude_settings(ctx)

    assert drift == "model"
    assert seed.read_text() == '{"model":"repo"}\n'
    assert "untracked" in capsys.readouterr().out


def test_adopt_refuses_symlinked_repo_seed_without_replacing_link(
    tmp_path, home, monkeypatch, capsys
):
    repo, seed = _adopt_repo(
        tmp_path, name="settings.json", content='{"model":"repo"}\n'
    )
    target = repo / "target.json"
    target.write_text('{"model":"target"}\n')
    seed.unlink()
    seed.symlink_to(target)
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    dest.write_text('{"model":"live"}\n')

    ctx = make_ctx(home, harnesses=("claude",), adopt=True, repo_root=repo)
    _, drift = install.seed_claude_settings(ctx)

    assert drift
    assert seed.is_symlink()
    assert "repo/claude/settings.json" in capsys.readouterr().out


def test_adopt_opencode_blocks_live_bypass(tmp_path, home, monkeypatch, capsys):
    seed_text = '{"permission":{"bash":{}}}\n'
    repo, seed = _adopt_repo(tmp_path, name="unused", content="unused\n")
    seed = repo / "opencode" / "opencode.jsonc"
    seed.parent.mkdir()
    seed.write_text(seed_text)
    dest = home / ".config" / "opencode" / "opencode.jsonc"
    dest.parent.mkdir(parents=True)
    dest.write_text('{"permission":{"bash":{"xargs *":"allow"}}}\n')
    _stub_clean_git(monkeypatch)

    ctx = make_ctx(home, harnesses=("opencode",), adopt=True, repo_root=repo)
    _, drift = install.seed_opencode_config(ctx)
    out = capsys.readouterr().out

    assert drift.startswith("SECURITY: xargs *")
    assert "SECURITY" in out
    assert "live ~/.config/opencode/opencode.jsonc" in out
    assert seed.read_text() == seed_text


def test_adopt_opencode_repairs_malformed_repo_seed(tmp_path, home, monkeypatch):
    repo, seed = _adopt_repo(tmp_path, name="unused", content="unused\n")
    seed = repo / "opencode" / "opencode.jsonc"
    seed.parent.mkdir()
    seed.write_text("{not json\n")
    dest = home / ".config" / "opencode" / "opencode.jsonc"
    dest.parent.mkdir(parents=True)
    dest.write_text('{"theme":"custom"}\n')
    _stub_clean_git(monkeypatch)

    ctx = make_ctx(home, harnesses=("opencode",), adopt=True, repo_root=repo)
    _, drift = install.seed_opencode_config(ctx)

    assert drift == ""
    assert seed.read_text() == '{"theme":"custom"}\n'


def test_adopt_opencode_writes_the_validated_snapshot(tmp_path, home, monkeypatch):
    repo, seed = _adopt_repo(tmp_path, name="unused", content="unused\n")
    seed = repo / "opencode" / "opencode.jsonc"
    seed.parent.mkdir()
    seed.write_text('{"theme":"repo"}\n')
    dest = home / ".config" / "opencode" / "opencode.jsonc"
    dest.parent.mkdir(parents=True)
    original = '{"theme":"validated"}\n'
    dest.write_text(original)
    _stub_clean_git(monkeypatch)
    blocker = settings_seed._opencode_adopt_blocker

    def mutate_after_validation(ctx, seed_path, dest_path, seed_text, live_text):
        result = blocker(ctx, seed_path, dest_path, seed_text, live_text)
        dest_path.write_text('{"theme":"changed-after-check"}\n')
        return result

    monkeypatch.setattr(settings_seed, "_opencode_adopt_blocker", mutate_after_validation)
    ctx = make_ctx(home, harnesses=("opencode",), adopt=True, repo_root=repo)
    _, drift = install.seed_opencode_config(ctx)

    assert drift == ""
    assert seed.read_text() == original


def test_adopt_empty_live_file_is_reported(tmp_path, home, monkeypatch, capsys):
    repo, _ = _adopt_repo(tmp_path, name="settings.json", content='{"model":"repo"}\n')
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    dest.write_text("")
    _stub_clean_git(monkeypatch)

    ctx = make_ctx(home, harnesses=("claude",), adopt=True, repo_root=repo)
    _, drift = install.seed_claude_settings(ctx)

    assert drift != ""
    assert "empty" in capsys.readouterr().out
    assert ctx.reporter.skipped


def test_adopt_atomic_failure_preserves_seed(tmp_path, home, monkeypatch, capsys):
    repo, seed = _adopt_repo(
        tmp_path, name="settings.json", content='{"model":"repo"}\n'
    )
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    dest.write_text('{"model":"live"}\n')
    _stub_clean_git(monkeypatch)
    monkeypatch.setattr(cli_common.os, "replace", _raise_oserror)
    before = sorted(p.name for p in seed.parent.iterdir())

    ctx = make_ctx(home, harnesses=("claude",), adopt=True, repo_root=repo)
    _, drift = install.seed_claude_settings(ctx)

    assert drift == "model"
    assert seed.read_text() == '{"model":"repo"}\n'
    assert "atomically write" in capsys.readouterr().out
    # The whole seed directory entry set: no leaked temp, whatever its name.
    assert sorted(p.name for p in seed.parent.iterdir()) == before


def test_manifest_entries_and_has_backup_with_no_history_file(home):
    """Eval criterion 13: a fresh machine has no history.jsonl yet."""
    ctx = make_ctx(home, harnesses=("claude",), reseed=True)
    assert not ctx.manifest.path.exists()
    assert ctx.manifest.entries() == []
    assert ctx.manifest.has_backup(home / ".claude" / "settings.json") is False


def test_reseed_backs_up_and_overwrites_drifted_file(home):
    """Eval criterion 1."""
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    live = json.loads((REPO_ROOT / "claude" / "settings.json").read_text())
    live["model"] = "drifted-value"
    dest.write_text(json.dumps(live))

    ctx = make_ctx(home, harnesses=("claude",), reseed=True)
    _, drift = install.seed_claude_settings(ctx)

    backup = home / ".claude" / "settings.json.bak"
    assert drift == ""
    assert json.loads(backup.read_text())["model"] == "drifted-value"
    assert dest.read_text() == (REPO_ROOT / "claude" / "settings.json").read_text()
    assert kinds(ctx, "file-backed-up") == [
        {"kind": "file-backed-up", "dest": str(dest), "backup": str(backup)}
    ]
    assert kinds(ctx, "file-copied") == [{"kind": "file-copied", "dest": str(dest)}]


def test_reseed_when_dest_missing_is_a_plain_copy(home):
    """Eval criterion 2: identical to today's behavior, no new code path."""
    ctx = make_ctx(home, harnesses=("claude",), reseed=True)
    _, drift = install.seed_claude_settings(ctx)

    dest = home / ".claude" / "settings.json"
    assert drift == ""
    assert dest.is_file()
    assert not (home / ".claude" / "settings.json.bak").exists()
    assert kinds(ctx, "file-backed-up") == []
    assert kinds(ctx, "file-copied") == [{"kind": "file-copied", "dest": str(dest)}]


def test_reseed_noop_when_drift_is_empty(home):
    """Eval criterion 3: real text drift but no *value* drift is still a no-op."""
    ctx = make_ctx(home, harnesses=("claude",))
    install.seed_claude_settings(ctx)

    dest = home / ".claude" / "settings.json"
    seed_path = REPO_ROOT / "claude" / "settings.json"
    values = json.loads(seed_path.read_text())
    reformatted = json.dumps(values, indent=4, sort_keys=True)
    dest.write_text(reformatted)
    assert dest.read_text() != seed_path.read_text()  # real text drift
    assert install.describe_settings_drift(seed_path, dest) == ""  # no value drift

    reseed_ctx = make_ctx(home, harnesses=("claude",), reseed=True)
    _, drift = install.seed_claude_settings(reseed_ctx)

    assert drift == ""
    assert not (home / ".claude" / "settings.json.bak").exists()
    assert dest.read_text() == reformatted
    assert kinds(reseed_ctx, "file-backed-up") == []
    assert len(kinds(reseed_ctx, "file-copied")) == 1  # only the initial seed


def test_reseed_dry_run_previews_fresh_backup_and_changes_nothing(home, capsys):
    """Eval criterion 4, fresh-backup variant."""
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    dest.write_text(json.dumps({"model": "drifted-value"}))
    before = dest.read_text()

    ctx = make_ctx(home, harnesses=("claude",), reseed=True, dry_run=True)
    _, drift = install.seed_claude_settings(ctx)
    out = capsys.readouterr().out

    assert drift == ""
    assert "would back up" in out
    assert "then reseed from settings.json" in out
    assert dest.read_text() == before
    assert not (home / ".claude" / "settings.json.bak").exists()
    assert not ctx.manifest.path.exists()


def test_reseed_dry_run_previews_already_backed_up(home, capsys):
    """Eval criterion 4, already-backed-up variant."""
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    backup = home / ".claude" / "settings.json.bak"
    dest.write_text(json.dumps({"model": "drifted-value"}))
    backup.write_text("true-original\n")
    make_ctx(home, harnesses=("claude",)).manifest.record_backup(dest, backup)

    ctx = make_ctx(home, harnesses=("claude",), reseed=True, dry_run=True)
    _, drift = install.seed_claude_settings(ctx)
    out = capsys.readouterr().out

    assert drift == ""
    assert "already backed up" in out
    assert backup.read_text() == "true-original\n"
    assert dest.read_text() == json.dumps({"model": "drifted-value"})


def test_reseed_dry_run_previews_foreign_backup_blocks_it(home, capsys):
    """Eval criterion 4, foreign-backup-blocks-it variant."""
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    backup = home / ".claude" / "settings.json.bak"
    dest.write_text(json.dumps({"model": "drifted-value"}))
    backup.write_text("foreign\n")

    ctx = make_ctx(home, harnesses=("claude",), reseed=True, dry_run=True)
    _, drift = install.seed_claude_settings(ctx)
    out = capsys.readouterr().out

    assert drift != ""
    assert "would skip reseeding" in out
    assert "resolve manually" in out
    assert backup.read_text() == "foreign\n"
    assert dest.read_text() == json.dumps({"model": "drifted-value"})


def test_reseed_foreign_unrecorded_backup_blocks_reseed(home, capsys):
    """Eval criterion 9 (real run, not dry-run)."""
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    backup = home / ".claude" / "settings.json.bak"
    dest.write_text(json.dumps({"model": "drifted-value"}))
    backup.write_text("foreign\n")

    ctx = make_ctx(home, harnesses=("claude",), reseed=True)
    _, drift = install.seed_claude_settings(ctx)
    out = capsys.readouterr().out

    assert drift != ""
    assert "SKIPPED" in out
    assert "resolve manually" in out
    assert backup.read_text() == "foreign\n"
    assert dest.read_text() == json.dumps({"model": "drifted-value"})
    assert kinds(ctx, "file-backed-up") == []
    assert kinds(ctx, "file-copied") == []


def test_reseed_backup_move_failure_is_skipped_not_raised(home, monkeypatch, capsys):
    """Eval criterion 12: a move failure never falls through to a copy attempt."""
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    live = json.loads((REPO_ROOT / "claude" / "settings.json").read_text())
    live["model"] = "drifted-value"
    dest.write_text(json.dumps(live))
    monkeypatch.setattr(install.shutil, "move", _raise_oserror)

    ctx = make_ctx(home, harnesses=("claude",), reseed=True)
    _, drift = install.seed_claude_settings(ctx)
    out = capsys.readouterr().out

    assert drift == ""
    assert "SKIPPED" in out
    assert "reseed backup failed" in out
    assert dest.read_text() == json.dumps(live)
    assert kinds(ctx, "file-backed-up") == []
    assert kinds(ctx, "file-copied") == []


def test_reseed_copy_failure_restores_dest_from_backup(home, monkeypatch, capsys):
    """Eval criterion 12: a copy failure after a successful move restores
    dest from backup, rather than leaving the live application with no
    config file at all."""
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    live = json.loads((REPO_ROOT / "claude" / "settings.json").read_text())
    live["model"] = "drifted-value"
    dest.write_text(json.dumps(live))
    # Claude's seed resends through the herdr-preserving merge, so the write
    # step is the atomic write rather than a plain shutil.copy.
    monkeypatch.setattr(install.cli_common, "atomic_write_text", _raise_oserror)

    ctx = make_ctx(home, harnesses=("claude",), reseed=True)
    _, drift = install.seed_claude_settings(ctx)
    out = capsys.readouterr().out

    assert drift == ""
    assert "SKIPPED" in out
    assert "copy failed" in out
    assert dest.read_text() == json.dumps(live)
    assert not (home / ".claude" / "settings.json.bak").exists()
    # The backup entry is still recorded (the physical move did succeed);
    # only the copy step failed and its recovery moved the file back.
    assert len(kinds(ctx, "file-backed-up")) == 1
    assert kinds(ctx, "file-copied") == []


def test_reseed_recorded_backup_deleted_from_disk_takes_fresh_backup(home):
    """Eval criterion 15: a recorded-but-deleted .bak is treated as state 1,
    not silently skipped."""
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    stale_backup = home / ".claude" / "settings.json.bak"
    live = json.loads((REPO_ROOT / "claude" / "settings.json").read_text())
    live["model"] = "drifted-value"
    dest.write_text(json.dumps(live))
    # A backup was recorded once, but the .bak file itself no longer exists.
    make_ctx(home, harnesses=("claude",)).manifest.record_backup(dest, stale_backup)

    ctx = make_ctx(home, harnesses=("claude",), reseed=True)
    _, drift = install.seed_claude_settings(ctx)

    assert drift == ""
    assert json.loads(stale_backup.read_text())["model"] == "drifted-value"
    assert dest.read_text() == (REPO_ROOT / "claude" / "settings.json").read_text()
    assert len(kinds(ctx, "file-backed-up")) == 2
    assert len(kinds(ctx, "file-copied")) == 1


def test_two_consecutive_reseeds_then_rollback_restores_true_original(home):
    """Eval criterion 7."""
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    dest.write_text(json.dumps({"model": "true-original"}))

    ctx1 = make_ctx(home, harnesses=("claude",), reseed=True)
    install.seed_claude_settings(ctx1)
    assert dest.read_text() == (REPO_ROOT / "claude" / "settings.json").read_text()

    live = json.loads(dest.read_text())
    live["model"] = "intermediate-drift"
    dest.write_text(json.dumps(live))

    ctx2 = make_ctx(home, harnesses=("claude",), reseed=True)
    install.seed_claude_settings(ctx2)
    assert dest.read_text() == (REPO_ROOT / "claude" / "settings.json").read_text()

    assert len(kinds(ctx2, "file-backed-up")) == 1
    assert len(kinds(ctx2, "file-copied")) == 2

    assert install.do_rollback(make_ctx(home)) == 0
    assert json.loads(dest.read_text()) == {"model": "true-original"}


def test_three_consecutive_reseeds_then_rollback_restores_true_original(home):
    """Eval criterion 8: the invariant generalizes beyond the two-run case."""
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True)
    dest.write_text(json.dumps({"model": "true-original"}))

    for i in range(3):
        ctx = make_ctx(home, harnesses=("claude",), reseed=True)
        install.seed_claude_settings(ctx)
        assert dest.read_text() == (REPO_ROOT / "claude" / "settings.json").read_text()
        live = json.loads(dest.read_text())
        live["model"] = f"intermediate-drift-{i}"
        dest.write_text(json.dumps(live))

    final_ctx = make_ctx(home, harnesses=("claude",), reseed=True)
    install.seed_claude_settings(final_ctx)
    assert len(kinds(final_ctx, "file-backed-up")) == 1
    assert len(kinds(final_ctx, "file-copied")) == 4

    assert install.do_rollback(make_ctx(home)) == 0
    assert json.loads(dest.read_text()) == {"model": "true-original"}


def test_bootstrap_then_single_reseed_then_rollback_restores_true_original(home):
    """Eval criterion 14: the realistic sequence every real seed goes
    through — a plain bootstrap copy, live edits, one --reseed, then
    --rollback — not just the back-to-back-reseeds cases above. Regression
    test for the do_rollback/_rollback_copy double-delete fix: without
    ``restored_dests``, the original bootstrap's file-copied entry deletes
    the just-restored true original a second time."""
    dest = home / ".claude" / "settings.json"

    bootstrap_ctx = make_ctx(home, harnesses=("claude",))
    install.seed_claude_settings(bootstrap_ctx)
    assert kinds(bootstrap_ctx, "file-copied") == [
        {"kind": "file-copied", "dest": str(dest)}
    ]

    live = json.loads(dest.read_text())
    live["model"] = "live-edited-value"
    dest.write_text(json.dumps(live))
    true_original_content = dest.read_text()

    reseed_ctx = make_ctx(home, harnesses=("claude",), reseed=True)
    install.seed_claude_settings(reseed_ctx)
    assert dest.read_text() == (REPO_ROOT / "claude" / "settings.json").read_text()
    assert len(kinds(reseed_ctx, "file-copied")) == 2
    assert len(kinds(reseed_ctx, "file-backed-up")) == 1

    assert install.do_rollback(make_ctx(home)) == 0
    assert dest.read_text() == true_original_content


# ── vscode WSL seeding ───────────────────────────────────────────────────────


def test_seed_vscode_settings_noop_off_wsl(home):
    ctx = make_ctx(home, is_wsl=False)
    assert install.seed_vscode_settings(ctx) == []
    assert not ctx.reporter.skipped


def test_seed_vscode_settings_skips_without_windows_code_cli(home, monkeypatch):
    monkeypatch.setattr(install, "_vscode_wsl_user_dir", lambda: None)
    ctx = make_ctx(home, is_wsl=True)
    assert install.seed_vscode_settings(ctx) == []
    assert ctx.reporter.skipped == [
        "VS Code settings — WSL detected but no Windows-side 'code' CLI found on PATH"
    ]


def test_describe_vscode_drift_identical_content_is_no_drift(tmp_path):
    seed = tmp_path / "seed.json"
    live = tmp_path / "live.json"
    seed.write_text('{"a": 1}')
    live.write_text('{"a": 1}')
    assert install.describe_vscode_drift(seed, live) == ""


def test_describe_vscode_drift_dict_key_diff(tmp_path):
    seed = tmp_path / "seed.json"
    live = tmp_path / "live.json"
    seed.write_text(json.dumps({"a": 1, "b": 2}))
    live.write_text(json.dumps({"a": 1, "b": 3}))
    assert install.describe_vscode_drift(seed, live) == "b"


def test_describe_vscode_drift_list_length_diff(tmp_path):
    seed = tmp_path / "seed.json"
    live = tmp_path / "live.json"
    seed.write_text(json.dumps([{"key": "a"}]))
    live.write_text(json.dumps([{"key": "a"}, {"key": "b"}]))
    assert install.describe_vscode_drift(seed, live) == "2 bindings live vs 1 in seed"


def test_describe_vscode_drift_list_same_length_content_differs(tmp_path):
    seed = tmp_path / "seed.json"
    live = tmp_path / "live.json"
    seed.write_text(json.dumps([{"key": "a"}]))
    live.write_text(json.dumps([{"key": "b"}]))
    assert (
        install.describe_vscode_drift(seed, live)
        == "binding definitions differ (1 bindings)"
    )


def test_describe_vscode_drift_jsonc_comment_still_reports_generic_fallback(tmp_path):
    seed = tmp_path / "seed.json"
    live = tmp_path / "live.json"
    seed.write_text(json.dumps({"a": 1}))
    live.write_text('// a comment\n{"a": 1, "b": 2}')
    drift = install.describe_vscode_drift(seed, live)
    assert drift == "content differs from the repo copy"


def test_describe_vscode_drift_missing_file_is_nothing_to_compare(tmp_path):
    seed = tmp_path / "seed.json"
    live = tmp_path / "live.json"
    seed.write_text('{"a": 1}')
    assert install.describe_vscode_drift(seed, live) == ""


# ── settings/opencode drift: text-first check + corrupted-JSON fix ─────────────


def test_describe_settings_drift_corrupted_json_now_reports_non_empty(tmp_path):
    """Eval criterion 10: unparseable live JSON used to be invisible to drift."""
    seed = tmp_path / "seed.json"
    live = tmp_path / "live.json"
    seed.write_text(json.dumps({"a": 1}))
    live.write_text("{not valid json")
    drift = install.describe_settings_drift(seed, live)
    assert drift != ""
    assert "unreadable or invalid JSON" in drift


def test_describe_opencode_drift_corrupted_json_now_reports_non_empty(tmp_path):
    seed = tmp_path / "seed.json"
    live = tmp_path / "live.json"
    seed.write_text(json.dumps({"a": 1}))
    live.write_text("{not valid json")
    drift = install.describe_opencode_drift(seed, live)
    assert drift != ""
    assert "unreadable or invalid JSON" in drift


def test_describe_opencode_drift_identical_jsonc_with_comment_is_no_drift(tmp_path):
    """Eval criterion 11: the text-equality check must fire before JSON
    parsing, so a byte-identical commented JSONC file is never misreported
    as corrupted/drifted just because json.loads can't parse the comment."""
    seed = tmp_path / "seed.jsonc"
    live = tmp_path / "live.jsonc"
    content = '// a comment\n{"a": 1}'
    seed.write_text(content)
    live.write_text(content)
    assert install.describe_opencode_drift(seed, live) == ""


def test_describe_settings_drift_identical_is_no_drift(tmp_path):
    seed = tmp_path / "seed.json"
    live = tmp_path / "live.json"
    seed.write_text(json.dumps({"a": 1}))
    live.write_text(json.dumps({"a": 1}))
    assert install.describe_settings_drift(seed, live) == ""


# ── history + rollback ────────────────────────────────────────────────────────


def test_history_accumulates_across_runs(home, links, offline_install):
    ctx_a = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx_a, links)
    ctx_b = make_ctx(home, harnesses=("opencode",))
    install.run_install(ctx_b, links)

    entries = history(ctx_b)
    assert sum(1 for e in entries if e["kind"] == "run") == 2
    dests = {e.get("dest") for e in entries}
    assert str(home / ".claude" / "CLAUDE.md") in dests
    assert str(home / ".config" / "opencode" / "opencode.jsonc") in dests


def test_rollback_undoes_every_past_run(home, links, offline_install):
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    install.run_install(make_ctx(home, harnesses=("opencode",)), links)

    assert (home / ".claude" / "CLAUDE.md").is_symlink()
    assert (home / ".config" / "opencode" / "opencode.jsonc").is_file()

    rollback = make_ctx(home)
    assert install.do_rollback(rollback) == 0

    # Run A's files, not just run B's.
    assert not (home / ".claude" / "CLAUDE.md").exists()
    assert not (home / ".agent-tools.zsh").exists()
    assert not (home / ".config" / "opencode" / "opencode.jsonc").exists()
    assert not rollback.manifest.path.exists()


def test_rollback_restores_backed_up_file(home, links, offline_install):
    (home / ".agent-tools.zsh").write_text("sentinel-content\n")
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    assert (home / ".agent-tools.zsh").is_symlink()

    assert install.do_rollback(make_ctx(home)) == 0

    assert (home / ".agent-tools.zsh").read_text() == "sentinel-content\n"
    assert not (home / ".agent-tools.zsh.bak").exists()


def test_rollback_leaves_a_reclaimed_symlink_alone(
    home, links, offline_install, capsys
):
    install.run_install(make_ctx(home, harnesses=("claude",)), links)

    claimed = home / ".claude" / "CLAUDE.md"
    claimed.unlink()
    claimed.symlink_to("/etc/hostname")

    code = install.do_rollback(make_ctx(home))
    out = capsys.readouterr().out

    assert code == 1
    assert claimed.readlink() == Path("/etc/hostname")
    assert "something else has claimed this path" in out
    assert "rollback step(s) did not apply cleanly" in out


def test_rollback_reports_a_missing_backup(home, links, offline_install, capsys):
    (home / ".agent-tools.zsh").write_text("sentinel-content\n")
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    (home / ".agent-tools.zsh.bak").unlink()

    code = install.do_rollback(make_ctx(home))
    out = capsys.readouterr().out

    assert code == 1
    assert "not found — already restored, or removed outside install.sh" in out


def test_duplicate_backup_entry_is_not_reported_twice(home, capsys):
    """A repeat backup/rollback/reinstall cycle leaves two entries for one path.

    The second (older) one is already satisfied by the first restore, so it
    must not be reported as a missing-backup anomaly.
    """
    ctx = make_ctx(home)
    dest = home / ".agent-tools.zsh"
    backup = home / ".agent-tools.zsh.bak"
    dest.write_text("original\n")
    dest.rename(backup)
    ctx.manifest.record_backup(dest, backup)
    ctx.manifest.record_backup(dest, backup)

    code = install.do_rollback(make_ctx(home))
    out = capsys.readouterr().out

    assert code == 0
    assert dest.read_text() == "original\n"
    assert "SKIPPED" not in out


def test_rollback_never_uninstalls_packages(home, capsys):
    ctx = make_ctx(home)
    ctx.manifest.init_run("personal")
    # Simulates a historical ledger written by an installer version that
    # recorded package entries — rollback must keep reporting these entries
    # without any writer in the tree.
    with open(ctx.manifest.path, "a", encoding="utf-8") as handle:
        handle.write(
            json.dumps({"kind": "package-installed", "name": "ripgrep"}) + "\n"
        )

    assert install.do_rollback(make_ctx(home)) == 0
    assert "package left installed (profile-independent): ripgrep" in (
        capsys.readouterr().out
    )


def test_rollback_dry_run_changes_nothing(home, links, offline_install, capsys):
    install.run_install(make_ctx(home, harnesses=("claude",)), links)

    preview = make_ctx(home, dry_run=True)
    assert install.do_rollback(preview) == 0
    out = capsys.readouterr().out

    assert "Dry run complete" in out
    assert (home / ".claude" / "CLAUDE.md").is_symlink()
    assert preview.manifest.path.is_file()


def test_rollback_without_history_exits_1(home, capsys):
    assert install.do_rollback(make_ctx(home)) == 1
    assert "nothing to roll back" in capsys.readouterr().err


# ── --rollback --wipe ────────────────────────────────────────────────────────


def _disable_systemctl(monkeypatch):
    """Make the managed-service wipe gate see systemd --user as unavailable.

    Only safe for tests with no unit symlink on disk at all (the no-manifest
    cases below, which never call ``run_install``): ``_wipe_service``
    checks ``unit_path.is_symlink()`` before ever calling ``have()``, so
    with no symlink this never fires and never touches ``run_command``.
    Today ``install.MANAGED_SERVICES`` is empty and ``links.toml`` ships no
    systemd unit symlinks, so no test can reach that probe at all. If a
    managed service is ever added, tests that run a real install first
    (``offline_install`` only stubs the install-time
    ``enable_managed_services`` call, not the unit symlinks themselves) must
    use ``_watchcommit_available`` instead — forcing systemd "unavailable"
    against a real unit symlink is a genuine anomaly (SKIPPED, exit 1) by
    design, not a quiet no-op, so it would wrongly fail unrelated assertions
    about backup deletion or nvim-dir sweeping.
    """
    monkeypatch.setattr(install, "have", lambda exe: exe != "systemctl")


def _watchcommit_available(monkeypatch, *, probe_ok=True, disable_ok=True):
    """Stub systemd as available and record the calls _wipe_managed_services makes.

    Recognizes a disable call for any unit in ``install.MANAGED_SERVICES``
    (not just watchcommit's) — stays strict otherwise: a disable call naming
    an unrecognized unit still raises, same as any other unexpected command.
    """
    calls: list[list[str]] = []
    units = {service.unit for service in install.MANAGED_SERVICES}

    def _stub(cmd, *, shell=False, capture=False):
        argv = list(cmd)
        calls.append(argv)
        if argv == ["systemctl", "--user", "show-environment"]:
            return install.CommandResult(probe_ok)
        if (
            len(argv) == 5
            and argv[:4] == ["systemctl", "--user", "disable", "--now"]
            and argv[4] in units
        ):
            return install.CommandResult(disable_ok)
        raise AssertionError(f"unexpected command: {argv!r}")

    monkeypatch.setattr(install, "have", lambda exe: exe == "systemctl")
    monkeypatch.setattr(install, "run_command", _stub)
    return calls


def test_wipe_deletes_backup_instead_of_restoring(
    home, links, offline_install, monkeypatch
):
    (home / ".agent-tools.zsh").write_text("sentinel-content\n")
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    assert (home / ".agent-tools.zsh").is_symlink()

    _watchcommit_available(monkeypatch)
    assert install.do_rollback(make_ctx(home, wipe=True)) == 0

    assert not (home / ".agent-tools.zsh").exists()
    assert not (home / ".agent-tools.zsh.bak").exists()


def test_wipe_dry_run_does_not_delete_backup(home, links, offline_install, monkeypatch):
    (home / ".agent-tools.zsh").write_text("sentinel-content\n")
    install.run_install(make_ctx(home, harnesses=("claude",)), links)

    _watchcommit_available(monkeypatch)
    assert install.do_rollback(make_ctx(home, wipe=True, dry_run=True)) == 0

    assert (home / ".agent-tools.zsh").is_symlink()
    assert (home / ".agent-tools.zsh.bak").is_file()


def test_wipe_missing_backup_reports_wipe_wording(
    home, links, offline_install, capsys, monkeypatch
):
    (home / ".agent-tools.zsh").write_text("sentinel-content\n")
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    (home / ".agent-tools.zsh.bak").unlink()

    _watchcommit_available(monkeypatch)
    code = install.do_rollback(make_ctx(home, wipe=True))
    out = capsys.readouterr().out

    assert code == 1
    assert "not found — already wiped, or removed outside install.sh" in out
    assert "already restored" not in out


def test_wipe_sweeps_nvim_dirs(home, links, offline_install, monkeypatch):
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    nvim_dirs = [
        home / ".local" / "share" / "nvim",
        home / ".local" / "state" / "nvim",
        home / ".cache" / "nvim",
    ]
    for path in nvim_dirs:
        path.mkdir(parents=True)
        (path / "sentinel").write_text("x\n")

    _watchcommit_available(monkeypatch)
    assert install.do_rollback(make_ctx(home, wipe=True)) == 0

    for path in nvim_dirs:
        assert not path.exists()


def test_rollback_without_wipe_leaves_nvim_dirs_alone(home, links, offline_install):
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    nvim_dir = home / ".local" / "share" / "nvim"
    nvim_dir.mkdir(parents=True)
    (nvim_dir / "sentinel").write_text("x\n")

    assert install.do_rollback(make_ctx(home)) == 0

    assert nvim_dir.is_dir()


def test_wipe_dry_run_leaves_nvim_dirs_alone(home, links, offline_install, monkeypatch):
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    nvim_dir = home / ".local" / "share" / "nvim"
    nvim_dir.mkdir(parents=True)
    (nvim_dir / "sentinel").write_text("x\n")

    _watchcommit_available(monkeypatch)
    assert install.do_rollback(make_ctx(home, wipe=True, dry_run=True)) == 0

    assert nvim_dir.is_dir()
    assert (nvim_dir / "sentinel").is_file()


def test_wipe_no_manifest_sweeps_nvim_dirs(home, monkeypatch):
    nvim_dir = home / ".local" / "share" / "nvim"
    nvim_dir.mkdir(parents=True)
    (nvim_dir / "sentinel").write_text("x\n")

    _disable_systemctl(monkeypatch)
    code = install.do_rollback(make_ctx(home, wipe=True))

    assert code == 0
    assert not nvim_dir.exists()


def test_wipe_no_manifest_dry_run_sweeps_preview(home, monkeypatch, capsys):
    nvim_dir = home / ".local" / "share" / "nvim"
    nvim_dir.mkdir(parents=True)
    (nvim_dir / "sentinel").write_text("x\n")

    _disable_systemctl(monkeypatch)
    code = install.do_rollback(make_ctx(home, wipe=True, dry_run=True))
    out = capsys.readouterr().out

    assert code == 0
    assert nvim_dir.is_dir()
    assert "would remove" in out
    assert "nothing to roll back" not in out


def test_wipe_no_manifest_and_nothing_to_sweep_still_errors(home, monkeypatch, capsys):
    _disable_systemctl(monkeypatch)
    code = install.do_rollback(make_ctx(home, wipe=True))
    err = capsys.readouterr().err

    assert code == 1
    assert "nothing to roll back" in err
    # The lock had to create the state directory to take it; the refused sweep
    # must not leave it behind.
    assert not (home / ".local" / "state" / STATE_DIR_NAME).exists()


def test_wipe_no_manifest_dry_run_and_nothing_to_sweep_still_errors(
    home, monkeypatch, capsys
):
    _disable_systemctl(monkeypatch)
    code = install.do_rollback(make_ctx(home, wipe=True, dry_run=True))
    err = capsys.readouterr().err

    assert code == 1
    assert "nothing to roll back" in err


def test_wipe_removes_empty_state_dir(home, links, offline_install, monkeypatch):
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    state_dir = home / ".local" / "state" / STATE_DIR_NAME
    assert state_dir.is_dir()

    _watchcommit_available(monkeypatch)
    assert install.do_rollback(make_ctx(home, wipe=True)) == 0

    assert not state_dir.exists()


def test_wipe_dry_run_previews_empty_state_dir_removal(
    home, links, offline_install, monkeypatch, capsys
):
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    state_dir = home / ".local" / "state" / STATE_DIR_NAME

    _watchcommit_available(monkeypatch)
    assert install.do_rollback(make_ctx(home, wipe=True, dry_run=True)) == 0
    out = capsys.readouterr().out

    assert state_dir.is_dir()
    assert f"would remove empty state directory {state_dir}" in out


def test_plain_rollback_leaves_state_dir_even_if_empty(home, links, offline_install):
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    state_dir = home / ".local" / "state" / STATE_DIR_NAME

    assert install.do_rollback(make_ctx(home)) == 0

    assert state_dir.is_dir()


# ── rollback × uninstall mutual exclusion ────────────────────────────────────


def _hold_uninstall_lock(ctx):
    """Record this process as the live holder of ``ctx``'s uninstall lock.

    A recorded start time of 0 means "unknown", which
    ``uninstall_state.is_lock_holder_alive`` deliberately treats as alive for a
    live pid — so this needs no real process probe and behaves the same on
    Linux and macOS.
    """
    lock_path = uninstall_state.uninstall_lock_path(ctx.state_dir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(json.dumps({"pid": os.getpid(), "start_time": 0}))
    return lock_path


@pytest.mark.regression(
    "rollback-uninstall-mutual-exclusion-manifest-read",
    "AssertionError: do_rollback rolled back under a live uninstall lock",
)
def test_rollback_refuses_while_an_uninstall_holds_the_lock(
    home, links, offline_install, monkeypatch, capsys
):
    """A live ``--uninstall`` owns the baseline and manifest this walk uses."""
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    ctx = make_ctx(home)
    _hold_uninstall_lock(ctx)

    reads = []
    real_entries = install.Manifest.entries

    def _reading_entries(self):
        reads.append(self.path)
        return real_entries(self)

    monkeypatch.setattr(install.Manifest, "entries", _reading_entries)
    code = install.do_rollback(ctx)
    err = capsys.readouterr().err

    # The refusal has to name the command the user asked for; that wording is
    # the whole point of it here, so it is asserted rather than left to prose.
    assert code == 2, "do_rollback rolled back under a live uninstall lock"
    assert reads == [], "the manifest was read under a live uninstall lock"
    assert (home / ".claude" / "CLAUDE.md").is_symlink()
    assert ctx.manifest.path.is_file()
    assert "--rollback" in err


@pytest.mark.regression(
    "rollback-uninstall-mutual-exclusion-wipe-ordering",
    "AssertionError: do_rollback swept under a live uninstall lock",
)
def test_wipe_rollback_refuses_before_sweeping_while_an_uninstall_holds_the_lock(
    home, links, offline_install, monkeypatch, capsys
):
    """The ``--wipe`` sweep is the destructive half, so it is excluded first.

    ``install.MANAGED_SERVICES`` is empty today, so "no systemctl call
    happened" proves nothing — the sweep functions themselves are wrapped.
    """
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    nvim_dir = home / ".local" / "share" / "nvim"
    nvim_dir.mkdir(parents=True)
    (nvim_dir / "sentinel").write_text("x\n")
    ctx = make_ctx(home, wipe=True)
    _hold_uninstall_lock(ctx)

    swept = []
    real_services = install._wipe_managed_services
    real_nvim = install._wipe_neovim_dirs

    def _services(c, skips):
        swept.append("services")
        return real_services(c, skips)

    def _nvim(c, skips):
        swept.append("nvim")
        return real_nvim(c, skips)

    monkeypatch.setattr(install, "_wipe_managed_services", _services)
    monkeypatch.setattr(install, "_wipe_neovim_dirs", _nvim)
    code = install.do_rollback(ctx)
    capsys.readouterr()

    assert code == 2, "do_rollback swept under a live uninstall lock"
    assert swept == []
    assert nvim_dir.is_dir()


@pytest.mark.regression(
    "rollback-uninstall-mutual-exclusion-lock-not-held",
    "AssertionError: a second run could take the lock during a rollback",
)
def test_rollback_holds_the_lock_through_the_walk(
    home, links, offline_install, monkeypatch
):
    """Probe the lock from inside the walk — what a second run would do.

    Every probe is recorded: against pre-change code the first one *takes* the
    lock, and checking only the last would then pass for the wrong reason.
    """
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    ctx = make_ctx(home)
    assert (home / ".claude" / "CLAUDE.md").is_symlink()

    probes = []
    real_rollback_symlink = install._rollback_symlink

    def _probing(c, entry, skips):
        probes.append(uninstall_state.acquire_uninstall_lock(c.state_dir))
        if probes[-1][0]:
            # Pre-change code: give the lock back so later probes are not
            # refused by this one's own record rather than by the walk.
            uninstall_state.release_uninstall_lock(c.state_dir)
        return real_rollback_symlink(c, entry, skips)

    monkeypatch.setattr(install, "_rollback_symlink", _probing)
    assert install.do_rollback(ctx) == 0

    assert probes and all(probe == (False, None) for probe in probes), (
        "a second run could take the lock during a rollback"
    )
    assert not uninstall_state.uninstall_lock_path(ctx.state_dir).exists()


def test_rollback_leaves_no_lock_behind(home, links, offline_install):
    """Positive control: an unexcluded rollback runs and tidies its lock up."""
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    ctx = make_ctx(home)
    lock_path = uninstall_state.uninstall_lock_path(ctx.state_dir)

    assert install.do_rollback(ctx) == 0

    assert not lock_path.exists()
    assert ctx.state_dir.is_dir()
    acquired, _ = uninstall_state.acquire_uninstall_lock(ctx.state_dir)
    try:
        assert acquired is True
    finally:
        uninstall_state.release_uninstall_lock(ctx.state_dir)


def test_rollback_dry_run_under_a_live_uninstall_lock(
    home, links, offline_install, capsys
):
    """A dry run neither takes nor is blocked by the lock, and changes nothing."""
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    ctx = make_ctx(home, dry_run=True)
    lock_path = _hold_uninstall_lock(ctx)

    assert install.do_rollback(ctx) == 0
    capsys.readouterr()

    assert lock_path.exists()
    assert uninstall_state.read_lock(lock_path) == uninstall_state.LockInfo(
        pid=os.getpid(), start_time=0
    )
    assert (home / ".claude" / "CLAUDE.md").is_symlink()


@pytest.mark.regression(
    "rollback-uninstall-mutual-exclusion-unlocked-walk",
    "AssertionError: a rollback with no state directory walked without the lock",
)
def test_rollback_locks_even_with_no_state_directory(home, monkeypatch):
    """A pre-check would let the manifest appear between it and the walk.

    An install can write `history.jsonl` (on a path that did not exist a
    moment ago) and an uninstall can take the lock in that window; the lock is
    therefore taken for every real run, and a directory created only to hold it
    is removed again afterwards.
    """
    calls = []
    real_acquire = uninstall_state.acquire_uninstall_lock

    def _recording(state_dir, **kwargs):
        calls.append(state_dir)
        return real_acquire(state_dir, **kwargs)

    monkeypatch.setattr(uninstall_state, "acquire_uninstall_lock", _recording)
    ctx = make_ctx(home)
    assert not ctx.state_dir.exists()

    assert install.do_rollback(ctx) == 1

    assert calls == [ctx.state_dir], (
        "a rollback with no state directory walked without the lock"
    )
    assert not ctx.state_dir.exists()


def test_wipe_rollback_removes_a_state_dir_it_had_to_create(home, monkeypatch):
    """A ``--wipe`` lock needs a directory, so it must not leave one behind."""
    nvim_dir = home / ".local" / "share" / "nvim"
    nvim_dir.mkdir(parents=True)
    (nvim_dir / "sentinel").write_text("x\n")
    _disable_systemctl(monkeypatch)
    state_dir = home / ".local" / "state" / STATE_DIR_NAME
    assert not state_dir.exists()

    calls = []
    real_acquire = uninstall_state.acquire_uninstall_lock

    def _recording(state_dir_path, **kwargs):
        calls.append(state_dir_path)
        return real_acquire(state_dir_path, **kwargs)

    monkeypatch.setattr(uninstall_state, "acquire_uninstall_lock", _recording)

    assert install.do_rollback(make_ctx(home, wipe=True)) == 0

    assert calls == [state_dir], "--wipe swept without taking the lock"
    assert not nvim_dir.exists()
    assert not state_dir.exists()


def test_wipe_dry_run_creates_no_state_dir(home, monkeypatch):
    """A dry run mutates nothing, so it writes no lock and no directory."""
    nvim_dir = home / ".local" / "share" / "nvim"
    nvim_dir.mkdir(parents=True)
    (nvim_dir / "sentinel").write_text("x\n")
    _disable_systemctl(monkeypatch)
    state_dir = home / ".local" / "state" / STATE_DIR_NAME

    calls = []
    real_acquire = uninstall_state.acquire_uninstall_lock

    def _recording(state_dir_path, **kwargs):
        calls.append(state_dir_path)
        return real_acquire(state_dir_path, **kwargs)

    monkeypatch.setattr(uninstall_state, "acquire_uninstall_lock", _recording)

    assert install.do_rollback(make_ctx(home, wipe=True, dry_run=True)) == 0

    assert calls == []
    assert nvim_dir.is_dir()
    assert not state_dir.exists()


def test_wipe_no_manifest_releases_the_lock_it_took(home, monkeypatch):
    """The swept-nothing early return must not leave a live record behind."""
    nvim_dir = home / ".local" / "share" / "nvim"
    nvim_dir.mkdir(parents=True)
    _disable_systemctl(monkeypatch)
    ctx = make_ctx(home, wipe=True)
    ctx.state_dir.mkdir(parents=True)

    assert install.do_rollback(ctx) == 0

    acquired, _ = uninstall_state.acquire_uninstall_lock(ctx.state_dir)
    try:
        assert acquired is True, "the early return left a live lock record behind"
    finally:
        uninstall_state.release_uninstall_lock(ctx.state_dir)


def test_rollback_reclaims_a_stale_uninstall_lock(
    home, links, offline_install, monkeypatch, capsys
):
    """A dead holder's lock is reclaimed, as a second ``--uninstall`` would."""
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    ctx = make_ctx(home)
    lock_path = uninstall_state.uninstall_lock_path(ctx.state_dir)
    lock_path.write_text(json.dumps({"pid": 1234, "start_time": 100}))
    # Controlled probe, same shape as test_delete_uninstall_state_clears_a_dead_
    # runs_lock: pin both halves so the verdict never depends on whether this
    # host happens to have a pid 1234 (or on its /proc entry being readable).
    real_read_text = Path.read_text

    def read_text_without_proc(self, *args, **kwargs):
        if str(self).startswith("/proc/"):
            raise FileNotFoundError(2, "No such file or directory", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text_without_proc)
    monkeypatch.setattr(uninstall_state, "_pid_exists", lambda pid: pid != 1234)

    assert install.do_rollback(ctx) == 0

    assert "reclaimed a stale uninstall lock" in capsys.readouterr().out
    assert not lock_path.exists()


def test_history_survives_a_malformed_line(home):
    ctx = make_ctx(home)
    ctx.manifest.init_run("personal")
    with open(ctx.manifest.path, "a", encoding="utf-8") as handle:
        handle.write("not json at all\n")
        handle.write(json.dumps({"kind": "package-installed", "name": "tmux"}) + "\n")

    entries = ctx.manifest.entries()
    assert [e["kind"] for e in entries] == ["run", "package-installed"]


# ── work-profile guard and marker ─────────────────────────────────────────────


def test_work_run_writes_marker_and_rollback_resets_it(home, links, offline_install):
    ctx = make_ctx(home, harnesses=("claude",), profile="work")
    install.run_install(ctx, links)

    assert ctx.profile_marker.read_text().strip() == "work"
    assert install.work_guard_blocks(make_ctx(home, profile="personal"))
    assert not install.work_guard_blocks(make_ctx(home, profile="personal", force=True))
    assert not install.work_guard_blocks(make_ctx(home, profile="work"))

    install.do_rollback(make_ctx(home))
    assert not ctx.profile_marker.exists()
    assert not install.work_guard_blocks(make_ctx(home, profile="personal"))


def test_guard_is_inert_without_a_marker(home):
    assert not install.work_guard_blocks(make_ctx(home, profile="personal"))


def test_marker_not_written_on_personal_run(home, links, offline_install):
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)
    assert not ctx.profile_marker.exists()


# ── whole-run behavior ────────────────────────────────────────────────────────


def test_copilot_only_run_creates_nothing_under_claude(home, links, offline_install):
    """Shared scripts, hooks and icons install to the toolkit home, so a
    machine that never selected Claude Code never grows a ~/.claude."""
    assert not (home / ".claude").exists()
    ctx = make_ctx(home, harnesses=("copilot",))
    assert install.run_install(ctx, links) == 0

    assert not (home / ".claude").exists()
    assert (home / ".agent-toolkit" / "scripts" / "dev_status.py").is_symlink()
    assert (home / ".agent-toolkit" / "icons").is_symlink()


def test_check_links_on_a_pre_cutover_install(home, capsys):
    """An old ~/.claude/scripts link the manifest recorded is reported through
    the ordinary orphan path; a foreign script beside it is reported by
    nothing, since the toolkit no longer declares that directory exclusive.
    This is deliberately not a complete audit of old links: one the manifest
    never recorded is invisible too, and cleaning them up belongs to the
    migration's stage/promote step, not the audit."""
    ctx = make_ctx(home, harnesses=("claude",))
    old = home / ".claude" / "scripts" / "dev_status.py"
    old.parent.mkdir(parents=True)
    src = REPO_ROOT / "agent-scripts" / "dev_status.py"
    old.symlink_to(src)
    ctx.manifest.record_symlink(old, src)
    (old.parent / "dev_status_sync.py").write_text("# foreign\n")
    capsys.readouterr()

    install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert "orphaned (1)" in out
    assert "~/.agent-toolkit/scripts/dev_status.py" in out
    assert "dev_status_sync.py" not in out


def test_full_run_wires_only_the_selected_harness(home, links, offline_install):
    ctx = make_ctx(home, harnesses=("claude",))
    assert install.run_install(ctx, links) == 0

    assert (home / ".claude" / "CLAUDE.md").is_symlink()
    assert (home / ".agent-toolkit" / "scripts" / "dev_status.py").is_symlink()
    assert not (home / ".copilot" / "copilot-instructions.md").exists()
    assert not (home / ".config" / "opencode" / "opencode.jsonc").exists()
    assert not (home / ".gemini" / "GEMINI.md").exists()


def test_full_run_is_additive_across_narrowing_selections(home, links, offline_install):
    install.run_install(make_ctx(home, harnesses=("claude", "copilot")), links)
    install.run_install(make_ctx(home, harnesses=("claude",)), links)

    # Narrowing --harness on a later run never uninstalls what came before.
    assert (home / ".copilot" / "copilot-instructions.md").is_symlink()


def test_full_dry_run_touches_nothing(home, links, offline_install):
    ctx = make_ctx(home, harnesses=("claude", "opencode"), dry_run=True)
    install.run_install(ctx, links)

    assert not (home / ".agent-tools.zsh").exists()
    assert not (home / ".claude").exists()
    assert not ctx.manifest.path.exists()


def test_exit_status_is_1_when_a_step_was_skipped(home, links, offline_install):
    ctx = make_ctx(home, harnesses=("claude",))
    ctx.reporter.skip("something", "because")
    assert install.run_install(ctx, links) == 1


def _stub_nvim(monkeypatch, *, version_output="NVIM v0.12.4", runtime_ok=True):
    """Stub nvim --version and the headless runtime probe."""

    def _stub(cmd, *, shell=False, capture=False):
        argv = list(cmd)
        if argv == ["nvim", "--version"]:
            return install.CommandResult(True, version_output)
        if argv[:2] == ["nvim", "--headless"]:
            return install.CommandResult(runtime_ok)
        raise AssertionError(f"unexpected command: {argv!r}")

    monkeypatch.setattr(install, "have", lambda exe: exe == "nvim")
    monkeypatch.setattr(install, "run_command", _stub)


def test_color_is_off_for_non_tty(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)

    class _NotATty:
        def isatty(self):
            return False

    class _Tty:
        def isatty(self):
            return True

    monkeypatch.setenv("TERM", "xterm-256color")
    assert not install.color_enabled(_NotATty())
    assert install.color_enabled(_Tty())

    monkeypatch.setenv("NO_COLOR", "1")
    assert not install.color_enabled(_Tty())
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("TERM", "dumb")
    assert not install.color_enabled(_Tty())


def test_palette_wraps_only_when_enabled():
    assert install.Palette(False).ok("hi") == "hi"
    assert install.Palette(True).ok("hi") == "\x1b[32mhi\x1b[0m"


def test_context_display_shortens_home(home):
    ctx = make_ctx(home)
    assert ctx.display(home / ".claude" / "settings.json") == "~/.claude/settings.json"
    assert ctx.display(Path("/etc/hosts")) == "/etc/hosts"


# ── uninstall baseline capture ──────────────────────────────────────────────


def test_capture_uninstall_baseline_noop_on_mac(home, links):
    ctx = make_ctx(home, system="Darwin")
    install.capture_uninstall_baseline(ctx, links)
    assert not uninstall_state.baseline_path(ctx.state_dir).exists()


def test_capture_uninstall_baseline_noop_on_dry_run(home, links):
    ctx = make_ctx(home, dry_run=True)
    install.capture_uninstall_baseline(ctx, links)
    assert not uninstall_state.baseline_path(ctx.state_dir).exists()


def test_capture_uninstall_baseline_captures_rc_files_with_blobs(home, links):
    (home / ".zshrc").write_text("original zshrc\n")
    ctx = make_ctx(home)
    install.capture_uninstall_baseline(ctx, links)

    baseline = uninstall_state.load_baseline(ctx.state_dir)
    assert baseline is not None
    record = baseline.value_for(uninstall_state.file_key(home / ".zshrc"))
    assert record["state"] == "present"
    assert uninstall_state.read_blob(ctx.state_dir, record["blob"]) == b"original zshrc\n"

    assert baseline.value_for(uninstall_state.file_key(home / ".bashrc")) == {"state": "absent"}


def test_capture_uninstall_baseline_captures_link_destination_and_bak(home, links):
    ctx = make_ctx(home, harnesses=("claude",))
    install.capture_uninstall_baseline(ctx, links)
    baseline = uninstall_state.load_baseline(ctx.state_dir)

    dest = home / ".agent-tools.zsh"
    assert baseline.value_for(uninstall_state.file_key(dest)) == {"state": "absent"}
    assert baseline.value_for(uninstall_state.symlink_key(dest)) == {"state": "absent"}
    assert baseline.value_for(uninstall_state.file_key(dest.with_name(dest.name + ".bak"))) == {
        "state": "absent"
    }


def test_capture_uninstall_baseline_captures_ancestor_directories(home, links):
    ctx = make_ctx(home, harnesses=("claude",))
    install.capture_uninstall_baseline(ctx, links)
    baseline = uninstall_state.load_baseline(ctx.state_dir)
    # ~/.local/bin is an ancestor of the uv/oh-my-posh/shim destinations.
    assert baseline.value_for(uninstall_state.directory_key(home / ".local" / "bin")) == {
        "state": "absent"
    }


def test_capture_uninstall_baseline_captures_seed_destination_when_harness_selected(
    home, links
):
    ctx = make_ctx(home, harnesses=("claude",))
    install.capture_uninstall_baseline(ctx, links)
    baseline = uninstall_state.load_baseline(ctx.state_dir)
    dest = home / ".claude" / "settings.json"
    assert baseline.value_for(uninstall_state.file_key(dest)) is not None


def test_capture_uninstall_baseline_skips_seed_destination_when_harness_not_selected(
    home, links
):
    ctx = make_ctx(home, harnesses=("opencode",))
    install.capture_uninstall_baseline(ctx, links)
    baseline = uninstall_state.load_baseline(ctx.state_dir)
    dest = home / ".claude" / "settings.json"
    assert baseline.value_for(uninstall_state.file_key(dest)) is None


def test_capture_uninstall_baseline_captures_vscode_files_when_discoverable(
    home, links, monkeypatch
):
    vscode_dir = home / "winappdata"
    vscode_dir.mkdir()
    monkeypatch.setattr(install, "_vscode_wsl_user_dir", lambda: vscode_dir)
    ctx = make_ctx(home, is_wsl=True)
    install.capture_uninstall_baseline(ctx, links)
    baseline = uninstall_state.load_baseline(ctx.state_dir)

    for name in (
        "settings.json",
        "keybindings.json",
        "settings.json.bak",
        "keybindings.json.bak",
    ):
        record = baseline.value_for(uninstall_state.file_key(vscode_dir / name))
        assert record == {"state": "absent", "needs_vscode_guard": True}


def test_capture_uninstall_baseline_skips_vscode_files_without_discovery(
    home, links, monkeypatch
):
    monkeypatch.setattr(install, "_vscode_wsl_user_dir", lambda: None)
    ctx = make_ctx(home, is_wsl=True)
    install.capture_uninstall_baseline(ctx, links)
    baseline = uninstall_state.load_baseline(ctx.state_dir)

    for name in ("settings.json", "keybindings.json"):
        assert baseline.value_for(uninstall_state.file_key(home / name)) is None


def test_capture_uninstall_baseline_tree_manifests_font_and_neovim_prefix(home, links):
    ctx = make_ctx(home)
    install.capture_uninstall_baseline(ctx, links)
    baseline = uninstall_state.load_baseline(ctx.state_dir)
    font_dir = home / ".local" / "share" / "fonts" / "JetBrainsMonoNerdFont"
    neovim_prefix = home / ".local" / "opt" / "neovim"
    assert baseline.value_for(uninstall_state.directory_key(font_dir)) == {"state": "absent"}
    assert baseline.value_for(uninstall_state.directory_key(neovim_prefix)) == {
        "state": "absent"
    }


def test_capture_uninstall_baseline_captures_shared_nvim_dirs(home, links):
    ctx = make_ctx(home)
    install.capture_uninstall_baseline(ctx, links)
    baseline = uninstall_state.load_baseline(ctx.state_dir)
    for parts in uninstall_state.SHARED_NEOVIM_DIRS:
        key = uninstall_state.directory_key(home.joinpath(*parts))
        assert baseline.value_for(key) == {"state": "absent"}


def test_capture_uninstall_baseline_captures_runtime_nvm(home, links):
    ctx = make_ctx(home)
    install.capture_uninstall_baseline(ctx, links)
    baseline = uninstall_state.load_baseline(ctx.state_dir)
    assert baseline.value_for(uninstall_state.runtime_key(home / ".nvm")) == {"state": "absent"}


def test_capture_uninstall_baseline_first_layer_is_immutable_across_runs(home, links):
    ctx = make_ctx(home)
    install.capture_uninstall_baseline(ctx, links)  # first run: rc absent

    (home / ".zshrc").write_text("added after baseline was captured")
    install.capture_uninstall_baseline(ctx, links)  # second run

    baseline = uninstall_state.load_baseline(ctx.state_dir)
    # Still recorded as absent from the first (immutable) layer — a
    # later-observed present value must never overwrite it.
    assert baseline.value_for(uninstall_state.file_key(home / ".zshrc")) == {"state": "absent"}
    assert len(baseline.layers) == 1  # nothing genuinely unrecorded to add


def test_capture_uninstall_baseline_runs_via_run_install(home, links, offline_install):
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)
    assert uninstall_state.baseline_path(ctx.state_dir).is_file()


def test_preflight_sees_harness_gated_files_despite_uninstall_having_no_harness(
    home, links, offline_install
):
    """Regression test for a real bug caught only by a container run: --uninstall
    is standalone (parse_args rejects --harness alongside it), so
    ctx.opts.harnesses is always empty at uninstall time. build_preflight_report
    must never re-derive "applicable" links.toml destinations from that empty
    selection — every fast test happened to capture and recapture with the
    same harness, so this was invisible until a real Ubuntu container showed
    every claude-harness-gated file (~/.claude/CLAUDE.md, its commands,
    settings.json) silently falling out of the preflight report entirely."""
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)

    # The real CLI shape: a --uninstall Options has no harnesses at all.
    uninstall_ctx = make_ctx(home, harnesses=())
    assert uninstall_ctx.opts.harnesses == ()

    report = install.build_preflight_report(uninstall_ctx)
    claude_md_key = uninstall_state.symlink_key(home / ".claude" / "CLAUDE.md")
    settings_key = uninstall_state.file_key(home / ".claude" / "settings.json")

    assert claude_md_key in report
    assert report[claude_md_key].bucket == "owned"
    assert report[claude_md_key].action == "remove"
    assert settings_key in report
    assert report[settings_key].bucket == "owned"
    assert report[settings_key].action == "remove"


# ── build_preflight_report: the two named restore reclassifications ────────


def test_preflight_reclassifies_backed_up_then_symlinked_pair(
    home, links, offline_install
):
    dest = home / ".agent-tools.zsh"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("my own vimrc\n")
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)  # backs dest up to .vimrc.bak, symlinks over it

    assert dest.is_symlink()
    backup = dest.with_name(dest.name + ".bak")
    assert backup.read_text() == "my own vimrc\n"

    report = install.build_preflight_report(make_ctx(home))
    file_c = report[uninstall_state.file_key(dest)]
    symlink_c = report[uninstall_state.symlink_key(dest)]
    assert file_c.bucket == "owned"
    assert file_c.action == "restore"
    assert symlink_c.bucket == "owned"
    assert symlink_c.action == "remove"


# ── rollback deletes uninstall state ────────────────────────────────────────


def test_real_rollback_deletes_baseline_and_blobs(home, links, offline_install):
    (home / ".zshrc").write_text("x")
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)
    assert uninstall_state.baseline_path(ctx.state_dir).is_file()
    assert list(ctx.state_dir.glob("baseline-snapshot-*.blob"))

    install.do_rollback(make_ctx(home))

    assert not uninstall_state.baseline_path(ctx.state_dir).exists()
    assert not list(ctx.state_dir.glob("baseline-snapshot-*.blob"))


def test_real_rollback_deletes_blobs_even_with_unparseable_baseline_json(
    home, links, offline_install
):
    """The pinned glob fallback: baseline.json missing/empty/unparseable at
    rollback time still deletes exactly baseline.json + baseline-snapshot-*.blob
    — nothing else, since blob filenames are content-addressed and never
    created by anything but this feature."""
    (home / ".zshrc").write_text("x")
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)
    assert list(ctx.state_dir.glob("baseline-snapshot-*.blob"))

    uninstall_state.baseline_path(ctx.state_dir).write_text("not valid json{")
    assert uninstall_state.load_baseline(ctx.state_dir) is None  # confirms it's unparseable

    install.do_rollback(make_ctx(home))

    assert not uninstall_state.baseline_path(ctx.state_dir).exists()
    assert not list(ctx.state_dir.glob("baseline-snapshot-*.blob"))


def test_rollback_wipe_dry_run_preview_excludes_uninstall_state(
    home, links, offline_install, monkeypatch, capsys
):
    (home / ".zshrc").write_text("x")
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)

    monkeypatch.setattr(
        install,
        "run_command",
        lambda cmd, **k: install.CommandResult(True, ""),
    )
    code = install.do_rollback(make_ctx(home, wipe=True, dry_run=True))
    out = capsys.readouterr().out

    assert code == 0
    assert f"would remove empty state directory {ctx.state_dir}" in out


# ── execute_file_symlink_phase: VS Code process-running guard ──────────────


def _vscode_guard_baseline_and_report(guarded_paths, unguarded_path):
    """A baseline + preflight report with guarded and unguarded owned/remove
    file: keys, for exercising execute_file_symlink_phase's guard directly
    without a full install/capture pass."""
    baseline = uninstall_state.Baseline()
    records = {}
    for p in (*guarded_paths, unguarded_path):
        records[uninstall_state.file_key(p)] = {"state": "absent"}
    for p in guarded_paths:
        records[uninstall_state.file_key(p)]["needs_vscode_guard"] = True
    baseline.add_layer("2024-01-01T00:00:00+00:00", records)

    report = {
        uninstall_state.file_key(p): uninstall_state.Classification(
            uninstall_state.BUCKET_OWNED, uninstall_state.ACTION_REMOVE, "absent at baseline, now present"
        )
        for p in (*guarded_paths, unguarded_path)
    }
    return baseline, report


def test_execute_file_symlink_phase_removes_guarded_key_when_not_running(
    home, monkeypatch
):
    guarded = home / "settings.json"
    guarded.write_text("x")
    unguarded = home / ".agent-tools.zsh"
    unguarded.write_text("y")
    baseline, report = _vscode_guard_baseline_and_report([guarded], unguarded)
    ledger = uninstall_state.UninstallLedger(uninstall_state.uninstall_ledger_path(home / "state"))

    monkeypatch.setattr(
        settings_seed_drift_check, "_vscode_process_running", lambda: False
    )
    install.execute_file_symlink_phase(make_ctx(home), baseline, report, ledger)

    assert not guarded.exists()
    assert not unguarded.exists()
    outcomes = {e["key"]: e["outcome"] for e in ledger.entries()}
    assert outcomes[uninstall_state.file_key(guarded)] == "ok"


@pytest.mark.parametrize("running_value", [True, None])
def test_execute_file_symlink_phase_leaves_guarded_key_unresolved_when_running_or_unknown(
    home, monkeypatch, running_value
):
    guarded = home / "settings.json"
    guarded.write_text("x")
    unguarded = home / ".agent-tools.zsh"
    unguarded.write_text("y")
    baseline, report = _vscode_guard_baseline_and_report([guarded], unguarded)
    ledger = uninstall_state.UninstallLedger(uninstall_state.uninstall_ledger_path(home / "state"))

    monkeypatch.setattr(
        settings_seed_drift_check, "_vscode_process_running", lambda: running_value
    )
    install.execute_file_symlink_phase(make_ctx(home), baseline, report, ledger)

    assert guarded.exists()  # left alone
    assert not unguarded.exists()  # unaffected — still removed
    outcomes = {e["key"]: e["outcome"] for e in ledger.entries()}
    assert outcomes[uninstall_state.file_key(guarded)].startswith(
        uninstall_exec._VSCODE_GUARD_UNRESOLVED_PREFIX
    )
    assert "VS Code" in outcomes[uninstall_state.file_key(guarded)]
    assert outcomes[uninstall_state.file_key(unguarded)] == "ok"


def test_install_does_not_reexport_vscode_guard_unresolved_prefix():
    assert not hasattr(install, "_VSCODE_GUARD_UNRESOLVED_PREFIX")


def test_execute_file_symlink_phase_checks_process_running_exactly_once(
    home, monkeypatch
):
    guarded_paths = [
        home / n
        for n in (
            "settings.json",
            "keybindings.json",
            "settings.json.bak",
            "keybindings.json.bak",
        )
    ]
    for p in guarded_paths:
        p.write_text("x")
    unguarded = home / ".agent-tools.zsh"
    unguarded.write_text("y")
    baseline, report = _vscode_guard_baseline_and_report(guarded_paths, unguarded)
    ledger = uninstall_state.UninstallLedger(uninstall_state.uninstall_ledger_path(home / "state"))

    calls = []

    def _tracking_check():
        calls.append(1)
        return False

    monkeypatch.setattr(
        settings_seed_drift_check, "_vscode_process_running", _tracking_check
    )
    install.execute_file_symlink_phase(make_ctx(home), baseline, report, ledger)

    assert len(calls) == 1


def test_execute_file_symlink_phase_never_checks_process_running_when_no_guarded_keys(
    home, monkeypatch
):
    unguarded = home / ".agent-tools.zsh"
    unguarded.write_text("y")
    baseline, report = _vscode_guard_baseline_and_report([], unguarded)
    ledger = uninstall_state.UninstallLedger(uninstall_state.uninstall_ledger_path(home / "state"))

    def _forbidden():
        raise AssertionError("process check should not run without guarded keys")

    monkeypatch.setattr(
        settings_seed_drift_check, "_vscode_process_running", _forbidden
    )
    install.execute_file_symlink_phase(make_ctx(home), baseline, report, ledger)
    assert not unguarded.exists()


def _vscode_guard_solo_baseline_and_report(guarded):
    """A baseline + report for a single guarded owned/remove file: key,
    for the retry-boundary tests below -- no unguarded companion key."""
    baseline = uninstall_state.Baseline()
    baseline.add_layer(
        "2024-01-01T00:00:00+00:00",
        {uninstall_state.file_key(guarded): {"state": "absent", "needs_vscode_guard": True}},
    )
    report = {
        uninstall_state.file_key(guarded): uninstall_state.Classification(
            uninstall_state.BUCKET_OWNED, uninstall_state.ACTION_REMOVE, "absent at baseline, now present"
        )
    }
    return baseline, report


def test_execute_file_symlink_phase_retries_guarded_key_after_close(home, monkeypatch):
    guarded = home / "settings.json"
    guarded.write_text("x")
    baseline, report = _vscode_guard_solo_baseline_and_report(guarded)
    ledger = uninstall_state.UninstallLedger(uninstall_state.uninstall_ledger_path(home / "state"))
    ctx = make_ctx(home)
    calls: list[bool | None] = []

    def _running_then_closed():
        result = True if not calls else False
        calls.append(result)
        return result

    monkeypatch.setattr(
        settings_seed_drift_check, "_vscode_process_running", _running_then_closed
    )
    install.execute_file_symlink_phase(ctx, baseline, report, ledger)
    assert guarded.exists()
    assert uninstall_state.file_key(guarded) in ledger.completed_keys()

    install.execute_file_symlink_phase(ctx, baseline, report, ledger)
    assert not guarded.exists()
    assert calls == [True, False]  # proves the second call genuinely re-checked


def test_execute_file_symlink_phase_does_not_retry_guarded_key_after_unrelated_failure(
    home, monkeypatch
):
    guarded = home / "settings.json"
    guarded.write_text("x")
    baseline, report = _vscode_guard_solo_baseline_and_report(guarded)
    ledger = uninstall_state.UninstallLedger(uninstall_state.uninstall_ledger_path(home / "state"))
    # Simulate a prior attempt that failed for a reason that has nothing to
    # do with the VS Code guard (matches install._execute_remove_file's own
    # OSError-outcome shape), not the guard's message.
    ledger.record(
        uninstall_state.file_key(guarded),
        uninstall_state.ACTION_REMOVE,
        "unresolved: could not remove file (mock)",
    )

    monkeypatch.setattr(
        settings_seed_drift_check, "_vscode_process_running", lambda: False
    )
    install.execute_file_symlink_phase(make_ctx(home), baseline, report, ledger)
    assert guarded.exists()  # never retried -- not a guard-block outcome


def test_execute_file_symlink_phase_stays_retryable_after_guard_then_unrelated_failure(
    home, monkeypatch
):
    guarded = home / "settings.json"
    guarded.write_text("x")
    baseline, report = _vscode_guard_solo_baseline_and_report(guarded)
    ledger = uninstall_state.UninstallLedger(uninstall_state.uninstall_ledger_path(home / "state"))
    # A guard block, then a later unrelated failure -- both recorded,
    # oldest first, matching the ledger's append-only history.
    ledger.record(
        uninstall_state.file_key(guarded),
        uninstall_state.ACTION_REMOVE,
        "unresolved [vscode-guard-blocked]: Windows VS Code is running (or "
        "could not be verified) — close it first, then re-run --uninstall",
    )
    ledger.record(
        uninstall_state.file_key(guarded),
        uninstall_state.ACTION_REMOVE,
        "unresolved: could not remove file (mock)",
    )

    monkeypatch.setattr(
        settings_seed_drift_check, "_vscode_process_running", lambda: False
    )
    install.execute_file_symlink_phase(make_ctx(home), baseline, report, ledger)
    assert not guarded.exists()  # still retryable -- it was guard-blocked at least once


# ── build_preflight_report: display-only VS Code guard annotation ──────────


def test_vscode_guard_preflight_annotation_present_when_running_or_unknown(
    home, monkeypatch
):
    guarded = home / "settings.json"
    ctx = make_ctx(home)
    baseline = uninstall_state.Baseline()
    baseline.add_layer(
        "2024-01-01T00:00:00+00:00",
        {uninstall_state.file_key(guarded): {"state": "absent", "needs_vscode_guard": True}},
    )
    uninstall_state.save_baseline(ctx.state_dir, baseline)
    report = {
        uninstall_state.file_key(guarded): uninstall_state.Classification(
            uninstall_state.BUCKET_OWNED, uninstall_state.ACTION_REMOVE, "absent at baseline, now present"
        )
    }

    monkeypatch.setattr(
        settings_seed_drift_check, "_vscode_process_running", lambda: True
    )
    annotations = install._vscode_guard_preflight_annotations(ctx, report)

    assert uninstall_state.file_key(guarded) in annotations
    # Purely display-only: the stored Classification is untouched.
    assert report[uninstall_state.file_key(guarded)] == uninstall_state.Classification(
        uninstall_state.BUCKET_OWNED, uninstall_state.ACTION_REMOVE, "absent at baseline, now present"
    )


def test_vscode_guard_preflight_annotation_absent_when_not_running(home, monkeypatch):
    guarded = home / "settings.json"
    ctx = make_ctx(home)
    baseline = uninstall_state.Baseline()
    baseline.add_layer(
        "2024-01-01T00:00:00+00:00",
        {uninstall_state.file_key(guarded): {"state": "absent", "needs_vscode_guard": True}},
    )
    uninstall_state.save_baseline(ctx.state_dir, baseline)
    report = {
        uninstall_state.file_key(guarded): uninstall_state.Classification(
            uninstall_state.BUCKET_OWNED, uninstall_state.ACTION_REMOVE, "absent at baseline, now present"
        )
    }

    monkeypatch.setattr(
        settings_seed_drift_check, "_vscode_process_running", lambda: False
    )
    annotations = install._vscode_guard_preflight_annotations(ctx, report)

    assert annotations == {}


# ── do_uninstall: zero-evidence refusal, preflight, confirmation ──────────────


class _FakeStdin:
    """A minimal stand-in for sys.stdin: isatty() plus one readline()."""

    def __init__(self, isatty, text=""):
        self._isatty = isatty
        self._lines = io.StringIO(text)

    def isatty(self):
        return self._isatty

    def readline(self):
        return self._lines.readline()


def test_do_uninstall_zero_evidence_refusal_exits_2(home, capsys):
    code = install.do_uninstall(make_ctx(home))
    assert code == 2
    assert "no baseline" in capsys.readouterr().err


def test_do_uninstall_dry_run_prints_preflight_and_exits_0(
    home, links, offline_install, capsys
):
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)

    code = install.do_uninstall(make_ctx(home, dry_run=True))
    out = capsys.readouterr().out

    assert code == 0
    assert "Uninstall preflight" in out
    assert "owned" in out


def test_do_uninstall_dry_run_never_touches_stdin(
    home, links, offline_install, monkeypatch
):
    """--dry-run always exits 0 regardless of TTY status and never prompts."""
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)

    def _boom():
        raise AssertionError("dry-run must not check stdin")

    monkeypatch.setattr(sys, "stdin", _FakeStdin(False))
    monkeypatch.setattr(sys.stdin, "isatty", _boom)
    code = install.do_uninstall(make_ctx(home, dry_run=True))
    assert code == 0


def test_do_uninstall_non_tty_real_run_without_yes_exits_2(
    home, links, offline_install, monkeypatch, capsys
):
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)

    monkeypatch.setattr(sys, "stdin", _FakeStdin(False))
    code = install.do_uninstall(make_ctx(home))
    assert code == 2
    assert "non-interactive" in capsys.readouterr().err


def test_do_uninstall_non_tty_real_run_without_yes_skips_preflight_dump(
    home, links, offline_install, monkeypatch, capsys
):
    """A guaranteed-refusal run shouldn't bury the error under a preflight
    report the user can't act on anyway -- the error must be the only
    output, not the last line of a long dump."""
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)

    monkeypatch.setattr(sys, "stdin", _FakeStdin(False))
    code = install.do_uninstall(make_ctx(home))
    assert code == 2
    out = capsys.readouterr().out
    assert "owned (" not in out
    assert "preserved (" not in out


def test_do_uninstall_yes_bypasses_prompt_entirely(
    home, links, offline_install, monkeypatch, capsys
):
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)

    def _boom():
        raise AssertionError("--yes must skip the confirmation prompt")

    monkeypatch.setattr(sys, "stdin", _FakeStdin(False))
    monkeypatch.setattr(sys.stdin, "isatty", _boom)
    code = install.do_uninstall(make_ctx(home, yes=True))
    out = capsys.readouterr().out
    # Everything this fresh install created is absent-at-baseline, so a
    # full uninstall succeeds and leaves no trace.
    assert code == 0
    assert "Uninstall complete" in out
    assert not any(home.iterdir())


def test_do_uninstall_removes_composed_instructions_and_names_the_kept_overlay(
    home, links, offline_install, monkeypatch, capsys
):
    overlay = _overlay(home)
    install.run_install(make_ctx(home, harnesses=("claude",)), links)
    assert _composed(home).is_file()

    monkeypatch.setattr(sys, "stdin", _FakeStdin(False))
    code = install.do_uninstall(make_ctx(home, yes=True))

    out = capsys.readouterr().out
    assert code == 0
    assert not _composed(home).exists()
    assert overlay.read_text() == "## Personal Policy\n\nmine\n"
    assert f"{overlay} left in place" in out


def test_do_uninstall_correct_token_proceeds_past_confirmation(
    home, links, offline_install, monkeypatch, capsys
):
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)

    monkeypatch.setattr(sys, "stdin", _FakeStdin(True, "UNINSTALL\n"))
    code = install.do_uninstall(make_ctx(home))
    out = capsys.readouterr().out
    assert code == 0
    assert "Uninstall complete" in out
    assert not any(home.iterdir())


@pytest.mark.parametrize("token", ["nope\n", " UNINSTALL \n", "uninstall\n", ""])
def test_do_uninstall_bad_token_exits_2(
    home, links, offline_install, monkeypatch, capsys, token
):
    """Wrong token, surrounding whitespace, wrong case, or EOF all refuse."""
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)

    monkeypatch.setattr(sys, "stdin", _FakeStdin(True, token))
    code = install.do_uninstall(make_ctx(home))
    assert code == 2
    assert "confirmation not received" in capsys.readouterr().err


def test_do_uninstall_token_without_trailing_newline_still_matches(
    home, links, offline_install, monkeypatch, capsys
):
    """Nothing to strip when input has no trailing LF at all — still a match."""
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)

    monkeypatch.setattr(sys, "stdin", _FakeStdin(True, "UNINSTALL"))
    code = install.do_uninstall(make_ctx(home))
    assert code == 0


# ── do_uninstall execution: the two named restore cases, end to end ──────────


def test_uninstall_restores_backed_up_then_symlinked_destination(
    home, links, offline_install
):
    dest = home / ".agent-tools.zsh"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("my own vimrc\n")
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)
    assert dest.is_symlink()

    code = install.do_uninstall(make_ctx(home, yes=True))

    assert code == 0
    assert dest.is_file() and not dest.is_symlink()
    assert dest.read_text() == "my own vimrc\n"
    assert not dest.with_name(dest.name + ".bak").exists()


def test_uninstall_leaves_unrelated_files_untouched(home, links, offline_install):
    unrelated = home / "my-notes.txt"
    unrelated.write_text("keep me\n")
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)

    code = install.do_uninstall(make_ctx(home, yes=True))

    assert code == 0
    assert unrelated.read_text() == "keep me\n"


# ── wholesale tree removal is gated on the post-install manifest ──────────


def _seed_installed_font_tree(home, *, record: bool):
    """Put an installer-shaped font tree in place, optionally snapshotting it.

    Mirrors the on-disk layout a font install leaves behind, without
    downloading anything. ``record=False`` reproduces a baseline captured
    before post-install snapshotting existed.
    """
    font_dir = home / ".local" / "share" / "fonts" / "JetBrainsMonoNerdFont"
    font_dir.mkdir(parents=True)
    (font_dir / "JetBrainsMono-Regular.ttf").write_bytes(b"installer font")
    (font_dir / ".nerd-fonts-version").write_text("3.4.0\n")

    baseline = uninstall_state.load_baseline(home / ".local" / "state" / STATE_DIR_NAME) or (
        uninstall_state.Baseline()
    )
    if record:
        uninstall_state.record_installed_tree(baseline, font_dir)
    uninstall_state.save_baseline(home / ".local" / "state" / STATE_DIR_NAME, baseline)
    return font_dir


def test_uninstall_removes_an_untouched_font_tree_wholesale(home, links, offline_install):
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)
    font_dir = _seed_installed_font_tree(home, record=True)

    code = install.do_uninstall(make_ctx(home, yes=True))

    assert code == 0
    assert not font_dir.exists()


def test_uninstall_preserves_a_font_tree_the_user_added_to(
    home, links, offline_install, capsys
):
    """The data-loss regression: a font added after install must survive."""
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)
    font_dir = _seed_installed_font_tree(home, record=True)

    mine = font_dir / "MyOwnFont.ttf"
    mine.write_bytes(b"do not delete me")

    code = install.do_uninstall(make_ctx(home, yes=True))
    out = capsys.readouterr().out

    assert code == 1
    assert font_dir.exists()
    assert mine.read_bytes() == b"do not delete me"
    assert "tree changed since install" in out


def test_uninstall_preserves_a_font_tree_with_no_recorded_manifest(
    home, links, offline_install, capsys
):
    """An older baseline cannot prove the tree is untouched, so keep it."""
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)
    font_dir = _seed_installed_font_tree(home, record=False)

    code = install.do_uninstall(make_ctx(home, yes=True))
    out = capsys.readouterr().out

    assert code == 1
    assert font_dir.exists()
    assert "no post-install manifest" in out


def test_uninstall_retry_skips_already_ledger_completed_actions(
    home, links, offline_install, monkeypatch
):
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)

    baseline = uninstall_state.load_baseline(ctx.state_dir)
    report = install.build_preflight_report(make_ctx(home))
    ledger = uninstall_state.UninstallLedger(uninstall_state.uninstall_ledger_path(ctx.state_dir))
    install.execute_file_symlink_phase(make_ctx(home), baseline, report, ledger)
    completed_after_first_pass = ledger.completed_keys()
    assert completed_after_first_pass  # the fresh install created plenty to remove

    calls = []
    real_remove = install._execute_remove_file

    def _tracking_remove(path):
        calls.append(path)
        return real_remove(path)

    monkeypatch.setattr(install, "_execute_remove_file", _tracking_remove)
    install.execute_file_symlink_phase(make_ctx(home), baseline, report, ledger)

    assert calls == []  # nothing already in the ledger was re-attempted


def test_uninstall_second_lock_acquisition_refuses_while_first_is_live(
    home, links, offline_install, monkeypatch, capsys
):
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)

    acquired, _ = uninstall_state.acquire_uninstall_lock(
        ctx.state_dir, pid=os.getpid(), start_time_fn=uninstall_state.process_start_time
    )
    assert acquired is True
    try:
        code = install.do_uninstall(make_ctx(home, yes=True))
        err = capsys.readouterr().err
        assert code == 2
        # A rollback can now hold this lock too, so the refusal must name
        # both operations — that is the wording this asserts.
        assert "--uninstall" in err
        assert "--rollback" in err
    finally:
        uninstall_state.release_uninstall_lock(ctx.state_dir, pid=os.getpid())


@pytest.mark.regression(
    "uninstall-finalize-releases-the-lock-before-deleting-state",
    "AssertionError: a second run could take the lock while the first was still deleting its state",
)
def test_finalize_state_holds_the_lock_while_it_deletes_state(
    home, links, offline_install, monkeypatch
):
    """Finalizing one run must keep the lock until its state sweep is done.

    ``do_uninstall`` releases the lock and ``_finalize_uninstall_state`` then
    sweeps the state directory. Releasing first let a second run take the
    lock and load a baseline the first run was in the middle of deleting; the
    sweep also unlinked the lock path directly, deleting that new run's file.
    The probe below is a second run asking for the lock *during* the sweep.
    """
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)
    assert ctx.state_dir.is_dir()
    lock_path = uninstall_state.uninstall_lock_path(ctx.state_dir)
    baseline_path = uninstall_state.baseline_path(ctx.state_dir)
    assert baseline_path.exists()

    acquired, _ = uninstall_state.acquire_uninstall_lock(
        ctx.state_dir, start_time_fn=uninstall_state.process_start_time
    )
    assert acquired is True

    probes: list[bool] = []
    real_paths = uninstall_exec._uninstall_state_paths

    def probing_paths(deps, state_dir):
        # What a second `--uninstall` would experience at this instant.
        acquired_second, _ = uninstall_state.acquire_uninstall_lock(
            state_dir, start_time_fn=uninstall_state.process_start_time
        )
        probes.append(acquired_second)
        return real_paths(deps, state_dir)

    try:
        monkeypatch.setattr(uninstall_exec, "_uninstall_state_paths", probing_paths)
        uninstall_exec._finalize_uninstall_state(install._uninstall_deps(), ctx)
    finally:
        if lock_path.exists():
            uninstall_state.release_uninstall_lock(ctx.state_dir)

    assert probes == [False], (
        "a second run could take the lock while the first was still deleting its state"
    )
    assert not baseline_path.exists()
    assert not lock_path.exists()


@pytest.mark.regression(
    "rollback-deletes-a-live-uninstall-lock",
    "AssertionError: the rollback state sweep deleted a live uninstall lock",
)
def test_delete_uninstall_state_leaves_a_live_lock(home, links, offline_install):
    """Rollback may clear a dead run's lock, never a live run's."""
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)
    assert ctx.state_dir.is_dir()
    lock_path = uninstall_state.uninstall_lock_path(ctx.state_dir)
    baseline_path = uninstall_state.baseline_path(ctx.state_dir)

    acquired, _ = uninstall_state.acquire_uninstall_lock(
        ctx.state_dir, start_time_fn=uninstall_state.process_start_time
    )
    assert acquired is True
    try:
        uninstall_exec._delete_uninstall_state(install._uninstall_deps(), ctx)
        assert not baseline_path.exists()  # the sweep did run
        assert uninstall_state.read_lock(lock_path) is not None, (
            "the rollback state sweep deleted a live uninstall lock"
        )
    finally:
        uninstall_state.release_uninstall_lock(ctx.state_dir)


def test_delete_uninstall_state_clears_a_dead_runs_lock(
    home, links, offline_install, monkeypatch
):
    """The sweep still cleans up a lock left behind by a dead run."""
    ctx = make_ctx(home, harnesses=("claude",))
    install.run_install(ctx, links)
    lock_path = uninstall_state.uninstall_lock_path(ctx.state_dir)

    acquired, _ = uninstall_state.acquire_uninstall_lock(
        ctx.state_dir, pid=90210, start_time_fn=lambda pid: 100
    )
    assert acquired is True

    # The sweep probes the recorded pid for real, and an unknown start time is
    # only stale when the process is proven gone — pin both halves instead of
    # depending on whether this host happens to have a pid 90210.
    real_read_text = Path.read_text

    def read_text_without_proc(self: Path, *args: object, **kwargs: object) -> str:
        if str(self).startswith("/proc/"):
            raise FileNotFoundError(2, "No such file or directory", str(self))
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", read_text_without_proc)
    monkeypatch.setattr(uninstall_state, "_pid_exists", lambda pid: False)

    uninstall_exec._delete_uninstall_state(install._uninstall_deps(), ctx)

    assert uninstall_state.read_lock(lock_path) is None


# ── package removal execution ───────────────────────────────────────────────

def _package_baseline(*transactions):
    baseline = uninstall_state.Baseline()
    for kwargs in transactions:
        uninstall_state.record_transaction(baseline, **kwargs)
    return baseline


def test_execute_package_phase_removes_freshly_installed_package(home, monkeypatch):
    baseline = _package_baseline(
        {
            "manager": "apt",
            "requested": ["eza"],
            "before": {},
            "after": {"eza": "0.18.0-1"},
            "captured_at": "t1",
            "epoch": {},
        }
    )
    ledger = uninstall_state.UninstallLedger(uninstall_state.uninstall_ledger_path(home / "state"))
    removed = []

    def run(cmd, **kwargs):
        if cmd[0] == "dpkg-query":
            return install.CommandResult(True, "eza\t0.18.0-1\n")
        if cmd == ["sudo", "apt-get", "remove", "-y", "eza"]:
            removed.append("eza")
            return install.CommandResult(True)
        raise AssertionError(f"unexpected command: {cmd!r}")

    monkeypatch.setattr(install, "run_command", run)
    result = install.execute_package_phase(make_ctx(home), baseline, ledger)

    assert result is True
    assert removed == ["eza"]
    assert ledger.completed_keys() == {"package:apt/eza"}


def test_execute_package_phase_never_touches_already_absent_package(home, monkeypatch):
    """Already-absent (preserved) packages aren't ledger-tracked at all — nothing
    to retry, since preflight already showed nothing needed doing."""
    baseline = _package_baseline(
        {
            "manager": "apt",
            "requested": ["eza"],
            "before": {},
            "after": {"eza": "0.18.0-1"},
            "captured_at": "t1",
            "epoch": {},
        }
    )
    ledger = uninstall_state.UninstallLedger(uninstall_state.uninstall_ledger_path(home / "state"))

    def run(cmd, **kwargs):
        if cmd[0] == "dpkg-query":
            return install.CommandResult(True, "")  # eza already removed by the user
        raise AssertionError(f"unexpected command: {cmd!r} — nothing to remove")

    monkeypatch.setattr(install, "run_command", run)
    install.execute_package_phase(make_ctx(home), baseline, ledger)
    assert ledger.entries() == []


@pytest.mark.regression(
    "apt-rdepends-header-read-as-a-dependency",
    "AssertionError: assert 'unresolved: ... probe in-use' == 'ok'",
)
def test_execute_package_phase_removes_introduced_dependency_when_nothing_depends_on_it(
    home, monkeypatch
):
    """apt always prints `<pkg>` + `Reverse Depends:`; no rows means no dependents."""
    baseline = _package_baseline(
        {
            "manager": "apt",
            "requested": ["eza"],
            "before": {},
            "after": {"eza": "0.18.0-1", "libgit2": "1.7-1"},
            "captured_at": "t1",
            "epoch": {},
        }
    )
    ledger = uninstall_state.UninstallLedger(uninstall_state.uninstall_ledger_path(home / "state"))
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[0] == "dpkg-query":
            return install.CommandResult(True, "eza\t0.18.0-1\nlibgit2\t1.7-1\n")
        if cmd[:3] == ["apt-cache", "rdepends", "--installed"]:
            return install.CommandResult(True, "libgit2\nReverse Depends:\n")
        if cmd[0] == "sudo":
            return install.CommandResult(True)
        raise AssertionError(f"unexpected command: {cmd!r}")

    monkeypatch.setattr(install, "run_command", run)
    install.execute_package_phase(make_ctx(home), baseline, ledger)

    assert uninstall_state.package_key("apt", "libgit2") in ledger.completed_keys()
    libgit2_entry = next(
        e for e in ledger.entries() if e["key"] == "package:apt/libgit2"
    )
    assert libgit2_entry["outcome"] == "ok"
    assert ["apt-cache", "rdepends", "--installed", "libgit2"] in calls
    # An ``ok`` outcome has to mean the removal itself was issued, not just
    # that the probe came back empty.
    assert ["sudo", "apt-get", "remove", "-y", "libgit2"] in calls


def test_execute_package_phase_keeps_the_dependency_probe_for_a_rerequest(
    home, monkeypatch
):
    """A later no-op request must not turn a dependency into an unprobed remove."""
    baseline = _package_baseline(
        {
            "manager": "apt",
            "requested": ["eza"],
            "before": {},
            "after": {"eza": "0.18.0-1", "libgit2": "1.7-1"},
            "captured_at": "t1",
            "epoch": {},
        },
        {
            "manager": "apt",
            "requested": ["libgit2"],
            "before": {"eza": "0.18.0-1", "libgit2": "1.7-1"},
            "after": {"eza": "0.18.0-1", "libgit2": "1.7-1"},
            "captured_at": "t2",
        },
    )
    ledger = uninstall_state.UninstallLedger(uninstall_state.uninstall_ledger_path(home / "state"))
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[0] == "dpkg-query":
            return install.CommandResult(True, "eza\t0.18.0-1\nlibgit2\t1.7-1\n")
        if cmd[:3] == ["apt-cache", "rdepends", "--installed"]:
            return install.CommandResult(True, "libgit2\nReverse Depends:\n")
        if cmd[0] == "sudo":
            return install.CommandResult(True)
        raise AssertionError(f"unexpected command: {cmd!r}")

    monkeypatch.setattr(install, "run_command", run)
    install.execute_package_phase(make_ctx(home), baseline, ledger)

    # The probe is what distinguishes the dependency path from a direct removal.
    assert ["apt-cache", "rdepends", "--installed", "libgit2"] in calls
    assert ["sudo", "apt-get", "remove", "-y", "libgit2"] in calls


def test_execute_package_phase_blocks_introduced_dependency_when_still_needed(
    home, monkeypatch
):
    baseline = _package_baseline(
        {
            "manager": "apt",
            "requested": ["eza"],
            "before": {},
            "after": {"eza": "0.18.0-1", "libgit2": "1.7-1"},
            "captured_at": "t1",
            "epoch": {},
        }
    )
    ledger = uninstall_state.UninstallLedger(uninstall_state.uninstall_ledger_path(home / "state"))

    def run(cmd, **kwargs):
        if cmd[0] == "dpkg-query":
            return install.CommandResult(True, "eza\t0.18.0-1\nlibgit2\t1.7-1\n")
        if cmd[:3] == ["apt-cache", "rdepends", "--installed"]:
            return install.CommandResult(
                True, "libgit2\nReverse Depends:\n  other-pkg\n"
            )
        if cmd == ["sudo", "apt-get", "remove", "-y", "eza"]:
            return install.CommandResult(True)
        raise AssertionError(f"unexpected command: {cmd!r}")

    monkeypatch.setattr(install, "run_command", run)
    install.execute_package_phase(make_ctx(home), baseline, ledger)

    libgit2_entry = next(
        e for e in ledger.entries() if e["key"] == "package:apt/libgit2"
    )
    assert libgit2_entry["outcome"].startswith("unresolved")
    # Not merely unproven: a named dependent was read as one, so the probe's
    # own verdict is what blocked the removal.
    assert "in-use" in libgit2_entry["outcome"]


def test_execute_package_phase_blocks_dependency_removal_on_failed_probe(
    home, monkeypatch
):
    baseline = _package_baseline(
        {
            "manager": "apt",
            "requested": ["eza"],
            "before": {},
            "after": {"eza": "0.18.0-1", "libgit2": "1.7-1"},
            "captured_at": "t1",
            "epoch": {},
        }
    )
    ledger = uninstall_state.UninstallLedger(uninstall_state.uninstall_ledger_path(home / "state"))

    def run(cmd, **kwargs):
        if cmd[0] == "dpkg-query":
            return install.CommandResult(True, "eza\t0.18.0-1\nlibgit2\t1.7-1\n")
        if cmd[:3] == ["apt-cache", "rdepends", "--installed"]:
            # A recognized (header-only) answer from a probe that still failed:
            # the ``ok`` guard, not the shape, is what makes this unproven.
            return install.CommandResult(False, "libgit2\nReverse Depends:\n")
        if cmd == ["sudo", "apt-get", "remove", "-y", "eza"]:
            return install.CommandResult(True)
        raise AssertionError(f"unexpected command: {cmd!r}")

    monkeypatch.setattr(install, "run_command", run)
    install.execute_package_phase(make_ctx(home), baseline, ledger)

    libgit2_entry = next(
        e for e in ledger.entries() if e["key"] == "package:apt/libgit2"
    )
    assert libgit2_entry["outcome"].startswith("unresolved")


def test_execute_package_phase_downgrades_an_upgraded_package(home, monkeypatch):
    baseline = _package_baseline(
        {
            "manager": "apt",
            "requested": ["neovim"],
            "before": {"neovim": "0.9.0-1"},
            "after": {"neovim": "0.10.0-1"},
            "captured_at": "t1",
            "epoch": {"neovim": "0.9.0-1"},
        }
    )
    ledger = uninstall_state.UninstallLedger(uninstall_state.uninstall_ledger_path(home / "state"))
    live = {"neovim": "0.10.0-1"}

    def run(cmd, **kwargs):
        if cmd[0] == "dpkg-query":
            return install.CommandResult(True, f"neovim\t{live['neovim']}\n")
        if cmd[:4] == ["sudo", "apt-get", "install", "-y"]:
            live["neovim"] = "0.9.0-1"
            return install.CommandResult(True)
        raise AssertionError(f"unexpected command: {cmd!r}")

    monkeypatch.setattr(install, "run_command", run)
    result = install.execute_package_phase(make_ctx(home), baseline, ledger)

    assert result is True
    entry = next(e for e in ledger.entries() if e["key"] == "package:apt/neovim")
    assert entry["outcome"] == "ok"
    assert entry["action"] == "downgrade"


def test_execute_package_phase_halts_on_changed_state_then_failed_downgrade(
    home, monkeypatch
):
    """tmux (t1, earlier) precedes neovim (t2, later); reverse order means
    neovim is processed *first* and its halt must stop tmux from ever
    being reached."""
    baseline = _package_baseline(
        {
            "manager": "apt",
            "requested": ["tmux"],
            "before": {},
            "after": {"tmux": "3.4-1"},
            "captured_at": "t1",
            "epoch": {},
        },
        {
            "manager": "apt",
            "requested": ["neovim"],
            "before": {"neovim": "0.9.0-1"},
            "after": {"neovim": "0.10.0-1"},
            "captured_at": "t2",
        },
    )
    ledger = uninstall_state.UninstallLedger(uninstall_state.uninstall_ledger_path(home / "state"))
    live = {"neovim": "0.10.0-1", "tmux": "3.4-1"}

    def run(cmd, **kwargs):
        if cmd[0] == "dpkg-query":
            output = "".join(f"{n}\t{v}\n" for n, v in live.items())
            return install.CommandResult(True, output)
        if cmd[:4] == ["sudo", "apt-get", "install", "-y"]:
            # The downgrade command "partially" changes live state, then fails.
            live["neovim"] = "0.9.5-1"
            return install.CommandResult(False)
        raise AssertionError(
            f"unexpected command: {cmd!r} — tmux should never be reached"
        )

    monkeypatch.setattr(install, "run_command", run)
    result = install.execute_package_phase(make_ctx(home), baseline, ledger)

    assert result is False  # halted -> caller must skip the runtime phase too
    entry = next(e for e in ledger.entries() if e["key"] == "package:apt/neovim")
    assert entry["outcome"] == "halt: changed-state-then-failed downgrade"
    # tmux (the earlier transaction, processed after neovim in reverse
    # order) was never reached because the phase halted first.
    assert not any(e["key"] == "package:apt/tmux" for e in ledger.entries())


def test_execute_package_phase_skips_already_ledger_completed(home, monkeypatch):
    baseline = _package_baseline(
        {
            "manager": "apt",
            "requested": ["eza"],
            "before": {},
            "after": {"eza": "0.18.0-1"},
            "captured_at": "t1",
            "epoch": {},
        }
    )
    ledger = uninstall_state.UninstallLedger(uninstall_state.uninstall_ledger_path(home / "state"))
    ledger.record("package:apt/eza", "remove", "ok")

    def run(cmd, **kwargs):
        raise AssertionError("a ledger-complete package must never be re-probed")

    monkeypatch.setattr(install, "run_command", run)
    install.execute_package_phase(make_ctx(home), baseline, ledger)


def test_execute_uninstall_skips_runtime_phase_after_package_halt(home, monkeypatch):
    baseline = _package_baseline(
        {
            "manager": "apt",
            "requested": ["neovim"],
            "before": {"neovim": "0.9.0-1"},
            "after": {"neovim": "0.10.0-1"},
            "captured_at": "t1",
            "epoch": {"neovim": "0.9.0-1"},
        }
    )
    ctx = make_ctx(home)
    runtime_key = uninstall_state.runtime_key(ctx.home / ".nvm")
    report = {
        runtime_key: uninstall_state.Classification(
            uninstall_state.BUCKET_OWNED, uninstall_state.ACTION_REMOVE, "absent at baseline, now present"
        )
    }

    live = {"neovim": "0.10.0-1"}

    def run(cmd, **kwargs):
        if cmd[0] == "dpkg-query":
            return install.CommandResult(True, f"neovim\t{live['neovim']}\n")
        if cmd[:4] == ["sudo", "apt-get", "install", "-y"]:
            live["neovim"] = "0.9.5-1"  # partially changed, then fails
            return install.CommandResult(False)
        raise AssertionError(
            f"unexpected command: {cmd!r} — runtime phase must be skipped"
        )

    monkeypatch.setattr(install, "run_command", run)
    ledger = install.execute_uninstall(ctx, baseline, report)

    assert runtime_key not in ledger.completed_keys()


# ── service/linger execution, end to end through do_uninstall ─────────────────


def _fresh_managed_services_live(*, linger=False):
    """Initial per-unit + shared-linger state for _watchcommit_run_command.

    Linger is one shared, top-level value (a single machine-wide toggle,
    not owned by any one service) while enabled/active are tracked
    per-unit under ``"units"``.
    """
    return {
        "units": {
            service.unit: {"enabled": False, "active": False}
            for service in install.MANAGED_SERVICES
        },
        "linger": linger,
    }


def _watchcommit_run_command(live, *, other_enabled_units=""):
    """A run_command fake covering every MANAGED_SERVICES unit's full
    enable/disable + linger cycle. ``live`` is the shape returned by
    :func:`_fresh_managed_services_live` — routes each command to its own
    unit's state (never a value shared across units) so a bug that
    hardcodes one unit inside the generalized install.py loop surfaces as
    a test failure instead of being masked by the other unit's state.
    """
    units = live["units"]

    def run(cmd, **kwargs):
        if cmd == ["systemctl", "--user", "show-environment"]:
            return install.CommandResult(True, "")
        if cmd == ["systemctl", "--user", "daemon-reload"]:
            return install.CommandResult(True)
        if cmd == ["loginctl", "show-user", "testuser", "--property=Linger"]:
            return install.CommandResult(
                True, "Linger=yes" if live["linger"] else "Linger=no"
            )
        if cmd == ["loginctl", "enable-linger", "testuser"]:
            live["linger"] = True
            return install.CommandResult(True)
        if cmd == ["loginctl", "disable-linger", "testuser"]:
            live["linger"] = False
            return install.CommandResult(True)
        if cmd == [
            "systemctl",
            "--user",
            "list-unit-files",
            "--state=enabled",
            "--no-legend",
        ]:
            return install.CommandResult(True, other_enabled_units)
        if len(cmd) == 4 and cmd[:3] == ["systemctl", "--user", "is-enabled"]:
            unit = cmd[3]
            if unit not in units:
                raise AssertionError(f"unexpected command: {cmd!r}")
            enabled = units[unit]["enabled"]
            return install.CommandResult(enabled, "enabled" if enabled else "disabled")
        if len(cmd) == 4 and cmd[:3] == ["systemctl", "--user", "is-active"]:
            unit = cmd[3]
            if unit not in units:
                raise AssertionError(f"unexpected command: {cmd!r}")
            active = units[unit]["active"]
            return install.CommandResult(active, "active" if active else "inactive")
        if len(cmd) == 5 and cmd[:4] == ["systemctl", "--user", "enable", "--now"]:
            unit = cmd[4]
            if unit not in units:
                raise AssertionError(f"unexpected command: {cmd!r}")
            units[unit]["enabled"] = True
            units[unit]["active"] = True
            return install.CommandResult(True)
        if len(cmd) == 5 and cmd[:4] == ["systemctl", "--user", "disable", "--now"]:
            unit = cmd[4]
            if unit not in units:
                raise AssertionError(f"unexpected command: {cmd!r}")
            units[unit]["enabled"] = False
            units[unit]["active"] = False
            return install.CommandResult(True)
        raise AssertionError(f"unexpected command: {cmd!r}")

    return run


# ── --check-links: read-only links.toml audit ──────────────────────────────


CHECK_LINKS_TOML = """\
[[link]]
src = "zsh/.zshrc"
dest = "~/.zshrc"

[[link]]
src = "claude/CLAUDE.md"
dest = "~/.claude/CLAUDE.md"
harness = "claude"

[[link]]
src = "copilot/instructions.md"
dest = "~/.copilot/instructions.md"
harness = "copilot"

[[link]]
src = "karabiner/karabiner.json"
dest = "~/.config/karabiner/karabiner.json"
platform = "mac"
"""


@pytest.fixture
def fake_repo(tmp_path):
    """A throwaway repo with its own links.toml.

    Deliberately not the real REPO_ROOT: these tests delete and rename
    sources to provoke findings, which must never touch tracked files.
    """
    repo = tmp_path / "repo"
    for relative in (
        "zsh/.zshrc",
        "claude/CLAUDE.md",
        "copilot/instructions.md",
        "karabiner/karabiner.json",
    ):
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{relative}\n")
    (repo / "links.toml").write_text(CHECK_LINKS_TOML)
    # The audit now asks whether a checkout is the primary one or a worktree,
    # so the fixtures have to carry the git signature that answers it: a
    # directory here, a `gitdir:` file in other_checkout below.
    (repo / ".git").mkdir()
    return repo


def wire_check_links(ctx, *pairs):
    """Symlink the given (src, dest) relative pairs, recording them as an install."""
    for src, dest in pairs:
        install.symlink(ctx, ctx.repo_root / src, install.expand_dest(dest, ctx.home))


def snapshot_tree(root):
    """Record every path under ``root`` with enough detail to detect a mutation."""
    state = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            state[str(path)] = ("symlink", os.readlink(path))
        elif path.is_dir():
            state[str(path)] = ("dir", "")
        else:
            state[str(path)] = ("file", path.read_text())
    return state


def check_links_ctx(home, fake_repo, **kwargs):
    kwargs.setdefault("harnesses", ("claude", "copilot"))
    return make_ctx(home, repo_root=fake_repo, **kwargs)


def test_check_links_clean_state_reports_nothing(home, fake_repo, capsys):
    ctx = check_links_ctx(home, fake_repo)
    wire_check_links(
        ctx,
        ("zsh/.zshrc", "~/.zshrc"),
        ("claude/CLAUDE.md", "~/.claude/CLAUDE.md"),
        ("copilot/instructions.md", "~/.copilot/instructions.md"),
    )
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 0
    assert "every applicable link is" in out
    for bucket in install.CHECK_BUCKETS:
        assert f"{bucket} (" not in out


def test_check_links_detects_broken_source(home, fake_repo, capsys):
    ctx = check_links_ctx(home, fake_repo)
    wire_check_links(ctx, ("zsh/.zshrc", "~/.zshrc"))
    (fake_repo / "zsh" / ".zshrc").unlink()
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 1
    assert "broken-source (1)" in out
    assert "~/.zshrc" in out
    assert "no longer exists in the repo" in out


def test_check_links_detects_orphaned_link(home, fake_repo, capsys):
    """A dest the manifest recorded that links.toml no longer produces."""
    ctx = check_links_ctx(home, fake_repo)
    orphan = home / ".oldrc"
    orphan.symlink_to(fake_repo / "zsh" / ".zshrc")
    ctx.manifest.record_symlink(orphan, fake_repo / "zsh" / ".zshrc")
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 1
    assert "orphaned (1)" in out
    assert "~/.oldrc" in out
    assert "no links.toml entry produces it anymore" in out


def test_check_links_ignores_orphan_already_removed(home, fake_repo, capsys):
    """A recorded dest that a past rollback already deleted is not a finding."""
    ctx = check_links_ctx(home, fake_repo)
    wire_check_links(ctx, ("zsh/.zshrc", "~/.zshrc"))
    ctx.manifest.record_symlink(home / ".oldrc", fake_repo / "zsh" / ".zshrc")
    capsys.readouterr()

    assert install.do_check_links(ctx) == 0


def test_check_links_ignores_gated_off_entry_as_orphan(home, fake_repo, capsys):
    """A mac-only entry seen from Linux is gated off, not removed from links.toml."""
    ctx = check_links_ctx(home, fake_repo, system="Linux")
    wire_check_links(ctx, ("zsh/.zshrc", "~/.zshrc"))
    karabiner = home / ".config" / "karabiner" / "karabiner.json"
    karabiner.parent.mkdir(parents=True)
    karabiner.symlink_to(fake_repo / "karabiner" / "karabiner.json")
    ctx.manifest.record_symlink(karabiner, fake_repo / "karabiner" / "karabiner.json")
    capsys.readouterr()

    assert install.do_check_links(ctx) == 0


def test_check_links_detects_wrong_target(home, fake_repo, capsys):
    ctx = check_links_ctx(home, fake_repo)
    dest = home / ".zshrc"
    dest.symlink_to(fake_repo / "claude" / "CLAUDE.md")
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 1
    assert "wrong-target (1)" in out
    assert f"but links.toml says {fake_repo / 'zsh' / '.zshrc'}" in out


PERSONAL_OVERLAY_LINKS_TOML = """\
[[link]]
src = "claude/CORE_INSTRUCTIONS.md"
dest = "~/.claude/CLAUDE.md"
harness = "claude"
"""


def make_personal_overlay_repo(tmp_path):
    """A throwaway repo with a single CORE_INSTRUCTIONS.md-style entry."""
    repo = tmp_path / "repo"
    (repo / "claude").mkdir(parents=True)
    (repo / "claude" / "CORE_INSTRUCTIONS.md").write_text("core\n")
    (repo / "links.toml").write_text(PERSONAL_OVERLAY_LINKS_TOML)
    (repo / ".git").mkdir()
    return repo


def test_check_links_exempts_dotfiles_composed_personal_overlay(home, tmp_path, capsys):
    """The 2026-09-09 false positive: do_check_links must not flag a
    destination dotfiles legitimately recomposes with a personal overlay."""
    repo = make_personal_overlay_repo(tmp_path)
    composed = home / "dotfiles" / "claude" / "global-instructions.md"
    composed.parent.mkdir(parents=True)
    composed.write_text("composed\n")
    ctx = check_links_ctx(home, repo, harnesses=("claude",))
    dest = home / ".claude" / "CLAUDE.md"
    dest.parent.mkdir(parents=True)
    dest.symlink_to(composed)
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 0
    assert "wrong-target" not in out


def test_check_links_still_flags_broken_personal_overlay_link(home, tmp_path, capsys):
    """The exemption is narrow: a link at the same destination pointing
    somewhere unrelated is still real drift, dotfiles present or not."""
    repo = make_personal_overlay_repo(tmp_path)
    (home / "dotfiles" / "claude").mkdir(parents=True)
    (home / "dotfiles" / "claude" / "global-instructions.md").write_text("composed\n")
    ctx = check_links_ctx(home, repo, harnesses=("claude",))
    dest = home / ".claude" / "CLAUDE.md"
    dest.parent.mkdir(parents=True)
    dest.symlink_to(home / "somewhere-else.md")
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 1
    assert "wrong-target (1)" in out


def _wire_composed(home, repo, core_text):
    """Overlay present, composed from ``core_text``, CLAUDE.md linked to it."""
    overlay = _overlay(home, "mine\n")
    composed = _composed(home)
    composed.parent.mkdir(parents=True)
    composed.write_text(
        link_inspect.compose_instructions(core_text, overlay.read_text())
    )
    dest = home / ".claude" / "CLAUDE.md"
    dest.parent.mkdir(parents=True)
    dest.symlink_to(composed)
    return composed


def test_check_links_clean_with_current_composed_instructions(home, tmp_path, capsys):
    repo = make_personal_overlay_repo(tmp_path)
    _wire_composed(home, repo, "core\n")
    ctx = check_links_ctx(home, repo, harnesses=("claude",))
    capsys.readouterr()

    assert install.do_check_links(ctx) == 0


def test_check_links_flags_composed_instructions_older_than_core(
    home, tmp_path, capsys
):
    """A core edit merged without a reinstall: the link is right, the content
    is not, and only the content comparison can tell."""
    repo = make_personal_overlay_repo(tmp_path)
    _wire_composed(home, repo, "an older core\n")
    ctx = check_links_ctx(home, repo, harnesses=("claude",))
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 1
    assert "stale-composed (1)" in out
    assert "wrong-target" not in out


def test_check_links_and_install_agree_a_crlf_copy_is_not_current(
    home, tmp_path, capsys
):
    """Install compares bytes, so the audit must too: a copy install would
    rewrite is not reported clean."""
    repo = make_personal_overlay_repo(tmp_path)
    composed = _wire_composed(home, repo, "core\n")
    composed.write_bytes(composed.read_bytes().replace(b"\n", b"\r\n"))
    ctx = check_links_ctx(home, repo, harnesses=("claude",))
    capsys.readouterr()

    assert install.do_check_links(ctx) == 1
    assert "stale-composed (1)" in capsys.readouterr().out


def test_check_links_flags_core_linked_while_an_overlay_exists(
    home, tmp_path, capsys
):
    """Bare core linked with an overlay on disk drops the personal layer."""
    repo = make_personal_overlay_repo(tmp_path)
    _overlay(home, "mine\n")
    dest = home / ".claude" / "CLAUDE.md"
    dest.parent.mkdir(parents=True)
    dest.symlink_to(repo / "claude" / "CORE_INSTRUCTIONS.md")
    ctx = check_links_ctx(home, repo, harnesses=("claude",))
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 1
    assert "wrong-target (1)" in out


def test_check_links_audits_personal_overlay_normally_without_dotfiles(
    home, tmp_path, capsys
):
    """No ~/dotfiles checkout: the destination must audit against
    CORE_INSTRUCTIONS.md exactly like any other entry, no exemption."""
    repo = make_personal_overlay_repo(tmp_path)
    assert not (home / "dotfiles").exists()
    ctx = check_links_ctx(home, repo, harnesses=("claude",))
    dest = home / ".claude" / "CLAUDE.md"
    dest.parent.mkdir(parents=True)
    dest.symlink_to(home / "somewhere-else.md")
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 1
    assert "wrong-target (1)" in out


def make_checkout(root, *, main):
    """Build a second checkout of this repo that _is_repo_checkout() accepts.

    `main` picks the git signature that tells the two apart on disk: a primary
    checkout carries `.git` as a directory, a `git worktree add` checkout
    carries it as a file holding a `gitdir:` pointer. That is the whole
    discriminator, and it needs no subprocess -- which matters here, since the
    suite blocks real subprocess calls.
    """
    for relative in ("zsh/.zshrc", "claude/CLAUDE.md"):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{relative}\n")
    (root / "links.toml").write_text(CHECK_LINKS_TOML)
    (root / "install.py").write_text("# stand-in\n")
    if main:
        (root / ".git").mkdir()
    else:
        (root / ".git").write_text("gitdir: /somewhere/.git/worktrees/wt\n")
    return root


# THE HAZARD, pinned. Three times now a live link has been hand-pointed into a
# worktree for a live verification and left there; when the worktree was
# removed the link dangled and the extension silently stopped loading
# (custom-footer.ts, then permission-gate.ts and swarm-tool.ts on 2026-09-02).
# The audit excused every one of them: it only asked "a different checkout?",
# never "which one is canonical?", so it filed them as a benign note and
# exited 0 while quietly dropping them from the audited count.
def test_check_links_reports_a_link_pointing_into_a_worktree(home, tmp_path, capsys):
    main = make_checkout(tmp_path / "repo", main=True)
    worktree = make_checkout(tmp_path / "repo-wt", main=False)
    ctx = check_links_ctx(home, main)
    dest = home / ".zshrc"
    dest.symlink_to(worktree / "zsh" / ".zshrc")
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 1
    assert "wrong-target (1)" in out
    assert str(worktree / "zsh" / ".zshrc") in out


# The inverse direction is normal and must stay silent: this repo mandates
# worktree-first development, so auditing from a worktree while the machine's
# links point at the main checkout is the expected state, not drift.
def test_check_links_stays_quiet_auditing_from_a_worktree(home, tmp_path, capsys):
    main = make_checkout(tmp_path / "repo", main=True)
    worktree = make_checkout(tmp_path / "repo-wt", main=False)
    ctx = check_links_ctx(home, worktree)
    dest = home / ".zshrc"
    dest.symlink_to(main / "zsh" / ".zshrc")
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 0
    assert "wrong-target" not in out


def test_check_links_detects_real_file_where_a_link_belongs(home, fake_repo, capsys):
    ctx = check_links_ctx(home, fake_repo)
    (home / ".zshrc").write_text("hand-written\n")
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 1
    assert "not-a-symlink (1)" in out
    assert (
        f"a real file sits where a symlink to {fake_repo / 'zsh' / '.zshrc'} "
        "belongs" in out
    )


def test_check_links_ignores_unrelated_files(home, fake_repo, capsys):
    """Files and symlinks the installer never owned are none of its business."""
    ctx = check_links_ctx(home, fake_repo)
    wire_check_links(ctx, ("zsh/.zshrc", "~/.zshrc"))
    (home / ".bashrc").write_text("not ours\n")
    (home / ".dangling").symlink_to(home / "nowhere")
    (home / "notes").mkdir()
    capsys.readouterr()

    assert install.do_check_links(ctx) == 0


def test_check_links_ignores_uninstalled_entries_when_opted_out(home, fake_repo, capsys):
    """A dest that simply was never installed is ignored with report_uninstalled=False."""
    ctx = check_links_ctx(home, fake_repo, report_uninstalled=False)
    capsys.readouterr()

    assert install.do_check_links(ctx) == 0


def test_check_links_without_harness_widens_to_every_harness(home, fake_repo, capsys):
    """No --harness audits all harnesses, so a copilot link is still checked."""
    wiring = check_links_ctx(home, fake_repo)
    wire_check_links(wiring, ("copilot/instructions.md", "~/.copilot/instructions.md"))
    (fake_repo / "copilot" / "instructions.md").unlink()
    capsys.readouterr()

    code = install.do_check_links(check_links_ctx(home, fake_repo, harnesses=()))

    out = capsys.readouterr().out
    assert code == 1
    assert "broken-source (1)" in out
    assert "~/.copilot/instructions.md" in out


def test_check_links_reports_several_buckets_at_once(home, fake_repo, capsys):
    ctx = check_links_ctx(home, fake_repo)
    wire_check_links(
        ctx,
        ("zsh/.zshrc", "~/.zshrc"),
        ("claude/CLAUDE.md", "~/.claude/CLAUDE.md"),
    )
    (fake_repo / "zsh" / ".zshrc").unlink()
    orphan = home / ".oldrc"
    orphan.symlink_to(fake_repo / "claude" / "CLAUDE.md")
    ctx.manifest.record_symlink(orphan, fake_repo / "claude" / "CLAUDE.md")
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 1
    assert "broken-source (1)" in out
    assert "orphaned (1)" in out
    assert "2 link problem(s) found" in out


def test_check_links_changes_nothing_on_disk(home, fake_repo, capsys):
    """The whole point: an audit that finds problems still fixes none of them."""
    ctx = check_links_ctx(home, fake_repo)
    wire_check_links(
        ctx,
        ("zsh/.zshrc", "~/.zshrc"),
        ("claude/CLAUDE.md", "~/.claude/CLAUDE.md"),
    )
    (fake_repo / "zsh" / ".zshrc").unlink()
    (home / ".copilot").mkdir()
    (home / ".copilot" / "instructions.md").write_text("hand-written\n")
    orphan = home / ".oldrc"
    orphan.symlink_to(fake_repo / "claude" / "CLAUDE.md")
    ctx.manifest.record_symlink(orphan, fake_repo / "claude" / "CLAUDE.md")

    before_home = snapshot_tree(home)
    before_repo = snapshot_tree(fake_repo)

    assert install.do_check_links(ctx) == 1

    assert snapshot_tree(home) == before_home
    assert snapshot_tree(fake_repo) == before_repo


def test_check_links_missing_links_toml_exits_2(home, tmp_path, monkeypatch, capsys):
    empty_repo = tmp_path / "empty"
    empty_repo.mkdir()
    ctx = make_ctx(home, repo_root=empty_repo)
    monkeypatch.setattr(install, "build_context", lambda opts: ctx)

    code = install.main(["--check-links"])

    assert code == 2
    assert "could not read the symlink table" in capsys.readouterr().err


def test_main_dispatches_check_links_without_installing(
    home, fake_repo, monkeypatch, capsys
):
    ctx = check_links_ctx(home, fake_repo)
    wire_check_links(ctx, ("zsh/.zshrc", "~/.zshrc"))
    monkeypatch.setattr(install, "build_context", lambda opts: ctx)
    monkeypatch.setattr(
        install,
        "run_install",
        lambda *a, **k: pytest.fail("--check-links must not run the installer"),
    )

    assert install.main(["--check-links"]) == 0
    assert "links.toml audit (read-only)" in capsys.readouterr().out


def test_check_links_alone_parses():
    opts = install.parse_args(["--check-links"])
    assert opts.check_links is True
    assert opts.harnesses == ()


def test_check_links_accepts_harness_and_profile():
    opts = install.parse_args(["--check-links", "--harness=claude", "--profile=work"])
    assert opts.check_links is True
    assert opts.harnesses == ("claude",)
    assert opts.profile == "work"


def test_check_links_accepts_report_uninstalled():
    opts = install.parse_args(["--check-links", "--report-uninstalled"])
    assert opts.check_links is True
    assert opts.report_uninstalled is True


@pytest.mark.parametrize(
    "argv",
    [
        ["--check-links", "--rollback"],
        ["--check-links", "--wipe"],
        ["--check-links", "--force"],
        ["--check-links", "--reseed"],
        ["--check-links", "--dry-run"],
    ],
)
def test_check_links_rejects_mutating_flags(argv, capsys):
    code, err = parse_error(argv, capsys)
    assert code == 2
    assert "--check-links must be used alone, apart from --harness and --profile" in err


def test_uninstall_takes_precedence_over_check_links(capsys):
    """--uninstall --check-links names the --uninstall conflict, matching --rollback."""
    code, err = parse_error(["--uninstall", "--check-links"], capsys)
    assert code == 2
    assert "--uninstall must be used alone" in err


def test_usage_documents_check_links(capsys):
    with pytest.raises(SystemExit):
        install.parse_args(["--help"])
    assert "--check-links" in capsys.readouterr().out


def test_usage_mentions_every_check_links_bucket(capsys):
    """CHECK_BUCKETS has grown without the hand-written --help text keeping
    pace before (twice: unmanaged, then never-installed) and nothing caught
    it either time. This makes a future miss a hard test failure instead of
    something a human has to notice by hand."""
    with pytest.raises(SystemExit):
        install.parse_args(["--help"])
    out = capsys.readouterr().out
    for bucket in install.CHECK_BUCKETS:
        assert bucket in out, f"--help text is missing the {bucket!r} bucket"


# ── --check-links --report-uninstalled: never-installed detection ──────────


def test_check_links_never_installed_fires_with_flag(home, fake_repo, capsys):
    """Applicable, src exists, dest missing, no manifest record: a real gap."""
    ctx = check_links_ctx(home, fake_repo, report_uninstalled=True)
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 1
    assert "never-installed" in out


def test_check_links_never_installed_fires_without_flag(home, fake_repo, capsys):
    """An applicable missing link fires never-installed by default (no flag needed)."""
    ctx = check_links_ctx(home, fake_repo)
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 1
    assert "never-installed" in out


def test_check_links_never_installed_silent_with_no_report_uninstalled_flag(
    home, fake_repo, capsys
):
    """The opt-out flag suppresses never-installed detection."""
    ctx = check_links_ctx(home, fake_repo, report_uninstalled=False)
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 0
    assert "never-installed" not in out


def test_check_links_never_installed_silent_when_manifest_recorded(
    home, fake_repo, capsys
):
    """A dest with prior manifest history is a legitimate removal, not a gap.

    The claude and copilot rows are also wired so they cannot fire and mask
    the assertion about zsh specifically.
    """
    ctx = check_links_ctx(home, fake_repo, report_uninstalled=True)
    wire_check_links(
        ctx,
        ("zsh/.zshrc", "~/.zshrc"),
        ("claude/CLAUDE.md", "~/.claude/CLAUDE.md"),
        ("copilot/instructions.md", "~/.copilot/instructions.md"),
    )
    (home / ".zshrc").unlink()
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 0
    assert "never-installed" not in out


def test_check_links_never_installed_silent_for_gated_off_row(home, fake_repo, capsys):
    """A row never applicable on this machine never counts as never-installed.

    Scoped to just ``claude`` so the ``copilot`` row is not applicable, while
    the zsh and claude rows are wired so they cannot also fire and mask the
    assertion.
    """
    ctx = check_links_ctx(
        home, fake_repo, harnesses=("claude",), report_uninstalled=True
    )
    wire_check_links(
        ctx,
        ("zsh/.zshrc", "~/.zshrc"),
        ("claude/CLAUDE.md", "~/.claude/CLAUDE.md"),
    )
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 0
    assert "never-installed" not in out


def test_check_links_never_installed_silent_for_dual_fault(home, fake_repo, capsys):
    """No dest and no src: a different, pre-existing, out-of-scope gap.

    The claude and copilot rows are also wired so they cannot fire and mask
    the assertion about zsh specifically.
    """
    ctx = check_links_ctx(home, fake_repo, report_uninstalled=True)
    wire_check_links(
        ctx,
        ("claude/CLAUDE.md", "~/.claude/CLAUDE.md"),
        ("copilot/instructions.md", "~/.copilot/instructions.md"),
    )
    (fake_repo / "zsh" / ".zshrc").unlink()
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 0
    assert "never-installed" not in out


def test_check_links_never_installed_ignores_dangling_symlink(home, fake_repo, capsys):
    """A dangling symlink is broken-source, never never-installed, flag or not.

    claude and copilot are also wired so they cannot fire never-installed
    and mask the assertion about zsh's dangling symlink.
    """
    ctx = check_links_ctx(home, fake_repo, report_uninstalled=True)
    wire_check_links(
        ctx,
        ("zsh/.zshrc", "~/.zshrc"),
        ("claude/CLAUDE.md", "~/.claude/CLAUDE.md"),
        ("copilot/instructions.md", "~/.copilot/instructions.md"),
    )
    (fake_repo / "zsh" / ".zshrc").unlink()
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 1
    assert "broken-source (1)" in out
    assert "never-installed" not in out


def test_check_links_never_installed_ignores_real_file_in_the_way(
    home, fake_repo, capsys
):
    """A real file where a symlink belongs is not-a-symlink, never never-installed.

    claude and copilot are also wired so they cannot fire never-installed
    and mask the assertion about zsh's real-file collision.
    """
    ctx = check_links_ctx(home, fake_repo, report_uninstalled=True)
    wire_check_links(
        ctx,
        ("claude/CLAUDE.md", "~/.claude/CLAUDE.md"),
        ("copilot/instructions.md", "~/.copilot/instructions.md"),
    )
    (home / ".zshrc").write_text("hand-written\n")
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 1
    assert "not-a-symlink (1)" in out
    assert "never-installed" not in out


# ── --check-links: unmanaged files in declared-exclusive directories ────────

# One declared directory is pi-only (every row inside it carries
# harness = "pi"), the other carries no harness at all, so the two exercise
# both sides of the inherited-scoping rule.
MANAGED_DIR_TOML = """\
[[link]]
src = "ext/one.ts"
dest = "~/.pi/agent/extensions/one.ts"
harness = "pi"

[[link]]
src = "scripts/one.py"
dest = "~/.claude/scripts/one.py"

[[managed_dir]]
dest = "~/.pi/agent/extensions"

[[managed_dir]]
dest = "~/.claude/scripts"
"""


@pytest.fixture
def managed_repo(tmp_path):
    """A fake repo whose links.toml declares two exclusive directories."""
    repo = tmp_path / "repo"
    for relative in ("ext/one.ts", "scripts/one.py"):
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{relative}\n")
    (repo / "links.toml").write_text(MANAGED_DIR_TOML)
    return repo


def test_check_links_declared_dirs_clean_report_nothing(home, managed_repo, capsys):
    """A declared directory holding only what links.toml produces stays quiet."""
    ctx = check_links_ctx(home, managed_repo, harnesses=("pi", "claude", "copilot"))
    wire_check_links(
        ctx,
        ("ext/one.ts", "~/.pi/agent/extensions/one.ts"),
        ("scripts/one.py", "~/.claude/scripts/one.py"),
    )
    capsys.readouterr()

    assert install.do_check_links(ctx) == 0

    assert "unmanaged (" not in capsys.readouterr().out


def test_check_links_reports_foreign_file_in_declared_dir(home, managed_repo, capsys):
    ctx = check_links_ctx(home, managed_repo, harnesses=("pi",))
    wire_check_links(ctx, ("ext/one.ts", "~/.pi/agent/extensions/one.ts"))
    (home / ".pi/agent/extensions/stray.ts").write_text("not ours\n")
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 1
    assert "unmanaged (1)" in out
    assert "~/.pi/agent/extensions/stray.ts" in out
    assert "no links.toml entry produces it" in out


def test_check_links_skips_ignored_files_in_declared_dir(home, tmp_path, capsys):
    """Foreign files matching a declared directory's ignore list are skipped."""
    repo = tmp_path / "repo"
    (repo / "ext").mkdir(parents=True)
    (repo / "ext/one.ts").write_text("ext/one.ts\n")
    (repo / "links.toml").write_text(
        "[[link]]\n"
        'src = "ext/one.ts"\n'
        'dest = "~/.pi/agent/extensions/one.ts"\n'
        'harness = "pi"\n'
        "\n"
        "[[managed_dir]]\n"
        'dest = "~/.pi/agent/extensions"\n'
        'ignore = ["herdr-*.ts", "special.json"]\n'
    )
    ctx = check_links_ctx(home, repo, harnesses=("pi",))
    wire_check_links(ctx, ("ext/one.ts", "~/.pi/agent/extensions/one.ts"))
    (home / ".pi/agent/extensions/herdr-agent-state.ts").write_text("external\n")
    (home / ".pi/agent/extensions/special.json").write_text("external\n")
    capsys.readouterr()

    assert install.do_check_links(ctx) == 0
    assert "unmanaged (" not in capsys.readouterr().out

    # Non-ignored foreign files are still caught
    (home / ".pi/agent/extensions/stray.ts").write_text("stray\n")
    capsys.readouterr()

    assert install.do_check_links(ctx) == 1
    out = capsys.readouterr().out
    assert "unmanaged (1)" in out
    assert "~/.pi/agent/extensions/stray.ts" in out
    assert "herdr-agent-state.ts" not in out


def test_check_links_skips_manifest_recorded_backup(home, managed_repo, capsys):
    """A backup whose destination is still present is live --rollback payload.

    Telling the user to delete it would destroy the only copy of their
    pre-install original, so it must never read as a foreign file.
    """
    ctx = check_links_ctx(home, managed_repo, harnesses=("claude",))
    target = home / ".claude/scripts/one.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("the user's original\n")

    install.symlink(ctx, managed_repo / "scripts/one.py", target)

    assert target.is_symlink()
    assert (home / ".claude/scripts/one.py.bak").exists()
    capsys.readouterr()

    assert install.do_check_links(ctx) == 0

    assert "unmanaged (" not in capsys.readouterr().out


def test_check_links_reports_unrecorded_bak_in_declared_dir(home, managed_repo, capsys):
    """A .bak the manifest never recorded is a stray, not rollback payload."""
    ctx = check_links_ctx(home, managed_repo, harnesses=("claude",))
    wire_check_links(ctx, ("scripts/one.py", "~/.claude/scripts/one.py"))
    (home / ".claude/scripts/one.py.bak").write_text("hand-made\n")
    capsys.readouterr()

    assert install.do_check_links(ctx) == 1

    assert "one.py.bak" in capsys.readouterr().out


def test_check_links_absent_declared_dir_is_silent(home, managed_repo, capsys):
    """A directory that was never provisioned here has nothing to audit."""
    ctx = check_links_ctx(home, managed_repo, harnesses=("pi",))
    wire_check_links(ctx, ("scripts/one.py", "~/.claude/scripts/one.py"))
    capsys.readouterr()

    assert install.do_check_links(ctx) == 0
    assert "unmanaged (" not in capsys.readouterr().out


def test_check_links_declared_dir_inherits_harness_from_its_rows(
    home, managed_repo, capsys
):
    """Scoping the run to claude must not audit a pi-only directory."""
    wire_ctx = check_links_ctx(home, managed_repo, harnesses=("pi",))
    wire_check_links(
        wire_ctx,
        ("ext/one.ts", "~/.pi/agent/extensions/one.ts"),
        ("scripts/one.py", "~/.claude/scripts/one.py"),
    )
    (home / ".pi/agent/extensions/stray.ts").write_text("not ours\n")

    claude_only = check_links_ctx(home, managed_repo, harnesses=("claude",))
    capsys.readouterr()
    assert install.do_check_links(claude_only) == 0
    assert "unmanaged (" not in capsys.readouterr().out

    with_pi = check_links_ctx(home, managed_repo, harnesses=("claude", "pi"))
    capsys.readouterr()
    assert install.do_check_links(with_pi) == 1
    assert "unmanaged (1)" in capsys.readouterr().out


def test_check_links_unharnessed_declared_dir_audited_under_any_harness(
    home, managed_repo, capsys
):
    """A declared directory whose rows carry no harness is always in scope."""
    ctx = check_links_ctx(home, managed_repo, harnesses=("copilot",))
    wire_check_links(ctx, ("scripts/one.py", "~/.claude/scripts/one.py"))
    (home / ".claude/scripts/stray.py").write_text("not ours\n")
    capsys.readouterr()

    assert install.do_check_links(ctx) == 1

    assert ".claude/scripts/stray.py" in capsys.readouterr().out


def test_check_links_skips_directories_and_junk_in_declared_dir(
    home, managed_repo, capsys
):
    ctx = check_links_ctx(home, managed_repo, harnesses=("claude",))
    wire_check_links(ctx, ("scripts/one.py", "~/.claude/scripts/one.py"))
    scripts = home / ".claude/scripts"
    (scripts / ".ruff_cache").mkdir()
    (scripts / "__pycache__").mkdir()
    (scripts / "notes.py~").write_text("editor swap\n")
    (scripts / ".hidden").write_text("hidden\n")
    capsys.readouterr()

    assert install.do_check_links(ctx) == 0

    assert "unmanaged (" not in capsys.readouterr().out


def test_check_links_reports_unreadable_declared_dir(
    home, managed_repo, capsys, monkeypatch
):
    """A declared directory that cannot be read was not verified, so it fails."""
    if os.geteuid() == 0:
        pytest.skip("root can read a 000 directory, so the fault cannot occur")
    # Ensure the resolver is on the sandbox home with no override.
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("AGENT_TOOLKIT_HOME", raising=False)
    agent_toolkit_paths.DEFAULT_RESOLVER.invalidate()

    ctx = check_links_ctx(home, managed_repo, harnesses=("claude",))
    wire_check_links(ctx, ("scripts/one.py", "~/.claude/scripts/one.py"))
    scripts = home / ".claude/scripts"
    mode = scripts.stat().st_mode
    capsys.readouterr()
    try:
        scripts.chmod(0o000)
        code = install.do_check_links(ctx)
        out = capsys.readouterr().out
    finally:
        scripts.chmod(mode)

    assert code == 1
    assert "could not be audited" in out


def test_load_managed_dirs_parses_and_rejects(tmp_path):
    path = tmp_path / "links.toml"

    path.write_text(
        "[[managed_dir]]\n"
        'dest = "~/.claude/scripts"\n'
        "\n"
        "[[managed_dir]]\n"
        'dest = "~/.pi/agent/extensions"\n'
        'ignore = ["herdr-agent-state.ts", "*.tmp"]\n'
    )
    specs = install.load_managed_dirs(path)
    assert [spec.dest for spec in specs] == [
        "~/.claude/scripts",
        "~/.pi/agent/extensions",
    ]
    assert specs[0].ignore == ()
    assert specs[1].ignore == ("herdr-agent-state.ts", "*.tmp")

    path.write_text("")
    assert install.load_managed_dirs(path) == []


@pytest.mark.parametrize(
    "bad",
    [
        '[[managed_dir]]\ndest = "~/.x"\nharness = "pi"\n',
        "[[managed_dir]]\n",
        '[[managed_dir]]\ndest = ""\n',
        '[[managed_dir]] = "not a table"\n',
        '[[managed_dir]]\ndest = "~/.x"\nignore = "not-a-list"\n',
        '[[managed_dir]]\ndest = "~/.x"\nignore = [123]\n',
        '[[managed_dir]]\ndest = "~/.x"\nignore = [""]\n',
    ],
)
def test_load_managed_dirs_rejects_invalid_rows(tmp_path, bad):
    path = tmp_path / "links.toml"
    path.write_text(bad)

    with pytest.raises((ValueError, TypeError)):
        install.load_managed_dirs(path)


# Measured 2026-08-31: inferring managed directories from every link's
# dest.parent surfaces 230 unmanaged entries, 68 of them in $HOME alone. That
# is why exclusivity is opt-in, and why widening it has to be a deliberate act.
_FORBIDDEN_MANAGED_DIRS = frozenset({"~", "~/.pi/agent", "~/.claude/output-styles"})


def test_declared_managed_dirs_stay_narrow():
    """Pin the declared set itself, not the state of any one machine.

    CI runs against a fake home and so cannot catch a too-wide declaration;
    without this, adding dest = "~" would pass CI and then fail on every real
    machine. This reads the repo's own links.toml, not user state.
    """
    home = Path.home()

    for spec in install.load_managed_dirs(REPO_ROOT / "links.toml"):
        assert spec.dest not in _FORBIDDEN_MANAGED_DIRS, spec.dest
        expanded = install.expand_dest(spec.dest, home)
        assert expanded != home, f"{spec.dest} declares $HOME itself"
        assert expanded.is_relative_to(home), f"{spec.dest} escapes $HOME"


# ── --check-links: message units and the worktree/second-checkout case ──────


@pytest.fixture
def other_checkout(tmp_path, fake_repo):
    """A second checkout of the same repo, the way a git worktree looks.

    The audit's fake_repo fixtures all share one root, which is exactly why
    a real smoke test from a worktree — where every live link points at the
    main checkout — surfaced 28 bogus wrong-target findings that no unit
    test could have caught.
    """
    other = tmp_path / "repo-worktree"
    for path in sorted(fake_repo.rglob("*")):
        if path.is_dir():
            continue
        target = other / path.relative_to(fake_repo)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(path.read_text())
    # `git worktree add` leaves `.git` as a pointer file, not a directory --
    # what tells this checkout apart from the primary one.
    (other / ".git").unlink(missing_ok=True)
    (other / ".git").write_text("gitdir: /somewhere/.git/worktrees/wt\n")
    (other / "install.py").write_text("# stub\n")
    (fake_repo / "install.py").write_text("# stub\n")
    return other


def test_check_links_messages_print_absolute_expected_paths(home, fake_repo, capsys):
    """A finding must show the path the comparison actually used, not spec.src.

    Printing the raw relative src next to a resolved absolute target makes a
    correct finding read like a tool bug, and hides the real cause.
    """
    ctx = check_links_ctx(home, fake_repo)
    (home / ".zshrc").symlink_to(fake_repo / "claude" / "CLAUDE.md")
    (home / ".claude").mkdir()
    (home / ".claude" / "CLAUDE.md").write_text("hand-written\n")
    capsys.readouterr()

    assert install.do_check_links(ctx) == 1

    out = capsys.readouterr().out
    assert f"but links.toml says {fake_repo / 'zsh' / '.zshrc'}" in out
    assert f"a symlink to {fake_repo / 'claude' / 'CLAUDE.md'} belongs" in out
    # The bare relative form must not appear as the expected value anywhere.
    assert "says zsh/.zshrc" not in out
    assert "symlink to claude/CLAUDE.md belongs" not in out


def test_check_links_broken_source_message_is_absolute(home, fake_repo, capsys):
    ctx = check_links_ctx(home, fake_repo)
    wire_check_links(ctx, ("zsh/.zshrc", "~/.zshrc"))
    (fake_repo / "zsh" / ".zshrc").unlink()
    capsys.readouterr()

    assert install.do_check_links(ctx) == 1
    assert f"links to {fake_repo / 'zsh' / '.zshrc'}" in capsys.readouterr().out


def test_check_links_from_a_worktree_collapses_to_one_note(
    home, fake_repo, other_checkout, capsys
):
    """Auditing from a worktree must not drown the report in wrong-target lines."""
    wiring = check_links_ctx(home, fake_repo)
    wire_check_links(
        wiring,
        ("zsh/.zshrc", "~/.zshrc"),
        ("claude/CLAUDE.md", "~/.claude/CLAUDE.md"),
        ("copilot/instructions.md", "~/.copilot/instructions.md"),
    )
    capsys.readouterr()

    code = install.do_check_links(check_links_ctx(home, other_checkout))

    out = capsys.readouterr().out
    assert code == 0, "a worktree audit of a healthy machine is not a failure"
    assert "wrong-target" not in out
    assert f"note: 3 link(s) point into {fake_repo}" in out
    assert f"rather than this checkout ({other_checkout})" in out
    assert "running from a worktree" in out


def test_check_links_worktree_note_reports_entries_not_audited(
    home, fake_repo, other_checkout, capsys
):
    wiring = check_links_ctx(home, fake_repo)
    wire_check_links(wiring, ("zsh/.zshrc", "~/.zshrc"))
    capsys.readouterr()

    assert install.do_check_links(check_links_ctx(home, other_checkout)) == 0
    # 4 entries in links.toml, 1 of them excluded as pointing at the other
    # checkout — the count must show what was actually looked at.
    assert "3 of 4 entries checked" in capsys.readouterr().out


def test_check_links_dangling_link_into_another_checkout_still_reported(
    home, fake_repo, other_checkout, capsys
):
    """A dead link is a real problem whichever checkout it aims at."""
    wiring = check_links_ctx(home, fake_repo)
    wire_check_links(wiring, ("zsh/.zshrc", "~/.zshrc"))
    (fake_repo / "zsh" / ".zshrc").unlink()
    capsys.readouterr()

    code = install.do_check_links(check_links_ctx(home, other_checkout))

    out = capsys.readouterr().out
    assert code == 1
    assert "broken-source (1)" in out
    assert f"links to {fake_repo / 'zsh' / '.zshrc'}" in out
    assert "dangling symlink" in out


def test_check_links_worktree_note_does_not_mask_real_findings(
    home, fake_repo, other_checkout, capsys
):
    """The note is informational; genuine findings still drive exit 1."""
    wiring = check_links_ctx(home, fake_repo)
    wire_check_links(wiring, ("zsh/.zshrc", "~/.zshrc"))
    orphan = home / ".oldrc"
    orphan.symlink_to(fake_repo / "zsh" / ".zshrc")
    wiring.manifest.record_symlink(orphan, fake_repo / "zsh" / ".zshrc")
    capsys.readouterr()

    code = install.do_check_links(check_links_ctx(home, other_checkout))

    out = capsys.readouterr().out
    assert code == 1
    assert "note: 1 link(s) point into" in out
    assert "orphaned (1)" in out
    assert "1 link problem(s) found" in out


def test_check_links_unrelated_target_is_still_wrong_target(
    home, fake_repo, tmp_path, capsys
):
    """Only *another checkout of this repo* gets the benefit of the doubt."""
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "zsh").mkdir(parents=True)
    (elsewhere / "zsh" / ".zshrc").write_text("someone else's\n")
    ctx = check_links_ctx(home, fake_repo)
    (home / ".zshrc").symlink_to(elsewhere / "zsh" / ".zshrc")
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 1, "a non-checkout directory is not a worktree, it is a bad link"
    assert "wrong-target (1)" in out


def test_implied_repo_root_requires_a_full_tail_match():
    assert link_inspect.implied_repo_root(
        Path("/a/b/zsh/.zshrc"), "zsh/.zshrc"
    ) == Path("/a/b")
    assert (
        link_inspect.implied_repo_root(Path("/a/b/other/.zshrc"), "zsh/.zshrc")
        is None
    )
    assert link_inspect.implied_repo_root(
        Path("/zsh/.zshrc"), "zsh/.zshrc"
    ) == Path("/")
    assert link_inspect.implied_repo_root(Path("/zsh"), "zsh/.zshrc") is None


# ── dir=true directory-glob rows (Fidelity local-skill-fork mechanism) ─────────


def test_load_links_accepts_dir_true(tmp_path):
    toml = tmp_path / "links.toml"
    toml.write_text('[[link]]\nsrc = "local/x"\ndest = "~/x"\ndir = true\n')

    specs = install.load_links(toml)

    assert specs == [install.LinkSpec(src="local/x", dest="~/x", dir=True)]


def test_load_links_rejects_non_bool_dir(tmp_path):
    toml = tmp_path / "links.toml"
    toml.write_text('[[link]]\nsrc = "local/x"\ndest = "~/x"\ndir = "yes"\n')

    with pytest.raises(TypeError, match="dir"):
        install.load_links(toml)


@pytest.fixture
def dir_repo(tmp_path):
    """A throwaway repo with a work-only ``dir=true`` row.

    Mirrors the real design: the row is scoped to profile="work" so it's a
    no-op on personal, and its source directory starts empty — individual
    tests populate it.
    """
    repo = tmp_path / "dir-repo"
    (repo / "local" / "claude" / "commands").mkdir(parents=True)
    (repo / "install.py").write_text("# stub\n")
    (repo / "links.toml").write_text(
        '[[link]]\nsrc = "local/claude/commands"\ndir = true\n'
        'dest = "~/.claude/commands"\nprofile_exclude = ["personal"]\n'
    )
    # Primary checkout: `.git` is a directory (see fake_repo).
    (repo / ".git").mkdir()
    return repo


def dir_repo_ctx(home, dir_repo, *, profile="work", **kwargs):
    return make_ctx(home, repo_root=dir_repo, profile=profile, **kwargs)


def dir_true_spec(**overrides):
    fields = {
        "src": "local/claude/commands",
        "dest": "~/.claude/commands",
        "dir": True,
        "profile_exclude": ("personal",),
    }
    fields.update(overrides)
    return install.LinkSpec(**fields)


def test_dir_true_row_personal_profile_skips_entirely(home, dir_repo, offline_install):
    (dir_repo / "local" / "claude" / "commands" / "foo.md").write_text("foo\n")
    ctx = dir_repo_ctx(home, dir_repo, profile="personal")

    install.run_install(ctx, [dir_true_spec()])

    assert not (home / ".claude" / "commands").exists()
    assert history(ctx) == [] or kinds(ctx, "symlink-created") == []


def test_dir_true_row_creates_symlink_per_file_including_nested(
    home, dir_repo, offline_install
):
    root = dir_repo / "local" / "claude" / "commands"
    (root / "foo.md").write_text("foo\n")
    (root / "sub").mkdir()
    (root / "sub" / "bar.md").write_text("bar\n")
    ctx = dir_repo_ctx(home, dir_repo)

    install.run_install(ctx, [dir_true_spec()])

    dest_root = home / ".claude" / "commands"
    assert (dest_root / "foo.md").resolve() == (root / "foo.md").resolve()
    assert (dest_root / "sub" / "bar.md").resolve() == (
        root / "sub" / "bar.md"
    ).resolve()
    assert len(kinds(ctx, "symlink-created")) == 2


def test_dir_true_row_missing_source_dir_no_error_zero_links(
    home, dir_repo, offline_install
):
    import shutil as _shutil

    _shutil.rmtree(dir_repo / "local" / "claude" / "commands")
    ctx = dir_repo_ctx(home, dir_repo)

    install.run_install(ctx, [dir_true_spec()])

    assert not (home / ".claude" / "commands").exists()
    assert kinds(ctx, "symlink-created") == []


def test_dir_true_row_rerun_no_duplicate_manifest_entries(
    home, dir_repo, offline_install
):
    (dir_repo / "local" / "claude" / "commands" / "foo.md").write_text("foo\n")
    ctx = dir_repo_ctx(home, dir_repo)

    install.run_install(ctx, [dir_true_spec()])
    install.run_install(ctx, [dir_true_spec()])

    assert len(kinds(ctx, "symlink-created")) == 1


def test_dir_true_row_filters_hidden_and_junk_files(home, dir_repo, offline_install):
    root = dir_repo / "local" / "claude" / "commands"
    (root / "foo.md").write_text("foo\n")
    (root / ".DS_Store").write_text("junk\n")
    (root / "foo.md.swp").write_text("junk\n")
    ctx = dir_repo_ctx(home, dir_repo)

    install.run_install(ctx, [dir_true_spec()])

    dest_root = home / ".claude" / "commands"
    assert {p.name for p in dest_root.iterdir()} == {"foo.md"}


def test_dir_true_row_full_subdirectory_deletion_cleans_up_all_symlinks(
    home, dir_repo, offline_install, capsys
):
    root = dir_repo / "local" / "claude" / "commands"
    (root / "foo.md").write_text("foo\n")
    (root / "bar.md").write_text("bar\n")
    ctx = dir_repo_ctx(home, dir_repo)
    install.run_install(ctx, [dir_true_spec()])
    assert len(kinds(ctx, "symlink-created")) == 2

    import shutil as _shutil

    _shutil.rmtree(root)
    capsys.readouterr()

    install.run_install(ctx, [dir_true_spec()])

    out = capsys.readouterr().out
    dest_root = home / ".claude" / "commands"
    assert not (dest_root / "foo.md").exists()
    assert not (dest_root / "bar.md").exists()
    assert not dest_root.exists(), "now-empty parent directory should be pruned"
    assert kinds(ctx, "symlink-created") == []
    assert out.count("removed orphaned symlink") == 2


def test_plain_install_auto_removes_orphaned_symlink_and_prints_it(
    home, dir_repo, offline_install, capsys
):
    root = dir_repo / "local" / "claude" / "commands"
    (root / "foo.md").write_text("foo\n")
    ctx = dir_repo_ctx(home, dir_repo)
    install.run_install(ctx, [dir_true_spec()])
    dest = home / ".claude" / "commands" / "foo.md"
    assert dest.is_symlink()

    (root / "foo.md").unlink()
    capsys.readouterr()
    install.run_install(ctx, [dir_true_spec()])

    out = capsys.readouterr().out
    assert not dest.exists()
    assert kinds(ctx, "symlink-created") == []
    assert "removed orphaned symlink" in out
    assert ctx.display(dest) in out


def test_plain_install_removes_an_orphaned_link_row(home, offline_install, capsys):
    """A [[link]] whose links.toml row was deleted leaves a manifest-recorded
    symlink that the next plain install removes as orphaned (e.g. a script
    dropped from the repo -- the row and source disappear together)."""
    spec = install.LinkSpec(
        src="shell/agent-tools.zsh", dest="~/.agent-toolkit/scripts/removed-script.py"
    )
    ctx = make_ctx(home)
    install.run_install(ctx, [spec])
    dest = home / ".agent-toolkit" / "scripts" / "removed-script.py"
    assert dest.is_symlink()

    capsys.readouterr()
    install.run_install(ctx, [])

    out = capsys.readouterr().out
    assert not dest.exists()
    assert kinds(ctx, "symlink-created") == []
    assert "removed orphaned symlink" in out
    assert ctx.display(dest) in out


def test_build_context_uses_the_agent_toolkit_state_directory(monkeypatch, tmp_path):
    """Direct regression test for build_context() itself, not just a
    simulated scenario: the manifest-scoping test below constructs its own
    Manifest objects and never calls build_context(), so it would not
    catch a regression that re-hardcoded the old shared state-directory
    name back into
    build_context() specifically while leaving Context.state_dir's
    derivation intact. This test closes that gap by calling the real
    function."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(install.Path, "home", classmethod(lambda cls: fake_home))

    ctx = install.build_context(install.Options(harnesses=("claude",)))

    assert (
        ctx.manifest.path
        == fake_home / ".local" / "state" / "agent-toolkit" / "history.jsonl"
    )
    assert ctx.state_dir == fake_home / ".local" / "state" / "agent-toolkit"
    assert "dotfiles" not in str(ctx.manifest.path)


def test_orphan_cleanup_does_not_delete_a_different_repos_manifest_entries(
    home, dir_repo, offline_install, capsys
):
    """Regression: agent-toolkit's install must never orphan-clean a symlink
    another repo's install (a different state directory) recorded.

    Reproduces the real bug directly: install.py's build_context() and
    Context.state_dir used to both hardcode the origin repo's state
    directory name, so agent-toolkit's install and the origin repo's
    install wrote to the SAME manifest (~/.local/state/dotfiles/history.jsonl).
    Every plain install runs orphan-cleanup, which deletes any
    manifest-recorded symlink the CURRENT repo's own links.toml doesn't
    produce -- so agent-toolkit's install treated the origin repo's
    personal-only symlinks (recorded in that shared manifest) as its own
    stale orphans and deleted them, with no warning under --quiet. Proven
    live against a real scratch HOME during this item's investigation:
    fresh install of the origin repo (4 personal-only scripts present),
    then agent-toolkit installed on top, all 4 silently gone.

    This test simulates the two repos with two Manifest objects at
    different state directories (matching install.py's real, now-fixed
    per-repo state-directory naming) rather than two
    real checkouts, and proves the destination the "other repo" manifest
    recorded survives a plain install run that doesn't know about it.
    """
    other_repo_state_dir = home / ".local" / "state" / "dotfiles"
    other_repo_manifest = install.Manifest(
        other_repo_state_dir / "history.jsonl", dry_run=False
    )
    other_repo_dest = home / ".claude" / "scripts" / "dev_status_sync.py"
    other_repo_dest.parent.mkdir(parents=True, exist_ok=True)
    other_repo_src = dir_repo / "local" / "other-repo-only.py"
    other_repo_src.parent.mkdir(parents=True, exist_ok=True)
    other_repo_src.write_text("# belongs to the other repo\n")
    other_repo_dest.symlink_to(other_repo_src)
    other_repo_manifest.record_symlink(other_repo_dest, other_repo_src)
    assert other_repo_dest.is_symlink(), "fixture setup: the other repo's link exists"

    # This repo's own install: state_dir defaults to STATE_DIR_NAME
    # ("agent-toolkit"), a different directory than other_repo_state_dir
    # -- the actual fix under test. Its own links.toml (here,
    # an empty spec list) has no entry for other_repo_dest at all.
    ctx = dir_repo_ctx(home, dir_repo)
    assert ctx.manifest.path.parent != other_repo_state_dir, (
        "fixture bug: this test requires the two manifests to live in "
        "different directories to mean anything"
    )
    capsys.readouterr()
    install.run_install(ctx, [])
    out = capsys.readouterr().out

    assert other_repo_dest.is_symlink(), (
        "a different repo's manifest entry must never be orphan-cleaned "
        "by this repo's own install"
    )
    assert "dev_status_sync.py" not in out


def test_auto_cleanup_leaves_broken_source_entries_alone(
    home, dir_repo, offline_install
):
    """The orphan-only cleanup pass must never touch a still-known destination."""
    root = dir_repo / "local" / "claude" / "commands"
    (root / "orphan.md").write_text("gone-soon\n")
    other_src = dir_repo / "local" / "other.md"
    other_src.write_text("kept\n")
    other_dest = "~/.claude/other.md"
    specs = [dir_true_spec(), install.LinkSpec(src="local/other.md", dest=other_dest)]
    ctx = dir_repo_ctx(home, dir_repo)
    install.run_install(ctx, specs)

    (root / "orphan.md").unlink()  # becomes orphaned: row no longer produces it
    other_src.unlink()  # becomes broken-source: row still produces this dest

    install.run_install(ctx, specs)

    orphan_dest = home / ".claude" / "commands" / "orphan.md"
    broken_dest = home / ".claude" / "other.md"
    assert not orphan_dest.exists(), "orphaned entry should have been cleaned up"
    assert broken_dest.is_symlink(), "still-known (broken-source) entry must survive"
    assert kinds(ctx, "symlink-created") == [
        e for e in kinds(ctx, "symlink-created") if e["dest"] == str(broken_dest)
    ]


def test_auto_cleanup_never_deletes_a_destination_another_tool_has_claimed(
    home, offline_install
):
    """2026-09-07 incident: install-with-agent-toolkit.sh runs agent-toolkit's
    installer first, then the origin repo's second. When the origin repo's own links.toml no
    longer produces a destination agent-toolkit's installer just claimed
    moments earlier in the same run, orphan-cleanup must leave that live
    symlink alone -- it belongs to whoever claimed it, not to a stale
    manifest history. Same fix on this side of the split: agent-toolkit's
    own orphan-cleanup must be equally safe in the reverse direction."""
    src = REPO_ROOT / "shell" / "agent-tools.zsh"
    dest_rel = "~/.claude/scripts/some-shared-script.py"
    specs = [install.LinkSpec(src="shell/agent-tools.zsh", dest=dest_rel)]
    ctx = make_ctx(home)
    install.run_install(ctx, specs)
    dest = home / ".claude" / "scripts" / "some-shared-script.py"
    assert dest.is_symlink()
    assert Path(str(dest.readlink())) == src

    # Simulate another repo's installer claiming this destination for
    # itself, in between two runs of this repo's own installer.
    other_src = REPO_ROOT / "install.py"
    dest.unlink()
    dest.symlink_to(other_src)

    # This repo's links.toml no longer declares the destination at all.
    install.run_install(ctx, [])

    assert dest.is_symlink(), "claimed destination must survive orphan-cleanup"
    assert Path(str(dest.readlink())) == other_src, (
        "orphan-cleanup must not touch a destination another tool has claimed"
    )


def test_auto_cleanup_survives_a_different_harness_selected(
    home, dir_repo, offline_install
):
    """Proves the all-harness view: an unselected harness's row is not orphaned."""
    root = dir_repo / "local" / "claude" / "commands"
    (root / "foo.md").write_text("foo\n")
    specs = [dir_true_spec(harness="claude")]
    ctx = dir_repo_ctx(home, dir_repo, harnesses=("claude",))
    install.run_install(ctx, specs)
    dest = home / ".claude" / "commands" / "foo.md"
    assert dest.is_symlink()

    other_harness_ctx = dir_repo_ctx(home, dir_repo, harnesses=("opencode",))
    install.run_install(other_harness_ctx, specs)

    assert dest.is_symlink(), "a claude-only row must survive an opencode-only run"
    assert len(kinds(ctx, "symlink-created")) == 1


def test_auto_cleanup_dry_run_previews_and_changes_nothing(
    home, dir_repo, offline_install, capsys
):
    root = dir_repo / "local" / "claude" / "commands"
    (root / "foo.md").write_text("foo\n")
    ctx = dir_repo_ctx(home, dir_repo)
    install.run_install(ctx, [dir_true_spec()])
    dest = home / ".claude" / "commands" / "foo.md"
    (root / "foo.md").unlink()
    capsys.readouterr()

    dry_ctx = dir_repo_ctx(home, dir_repo, dry_run=True)
    install.run_install(dry_ctx, [dir_true_spec()])

    out = capsys.readouterr().out
    assert "[dry-run]" in out
    assert "would remove orphaned symlink" in out
    assert dest.is_symlink(), "dry-run must not actually remove the orphan"
    assert len(kinds(ctx, "symlink-created")) == 1


def test_rollback_reverts_dir_true_expanded_symlinks_individually(
    home, dir_repo, offline_install
):
    root = dir_repo / "local" / "claude" / "commands"
    (root / "foo.md").write_text("foo\n")
    (root / "bar.md").write_text("bar\n")
    ctx = dir_repo_ctx(home, dir_repo)
    install.run_install(ctx, [dir_true_spec()])
    dest_root = home / ".claude" / "commands"
    assert (dest_root / "foo.md").is_symlink()
    assert (dest_root / "bar.md").is_symlink()

    install.do_rollback(ctx)

    assert not (dest_root / "foo.md").exists()
    assert not (dest_root / "bar.md").exists()


def test_collision_normal_row_and_dir_true_row_same_dest_aborts(
    home, dir_repo, offline_install, capsys
):
    root = dir_repo / "local" / "claude" / "commands"
    (root / "shared.md").write_text("from-dir\n")
    normal_src = dir_repo / "normal-shared.md"
    normal_src.write_text("from-normal\n")
    specs = [
        install.LinkSpec(src="normal-shared.md", dest="~/.claude/commands/shared.md"),
        dir_true_spec(),
    ]
    ctx = dir_repo_ctx(home, dir_repo)
    capsys.readouterr()

    code = install.run_install(ctx, specs)

    out = capsys.readouterr().err
    assert code == 2
    assert "normal-shared.md" in out
    assert "local/claude/commands/shared.md" in out
    assert not (home / ".claude" / "commands" / "shared.md").exists()
    assert kinds(ctx, "symlink-created") == []


def test_collision_two_dir_true_rows_same_dest_aborts(
    home, dir_repo, offline_install, capsys
):
    root_a = dir_repo / "local" / "claude" / "commands"
    root_b = dir_repo / "local" / "claude" / "commands-b"
    root_b.mkdir()
    (root_a / "shared.md").write_text("from-a\n")
    (root_b / "shared.md").write_text("from-b\n")
    specs = [
        dir_true_spec(),
        dir_true_spec(src="local/claude/commands-b"),
    ]
    ctx = dir_repo_ctx(home, dir_repo)
    capsys.readouterr()

    code = install.run_install(ctx, specs)

    out = capsys.readouterr().err
    assert code == 2
    assert "commands/shared.md" in out
    assert "commands-b/shared.md" in out
    assert kinds(ctx, "symlink-created") == []


def test_check_links_dir_true_clean_state_reports_nothing(home, dir_repo, capsys):
    root = dir_repo / "local" / "claude" / "commands"
    (root / "foo.md").write_text("foo\n")
    ctx = dir_repo_ctx(home, dir_repo)
    install.symlink(
        ctx, root / "foo.md", install.expand_dest("~/.claude/commands/foo.md", home)
    )
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 0
    assert "orphaned" not in out


def test_check_links_dir_true_detects_orphan_after_delete(home, dir_repo, capsys):
    root = dir_repo / "local" / "claude" / "commands"
    (root / "foo.md").write_text("foo\n")
    ctx = dir_repo_ctx(home, dir_repo)
    dest = install.expand_dest("~/.claude/commands/foo.md", home)
    install.symlink(ctx, root / "foo.md", dest)
    (root / "foo.md").unlink()
    capsys.readouterr()

    code = install.do_check_links(ctx)

    out = capsys.readouterr().out
    assert code == 1
    assert "orphaned (1)" in out


def test_check_links_dir_true_cross_checkout_uses_relative_path(
    home, dir_repo, tmp_path, capsys
):
    """A dir=true expansion's cross-checkout check must use the per-file path."""
    root = dir_repo / "local" / "claude" / "commands"
    (root / "foo.md").write_text("foo\n")
    ctx = dir_repo_ctx(home, dir_repo)
    dest = install.expand_dest("~/.claude/commands/foo.md", home)
    install.symlink(ctx, root / "foo.md", dest)

    other = tmp_path / "dir-repo-worktree"
    for path in sorted(dir_repo.rglob("*")):
        if path.is_dir():
            continue
        target = other / path.relative_to(dir_repo)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(path.read_text())
    (other / ".git").write_text("gitdir: /somewhere/.git/worktrees/wt\n")
    capsys.readouterr()

    other_ctx = dir_repo_ctx(home, other)
    code = install.do_check_links(other_ctx)

    out = capsys.readouterr().out
    assert code == 0, f"expected the cross-checkout note, not a false finding:\n{out}"
    assert "wrong-target" not in out
    assert f"note: 1 link(s) point into {dir_repo}" in out


def _opts(harnesses, *, harness_all=False, force_harness=False, profile="personal"):
    return install.Options(
        harnesses=tuple(harnesses),
        harness_all=harness_all,
        force_harness=force_harness,
        profile=profile,
    )


def test_resolve_harness_binaries_reports_missing_named(monkeypatch):
    monkeypatch.setattr(install, "have", lambda cmd: cmd == "claude")
    opts, errors, notes = install.resolve_harness_binaries(_opts(("claude", "pi")))
    assert len(errors) == 1
    assert "'pi' CLI binary is not installed on PATH" in errors[0]
    assert "npm install -g @earendil-works/pi-coding-agent" in errors[0]
    assert notes == []
    assert opts.harnesses == ("claude", "pi")


def test_resolve_harness_binaries_bypassed_with_force_harness(monkeypatch):
    monkeypatch.setattr(install, "have", lambda cmd: False)
    opts, errors, notes = install.resolve_harness_binaries(
        _opts(("pi",), force_harness=True)
    )
    assert (opts.harnesses, errors, notes) == (("pi",), [], [])


def test_resolve_harness_binaries_skips_missing_under_all(monkeypatch):
    monkeypatch.setattr(install, "have", lambda cmd: cmd != "pi")
    opts, errors, notes = install.resolve_harness_binaries(
        _opts(("claude", "pi", "codex"), harness_all=True)
    )
    assert opts.harnesses == ("claude", "codex")
    assert opts.harness_all is True
    assert errors == []
    assert len(notes) == 1
    assert "skipping pi: 'pi' not on PATH" in notes[0]
    assert "npm install -g @earendil-works/pi-coding-agent" in notes[0]


def test_resolve_harness_binaries_all_with_force_keeps_everything(monkeypatch):
    monkeypatch.setattr(install, "have", lambda cmd: False)
    opts, errors, notes = install.resolve_harness_binaries(
        _opts(("claude", "pi"), harness_all=True, force_harness=True)
    )
    assert (opts.harnesses, errors, notes) == (("claude", "pi"), [], [])


def test_resolve_harness_binaries_all_with_nothing_left_refuses(monkeypatch):
    monkeypatch.setattr(install, "have", lambda cmd: False)
    opts, errors, _ = install.resolve_harness_binaries(
        _opts(("claude", "pi"), harness_all=True)
    )
    assert opts.harnesses == ()
    assert len(errors) == 1
    assert "--harness=all" in errors[0]


@pytest.mark.parametrize("force_harness", [False, True])
def test_resolve_harness_binaries_notes_work_opencode_exclusion(
    monkeypatch, force_harness
):
    monkeypatch.setattr(install, "have", lambda cmd: True)
    _, errors, notes = install.resolve_harness_binaries(
        _opts(("claude",), harness_all=True, force_harness=force_harness, profile="work")
    )
    assert errors == []
    assert any("opencode" in note and "work profile" in note for note in notes)


def _main_ctx(home, monkeypatch, repo_root=REPO_ROOT):
    """Point main's build_context at the sandbox home, keeping parsed opts."""
    monkeypatch.setattr(
        install,
        "build_context",
        lambda opts: replace(
            make_ctx(home, repo_root=repo_root, dry_run=opts.dry_run), opts=opts
        ),
    )


def test_main_harness_all_skips_missing_cli_and_installs_the_rest(
    home, monkeypatch, offline_install, capsys
):
    """A real install through main: the harness without a CLI gets no links."""
    _main_ctx(home, monkeypatch)
    monkeypatch.setattr(install, "have", lambda cmd: cmd == "claude")

    status = install.main(["--harness=all"])

    err = capsys.readouterr().err
    assert status == 0, err
    assert "skipping pi: 'pi' not on PATH" in err
    assert (home / ".claude" / "CLAUDE.md").is_symlink()
    assert not (home / ".pi").exists()
    assert not (home / ".copilot").exists()


def test_main_harness_all_dry_run_previews_only_installed_harnesses(
    home, monkeypatch, offline_install, capsys
):
    _main_ctx(home, monkeypatch)
    monkeypatch.setattr(install, "have", lambda cmd: cmd == "claude")

    status = install.main(["--harness=all", "--dry-run"])

    captured = capsys.readouterr()
    assert status == 0, captured.err
    assert "skipping pi: 'pi' not on PATH" in captured.err
    assert "/.claude/CLAUDE.md" in captured.out
    assert "/.pi/" not in captured.out
    assert not (home / ".claude").exists()
    assert not (home / ".local" / "state").exists()


def test_main_work_guard_wins_over_harness_all_path_check(home, monkeypatch, capsys):
    """A work-marked machine refuses a personal run before any CLI is checked."""
    _main_ctx(home, monkeypatch)
    marker = make_ctx(home).profile_marker
    marker.parent.mkdir(parents=True)
    marker.write_text("work\n")
    monkeypatch.setattr(install, "have", lambda cmd: False)

    assert install.main(["--harness=all"]) == 2
    err = capsys.readouterr().err
    assert "provisioned as WORK" in err
    assert "skipping" not in err


def test_main_harness_all_quiet_hides_skip_notes(home, monkeypatch, capsys):
    _main_ctx(home, monkeypatch)
    monkeypatch.setattr(install, "have", lambda cmd: cmd == "claude")
    monkeypatch.setattr(install, "run_install", lambda ctx, specs: 0)

    assert install.main(["--harness=all", "--dry-run", "-q"]) == 0
    assert "skipping" not in capsys.readouterr().err


def test_main_harness_all_with_no_cli_exits_2(home, monkeypatch, capsys):
    _main_ctx(home, monkeypatch)
    monkeypatch.setattr(install, "have", lambda cmd: False)
    monkeypatch.setattr(
        install, "run_install", lambda *a, **k: pytest.fail("nothing to install")
    )

    assert install.main(["--harness=all", "--dry-run"]) == 2
    err = capsys.readouterr().err
    # The refusal names --force-harness exactly once, not once per message.
    assert err.count("--force-harness") == 1


def test_main_check_links_harness_all_ignores_path(
    home, fake_repo, monkeypatch, capsys
):
    """The audit never narrows by PATH: a copilot defect is still reported."""
    wiring = check_links_ctx(home, fake_repo)
    wire_check_links(wiring, ("copilot/instructions.md", "~/.copilot/instructions.md"))
    (fake_repo / "copilot" / "instructions.md").unlink()
    _main_ctx(home, monkeypatch, repo_root=fake_repo)
    monkeypatch.setattr(install, "have", lambda cmd: cmd != "copilot")
    capsys.readouterr()

    code = install.main(["--check-links", "--harness=all"])

    captured = capsys.readouterr()
    assert code == 1
    assert "~/.copilot/instructions.md" in captured.out
    assert "skipping" not in captured.err


def test_main_fails_loudly_when_harness_binary_missing(home, monkeypatch, capsys):
    monkeypatch.setattr(install, "have", lambda cmd: False)
    status = install.main(["--harness=pi", "--dry-run"])
    assert status == 2
    err = capsys.readouterr().err
    assert "✗ 'pi' CLI binary is not installed on PATH" in err
    assert "npm install -g @earendil-works/pi-coding-agent" in err
    assert "pass --force-harness" in err


# ── print_summary's manual steps (watchcommit manual-step leak) ──────────────


@pytest.mark.parametrize("system", ["Linux", "Darwin"])
def test_manual_steps_name_the_shell_line_and_the_setup_check(home, capsys, system):
    """Every platform is told what to add, then what to run next."""
    ctx = replace(make_ctx(home, harnesses=("claude",)), system=system)
    install.print_summary(ctx, ("", ""), ("", ""))
    out = capsys.readouterr().out
    assert out.index(".agent-tools.zsh") < out.index("setup_check.py")


def test_manual_steps_never_name_watchcommit(home, capsys):
    """agent-toolkit does not ship watchcommit, so its summary must not.

    The origin repo's install.py legitimately tells the user to run
    'claude login' so watchcommit can generate commit messages -- this
    repo's snapshot carried the line even though watchcommit itself is
    origin-repo-only (empty MANAGED_SERVICES, load_watchcommit_agent never
    called, scripts pruned when this tree was split off from the origin repo).
    """
    for profile in ("personal", "work"):
        ctx = make_ctx(home, harnesses=("claude",), profile=profile)
        install.print_summary(ctx, ("", ""), ("", ""))
        out = capsys.readouterr().out
        assert "Manual steps:" in out, f"summary broken for {profile}"
        assert "watchcommit" not in out, f"watchcommit named for {profile}"
        assert "claude login" not in out, f"claude-login step for {profile}"


def test_symlink_step_output_never_names_watchcommit(home, capsys):
    """install_symlinks must not print a watchcommit exclusion line.

    The work-profile branch carried 'watchcommit: excluded (work
    profile)' from the origin repo's snapshot, but this repo never installs
    watchcommit (empty MANAGED_SERVICES, scripts pruned when this tree
    was split off from the origin repo) — claiming to exclude it is
    the same leak class as the manual-step message above.
    """
    for profile in ("personal", "work"):
        ctx = make_ctx(home, harnesses=("claude",), profile=profile)
        install.install_symlinks(ctx, [])
        out = capsys.readouterr().out
        assert "watchcommit" not in out, f"watchcommit named for {profile}"


def test_no_watchcommit_named_callables_on_install_module():
    """No install-module callable may carry a watchcommit name.

    load_watchcommit_agent (macOS launchd loader) shipped as dead code —
    defined but never called, because watchcommit is origin-repo-only. The
    guard keeps any successor remnant out: a watchcommit-named function
    here has no caller by construction.
    """
    watchcommit_fns = [
        name
        for name, obj in vars(install).items()
        if inspect.isfunction(obj) and "watchcommit" in name.lower()
    ]
    assert watchcommit_fns == [], f"watchcommit-named callables: {watchcommit_fns}"


# ── install-summary repo-layout reminder ───────────────────────────────────────


def test_summary_names_selected_harnesses_via_run_install(
    home, links, offline_install, capsys
):
    """A real run's summary reminds that the repo's per-harness dirs are
    shared source, naming only the harnesses selected this run."""
    ctx = make_ctx(home, harnesses=("claude", "pi"))
    install.run_install(ctx, links)
    out = capsys.readouterr().out

    # The repo-layout point, and the two selected harnesses in authoring order.
    assert "shared source" in out
    assert "Claude Code, Pi Coding Agent" in out
    # An unselected harness is never named by the reminder.
    assert "GitHub Copilot" not in out


def test_summary_dry_run_omits_repo_layout_reminder(
    home, links, offline_install, capsys
):
    """A dry run writes nothing, so the summary must not describe harnesses
    as selected-for-provisioning."""
    ctx = make_ctx(home, harnesses=("claude",), dry_run=True)
    install.run_install(ctx, links)
    out = capsys.readouterr().out

    assert "shared source" not in out


# ── rename-transition data upgrade ────────────────────────────────────────────
# rename-transition: remove after the clean-break renames

import json as _json  # noqa: E402

import rename_transition  # noqa: E402


class _ListAdapter:
    """A one-file test store: a bare list is v1, {"v": 2, ...} is v2."""

    name = "probe"
    current_version = 2
    supported_versions = frozenset({1})

    def discover(self, home):
        path = home / "probe-store.json"
        return [path] if path.exists() else []

    def version_of(self, data):
        obj = _json.loads(data)
        return 1 if isinstance(obj, list) else obj["v"]

    def load(self, data):
        obj = _json.loads(data)
        return obj if isinstance(obj, list) else obj["items"]

    def dump(self, obj, version):
        return _json.dumps({"v": version, "items": obj}).encode()


def _probe_registry(monkeypatch, apply=lambda items: [i * 2 for i in items]):
    monkeypatch.setattr(rename_transition, "MOVES", ())
    monkeypatch.setattr(rename_transition, "ADAPTERS", (_ListAdapter(),))
    monkeypatch.setattr(
        rename_transition,
        "TRANSFORMS",
        (rename_transition.Transform("probe", 1, 2, apply, "double"),),
    )


@pytest.fixture
def _isolated_lock(tmp_path, monkeypatch):
    import migration_lock

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    migration_lock._reset_for_tests()
    yield
    migration_lock._reset_for_tests()


def test_report_legacy_env_parses_alone():
    opts = install.parse_args(["--report-legacy-env"])
    assert opts.report_legacy_env


@pytest.mark.parametrize(
    "extra", [["--harness=claude"], ["--dry-run"], ["--check-links"]]
)
def test_report_legacy_env_refuses_other_flags(extra):
    with pytest.raises(SystemExit) as exc:
        install.parse_args(["--report-legacy-env", *extra])
    assert exc.value.code == 2


def test_data_transforms_noop_with_empty_registry(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(rename_transition, "MOVES", ())
    ctx = make_ctx(tmp_path)
    install.run_data_transforms(ctx)
    assert capsys.readouterr().out == ""
    assert not ctx.reporter.skipped


def test_data_transforms_apply_when_link_audit_is_clean(
    tmp_path, monkeypatch, capsys, _isolated_lock
):
    _probe_registry(monkeypatch)
    store = tmp_path / "probe-store.json"
    store.write_text("[1, 2]")
    monkeypatch.setattr(install, "_transform_link_blockers", lambda ctx: [])
    ctx = make_ctx(tmp_path)
    install.run_data_transforms(ctx)
    assert _json.loads(store.read_text()) == {"v": 2, "items": [2, 4]}
    assert "restart any open agent sessions" in capsys.readouterr().out
    assert not ctx.reporter.skipped


def test_data_transforms_skipped_on_a_real_wrong_target_link(
    tmp_path, monkeypatch, _isolated_lock
):
    _probe_registry(monkeypatch)
    store = tmp_path / "probe-store.json"
    store.write_text("[1, 2]")
    planted = tmp_path / ".agent-toolkit" / "scripts" / "cli_common.py"
    planted.parent.mkdir(parents=True)
    planted.symlink_to(tmp_path / "old-checkout" / "agent-scripts" / "cli_common.py")
    ctx = make_ctx(tmp_path)
    install.run_data_transforms(ctx)
    assert _json.loads(store.read_text()) == [1, 2]
    assert any("data upgrade" in s and "link problem" in s for s in ctx.reporter.skipped)


def test_data_transform_error_is_a_failed_step(tmp_path, monkeypatch, _isolated_lock):
    def boom(items):
        raise RuntimeError("bad data")

    _probe_registry(monkeypatch, apply=boom)
    store = tmp_path / "probe-store.json"
    store.write_text("[1]")
    monkeypatch.setattr(install, "_transform_link_blockers", lambda ctx: [])
    ctx = make_ctx(tmp_path)
    install.run_data_transforms(ctx)
    assert _json.loads(store.read_text()) == [1]
    assert any("bad data" in s for s in ctx.reporter.skipped)


@pytest.fixture
def _toolkit_decisions(tmp_path, monkeypatch):
    """A tmp toolkit root, so the shipped store move never sees the session HOME."""
    import agent_toolkit_paths

    root = tmp_path / "toolkit"
    monkeypatch.setenv("AGENT_TOOLKIT_HOME", str(root))
    agent_toolkit_paths.DEFAULT_RESOLVER.invalidate()
    decisions = root / "data" / "grill"
    decisions.mkdir(parents=True)
    yield decisions
    agent_toolkit_paths.DEFAULT_RESOLVER.invalidate()


def _old_registry(decisions):
    old = decisions / "vitals"
    old.mkdir()
    files = {"_global.json": b'[{"text": "t", "status": "active"}]', "s.json": b"[]"}
    for name, data in files.items():
        (old / name).write_bytes(data)
    return files


def test_data_transforms_move_the_decision_registry(
    tmp_path, monkeypatch, capsys, _isolated_lock, _toolkit_decisions
):
    files = _old_registry(_toolkit_decisions)
    monkeypatch.setattr(install, "_transform_link_blockers", lambda ctx: [])
    ctx = make_ctx(tmp_path)
    install.run_data_transforms(ctx)
    new = _toolkit_decisions / "decision_registry"
    assert {p.name: p.read_bytes() for p in new.iterdir()} == files
    assert not (_toolkit_decisions / "vitals").exists()
    assert "moved decision-registry" in capsys.readouterr().out
    install.run_data_transforms(ctx)
    assert capsys.readouterr().out == ""


def test_data_transforms_move_the_adversarial_review_runs(
    tmp_path, monkeypatch, capsys, _isolated_lock, _toolkit_decisions
):
    old = _toolkit_decisions / "second-opinion-runs"
    old.mkdir()
    files = {"0123abcd.json": b'{"rounds": 2}', "4567ef01.json": b'{"rounds": 1}'}
    for name, data in files.items():
        (old / name).write_bytes(data)
    monkeypatch.setattr(install, "_transform_link_blockers", lambda ctx: [])
    ctx = make_ctx(tmp_path)
    install.run_data_transforms(ctx)
    new = _toolkit_decisions / "adversarial-review-runs"
    assert {p.name: p.read_bytes() for p in new.iterdir()} == files
    assert not old.exists()
    assert "moved adversarial-review-runs" in capsys.readouterr().out
    install.run_data_transforms(ctx)
    assert capsys.readouterr().out == ""


def test_data_transforms_dry_run_previews_the_move(
    tmp_path, capsys, _isolated_lock, _toolkit_decisions
):
    _old_registry(_toolkit_decisions)
    install.run_data_transforms(make_ctx(tmp_path, dry_run=True))
    assert "would move decision-registry" in capsys.readouterr().out
    assert (_toolkit_decisions / "vitals").is_dir()
    assert not (_toolkit_decisions / "decision_registry").exists()


def test_data_transforms_link_problem_skips_the_move(
    tmp_path, _isolated_lock, _toolkit_decisions
):
    _old_registry(_toolkit_decisions)
    planted = tmp_path / ".agent-toolkit" / "scripts" / "cli_common.py"
    planted.parent.mkdir(parents=True)
    planted.symlink_to(tmp_path / "old-checkout" / "agent-scripts" / "cli_common.py")
    ctx = make_ctx(tmp_path)
    install.run_data_transforms(ctx)
    assert (_toolkit_decisions / "vitals").is_dir()
    assert any("link problem" in s for s in ctx.reporter.skipped)


@pytest.mark.parametrize("dry_run", [False, True])
def test_data_transforms_both_registry_dirs_skip_the_step(
    tmp_path, monkeypatch, _isolated_lock, _toolkit_decisions, dry_run
):
    files = _old_registry(_toolkit_decisions)
    (_toolkit_decisions / "decision_registry").mkdir()
    monkeypatch.setattr(install, "_transform_link_blockers", lambda ctx: [])
    ctx = make_ctx(tmp_path, dry_run=dry_run)
    install.run_data_transforms(ctx)
    old = _toolkit_decisions / "vitals"
    assert {p.name: p.read_bytes() for p in old.iterdir()} == files
    assert any("data upgrade" in s and "both exist" in s for s in ctx.reporter.skipped)


def test_data_transforms_print_nothing_when_the_locked_run_applies_nothing(
    tmp_path, monkeypatch, capsys
):
    calls = []
    monkeypatch.setattr(rename_transition, "pending_transforms", lambda home: ["x"])
    monkeypatch.setattr(
        rename_transition,
        "run_transforms",
        lambda home, dry_run: calls.append(dry_run) or [],
    )
    monkeypatch.setattr(install, "_transform_link_blockers", lambda ctx: [])
    ctx = make_ctx(tmp_path)
    install.run_data_transforms(ctx)
    assert calls == [False]
    assert capsys.readouterr().out == ""
    assert not ctx.reporter.skipped


def test_data_transforms_dry_run_previews_only(tmp_path, monkeypatch, capsys, _isolated_lock):
    _probe_registry(monkeypatch)
    store = tmp_path / "probe-store.json"
    store.write_text("[1]")
    ctx = make_ctx(tmp_path, dry_run=True)
    install.run_data_transforms(ctx)
    assert _json.loads(store.read_text()) == [1]
    assert "would apply probe v1->v2" in capsys.readouterr().out


def test_data_transforms_skipped_when_a_script_link_is_a_regular_file(
    tmp_path, monkeypatch, _isolated_lock
):
    """A stale real file where a link belongs is old code too."""
    _probe_registry(monkeypatch)
    store = tmp_path / "probe-store.json"
    store.write_text("[1, 2]")
    stale = tmp_path / ".agent-toolkit" / "scripts" / "cli_common.py"
    stale.parent.mkdir(parents=True)
    stale.write_text("# an old copy, not a link\n")
    ctx = make_ctx(tmp_path)
    install.run_data_transforms(ctx)
    assert _json.loads(store.read_text()) == [1, 2]
    assert any("data upgrade" in s for s in ctx.reporter.skipped)


def test_data_transforms_skipped_when_links_point_into_another_checkout(
    tmp_path, monkeypatch, _isolated_lock
):
    """A link left pointing into another checkout is code this install did not place."""
    _probe_registry(monkeypatch)
    store = tmp_path / "probe-store.json"
    store.write_text("[1, 2]")
    monkeypatch.setattr(
        install.link_inspect,
        "collect_link_findings",
        lambda **kw: install.link_inspect.LinkAuditResult(
            findings=[], foreign={tmp_path / "other-checkout": 3}, dirs_audited=0
        ),
    )
    ctx = make_ctx(tmp_path)
    install.run_data_transforms(ctx)
    assert _json.loads(store.read_text()) == [1, 2]
    assert any("another checkout" in s for s in ctx.reporter.skipped)

# ── uninstall completion after a guard-blocked key is retried ──────────────


@pytest.mark.regression(
    "uninstall-incomplete-after-guard-retry",
    "AssertionError: second run after a successful guard retry did not complete",
)
def test_uninstall_reaches_completion_after_a_guard_blocked_key_is_retried(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A guard block is retryable, so a successful retry must complete the run.

    Run 1 records the guard block (exit 1, by design). Run 2 re-attempts the
    key and removes it -- nothing is left unresolved, so the run must exit 0
    and finalize the state rather than keep counting the superseded guard
    entry as a failure.
    """
    guarded = home / "settings.json"
    guarded.write_text("x")
    ctx = make_ctx(home, yes=True)
    baseline = uninstall_state.Baseline()
    baseline.add_layer(
        "2024-01-01T00:00:00+00:00",
        {
            uninstall_state.file_key(guarded): {
                "state": "absent",
                "needs_vscode_guard": True,
            }
        },
    )
    uninstall_state.save_baseline(ctx.state_dir, baseline)

    running = {"value": True}
    monkeypatch.setattr(
        settings_seed_drift_check,
        "_vscode_process_running",
        lambda: running["value"],
    )

    # Two blocks, so the completion sweep has to pick the newest entry rather
    # than merely tolerating a single stale one.
    assert install.do_uninstall(make_ctx(home, yes=True)) == 1
    assert install.do_uninstall(make_ctx(home, yes=True)) == 1
    assert guarded.exists()

    running["value"] = False
    second = install.do_uninstall(make_ctx(home, yes=True))

    assert not guarded.exists()
    assert second == 0, "second run after a successful guard retry did not complete"
    assert not uninstall_state.baseline_path(ctx.state_dir).exists()


# ── rc restore: live-content revalidation at execution time ────────────────


def _rc_restore_baseline_and_report(
    ctx: install.Context, paths: list[Path], baseline_bytes: bytes
) -> tuple[uninstall_state.Baseline, dict[str, uninstall_state.Classification]]:
    """A baseline + preflight report whose rc-file keys are owned/restore.

    Mirrors what ``build_preflight_report`` produces for an rc file the
    installer appended to: recorded baseline content, plus the append-only
    reclassification's owned/restore verdict.
    """
    blob = uninstall_state.write_blob(ctx.state_dir, baseline_bytes)
    baseline = uninstall_state.Baseline()
    baseline.add_layer(
        "2024-01-01T00:00:00+00:00",
        {
            uninstall_state.file_key(path): {"state": "present", "blob": blob}
            for path in paths
        },
    )
    report = {
        uninstall_state.file_key(path): uninstall_state.Classification(
            uninstall_state.BUCKET_OWNED,
            uninstall_state.ACTION_RESTORE,
            "appended to since baseline — restore original content",
        )
        for path in paths
    }
    return baseline, report


def _ledger_for(ctx: install.Context) -> uninstall_state.UninstallLedger:
    return uninstall_state.UninstallLedger(
        uninstall_state.uninstall_ledger_path(ctx.state_dir)
    )


@pytest.mark.regression(
    "rc-restore-overwrites-post-preflight-edit",
    "AssertionError: an rc edit made after preflight was overwritten",
)
def test_execute_file_symlink_phase_refuses_a_restore_once_the_rc_file_is_no_longer_a_pure_append(
    home: Path,
) -> None:
    """The owned/restore verdict is about preflight-time bytes, not execution-time.

    The interactive confirmation sits between the two, so an edit landing in
    that window must not be silently overwritten with the baseline blob. The
    control in the same run proves the guard did not merely disable restores:
    a file that is still a pure append is restored, as before.
    """
    ctx = make_ctx(home)
    baseline_bytes = b"export A=1\n"
    block = b"# installer block\n"
    appended = home / ".zshrc"
    appended.write_bytes(baseline_bytes + block)
    edited = home / ".bashrc"
    edited.write_bytes(baseline_bytes + block)
    baseline, report = _rc_restore_baseline_and_report(
        ctx, [appended, edited], baseline_bytes
    )

    appended.write_bytes(baseline_bytes + block + b"# my own line\n")
    edited.write_bytes(b"# my own edit\n" + baseline_bytes + block)

    ledger = _ledger_for(ctx)
    install.execute_file_symlink_phase(ctx, baseline, report, ledger)
    outcomes = {e["key"]: e["outcome"] for e in ledger.entries()}

    # Control: still a pure append -> restored to the recorded baseline.
    assert appended.read_bytes() == baseline_bytes
    assert outcomes[uninstall_state.file_key(appended)] == "ok"
    # No longer a pure append -> left exactly as the user left it.
    assert edited.read_bytes() == b"# my own edit\n" + baseline_bytes + block, (
        "an rc edit made after preflight was overwritten"
    )
    assert outcomes[uninstall_state.file_key(edited)].startswith("unresolved")


@pytest.mark.regression(
    "rc-restore-recreates-deleted-file",
    "AssertionError: an rc file deleted after preflight was recreated",
)
def test_execute_file_symlink_phase_does_not_recreate_an_rc_file_deleted_after_preflight(
    home: Path,
) -> None:
    """A file deleted in the confirmation window is not resurrected from the blob."""
    ctx = make_ctx(home)
    baseline_bytes = b"export A=1\n"
    rc = home / ".zshrc"
    rc.write_bytes(baseline_bytes + b"# installer block\n")
    baseline, report = _rc_restore_baseline_and_report(ctx, [rc], baseline_bytes)

    rc.unlink()

    ledger = _ledger_for(ctx)
    install.execute_file_symlink_phase(ctx, baseline, report, ledger)
    outcomes = {e["key"]: e["outcome"] for e in ledger.entries()}

    assert not rc.exists(), "an rc file deleted after preflight was recreated"
    assert outcomes[uninstall_state.file_key(rc)].startswith("unresolved")


@pytest.mark.regression(
    "rc-restore-writes-through-replacement-symlink",
    "AssertionError: the replacement symlink's target was overwritten",
)
def test_execute_file_symlink_phase_does_not_restore_through_a_replacement_symlink(
    home: Path,
) -> None:
    """A path swapped for a symlink must not cause the link target to be written."""
    ctx = make_ctx(home)
    baseline_bytes = b"export A=1\n"
    block = b"# installer block\n"
    rc = home / ".zshrc"
    rc.write_bytes(baseline_bytes + block)
    baseline, report = _rc_restore_baseline_and_report(ctx, [rc], baseline_bytes)

    target = home / "elsewhere.txt"
    target_content = baseline_bytes + b"# someone else's file\n"
    target.write_bytes(target_content)
    rc.unlink()
    rc.symlink_to(target)

    ledger = _ledger_for(ctx)
    install.execute_file_symlink_phase(ctx, baseline, report, ledger)
    outcomes = {e["key"]: e["outcome"] for e in ledger.entries()}

    assert target.read_bytes() == target_content, (
        "the replacement symlink's target was overwritten"
    )
    assert outcomes[uninstall_state.file_key(rc)].startswith("unresolved")


@pytest.mark.regression(
    "rc-restore-not-retryable-after-refusal",
    "AssertionError: the refused restore overwrote the file",
)
def test_execute_file_symlink_phase_retries_a_revalidation_blocked_restore(
    home: Path,
) -> None:
    """A refused restore stays retryable, so the CLI's retry advice is true.

    A permanent refusal would leave the user with a re-run that silently skips
    the file while still reporting it as unresolved.
    """
    ctx = make_ctx(home)
    baseline_bytes = b"export A=1\n"
    block = b"# installer block\n"
    rc = home / ".zshrc"
    rc.write_bytes(baseline_bytes + block)
    baseline, report = _rc_restore_baseline_and_report(ctx, [rc], baseline_bytes)
    ledger = _ledger_for(ctx)

    edited = b"# my own edit\n" + baseline_bytes + block
    rc.write_bytes(edited)
    install.execute_file_symlink_phase(ctx, baseline, report, ledger)
    assert rc.read_bytes() == edited, "the refused restore overwrote the file"
    # The refusal really was recorded -- otherwise a skipped restore would
    # look the same as a refused one, and the supersession below would prove
    # nothing.
    assert len(ledger.entries()) == 1
    assert ledger.entries()[0]["outcome"].startswith("unresolved")

    rc.write_bytes(baseline_bytes + block)  # the user reverts the edit
    install.execute_file_symlink_phase(ctx, baseline, report, ledger)

    assert rc.read_bytes() == baseline_bytes
    assert [e["outcome"] for e in ledger.entries()][-1] == "ok"
    assert len(ledger.entries()) == 2  # the retry superseded, never rewrote


@pytest.mark.regression(
    "deferred-guard-block-keeps-uninstall-incomplete",
    "AssertionError: a deferral whose key needs nothing anymore still blocks completion",
)
def test_uninstall_completes_once_a_deferred_key_needs_nothing(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deferral is not a permanent failure: the user finishing by hand counts.

    Run 1 is blocked by the VS Code guard, leaving a retryable ledger entry.
    The user then removes the file themselves, so preflight reports it
    preserved and there is nothing left to attempt — the superseded deferral
    must not keep reporting the run incomplete.
    """
    guarded = home / "settings.json"
    guarded.write_text("x")
    ctx = make_ctx(home, yes=True)
    baseline = uninstall_state.Baseline()
    baseline.add_layer(
        "2024-01-01T00:00:00+00:00",
        {
            uninstall_state.file_key(guarded): {
                "state": "absent",
                "needs_vscode_guard": True,
            }
        },
    )
    uninstall_state.save_baseline(ctx.state_dir, baseline)

    monkeypatch.setattr(
        settings_seed_drift_check, "_vscode_process_running", lambda: True
    )
    assert install.do_uninstall(make_ctx(home, yes=True)) == 1

    guarded.unlink()  # the user does by hand what the guard deferred

    code = install.do_uninstall(make_ctx(home, yes=True))

    assert code == 0, (
        "a deferral whose key needs nothing anymore still blocks completion"
    )


# ── herdr owns its hook wiring ────────────────────────────────────────────────


def _herdr_marked(path: Path) -> Path:
    """Write a herdr-managed hook script (its own machine marker) at ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# installed by herdr\n# HERDR_INTEGRATION_ID=claude\n")
    return path


def _agy_hook_script(home: Path) -> Path:
    return _herdr_marked(home / ".gemini" / "config" / "hooks" / "herdr-agent-state.sh")


def agy_seed_document() -> dict[str, object]:
    """The repo's real agy seed, parsed (no herdr block — see harness_spec)."""
    return json.loads((REPO_ROOT / "agy" / "hooks.json").read_text())


def test_seed_agy_hooks_copies_a_seed_when_none_is_live(home):
    ctx = make_ctx(home, harnesses=("agy",))
    name, drift = install.seed_agy_hooks(ctx)
    dest = home / ".gemini" / "config" / "hooks.json"
    assert name == "hooks.json"
    assert drift == ""
    assert dest.read_text() == (REPO_ROOT / "agy" / "hooks.json").read_text()
    assert kinds(ctx, "file-copied") == [{"kind": "file-copied", "dest": str(dest)}]


def test_seed_agy_hooks_ignores_herdrs_own_block_in_the_live_copy(home):
    _agy_hook_script(home)
    live = agy_seed_document()
    live["herdr"] = {
        "PreInvocation": [
            {
                "command": "bash ~/.gemini/config/hooks/herdr-agent-state.sh session",
                "type": "command",
            }
        ]
    }
    dest = home / ".gemini" / "config" / "hooks.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(live, indent=2) + "\n")

    ctx = make_ctx(home, harnesses=("agy",))
    assert install.seed_agy_hooks(ctx)[1] == ""
    assert json.loads(dest.read_text()) == live


def test_seed_agy_hooks_reports_a_toolkit_block_difference(home):
    dest = home / ".gemini" / "config" / "hooks.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    live = agy_seed_document()
    live["worktree-guard"]["PreToolUse"][0]["hooks"][0]["command"] = "python3 other.py"
    dest.write_text(json.dumps(live, indent=2) + "\n")

    ctx = make_ctx(home, harnesses=("agy",))
    drift = install.seed_agy_hooks(ctx)[1]
    assert "worktree-guard" in drift


def test_reseed_agy_hooks_keeps_herdrs_block_and_refreshes_ours(home):
    """herdr writes its own top-level block into the live agy copy; a reseed
    must publish the toolkit's seed without deleting that block."""
    script = _agy_hook_script(home)
    herdr_block = {
        "PreInvocation": [
            {"command": f"bash '{script}' session", "timeout": 10, "type": "command"}
        ]
    }
    live = agy_seed_document()
    live["worktree-guard"]["PreToolUse"][0]["hooks"][0]["command"] = "python3 old.py"
    live["herdr"] = herdr_block
    dest = home / ".gemini" / "config" / "hooks.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(live, indent=2) + "\n")

    ctx = make_ctx(home, harnesses=("agy",), reseed=True)
    assert install.seed_agy_hooks(ctx)[1] == ""

    reseeded = json.loads(dest.read_text())
    assert reseeded["herdr"] == herdr_block
    del reseeded["herdr"]
    assert reseeded == agy_seed_document()


def test_herdr_migration_leaves_a_foreign_symlink_alone(home):
    """The migration only ever replaces this repo's own link."""
    foreign = home / "other-tool" / "hooks.json"
    foreign.parent.mkdir(parents=True, exist_ok=True)
    foreign.write_text("{}\n")
    dest = home / ".gemini" / "config" / "hooks.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.symlink_to(foreign)

    ctx = make_ctx(home, harnesses=("agy",))
    install.migrate_herdr_hook_ownership(ctx)

    assert dest.is_symlink()
    assert foreign.read_text() == "{}\n"
    # And the seed step reports nothing rather than writing through it.
    assert install.seed_agy_hooks(ctx) == ("", "")
    assert kinds(ctx, "file-copied") == []



def test_herdr_migration_does_not_write_through_a_dangling_foreign_symlink(home):
    dest = home / ".gemini" / "config" / "hooks.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    missing = home / "other-tool" / "gone.json"
    dest.symlink_to(missing)

    ctx = make_ctx(home, harnesses=("agy",))
    install.migrate_herdr_hook_ownership(ctx)

    assert dest.is_symlink()
    assert not missing.exists()



def test_herdr_migration_replaces_the_symlink_and_keeps_herdr_block(home):
    """The live symlink into the checkout becomes a copy carrying herdr's block."""
    _agy_hook_script(home)
    seeded = (REPO_ROOT / "agy" / "hooks.json").read_text()
    live_document = json.loads(seeded)
    live_document["herdr"] = {
        "PreInvocation": [
            {
                "command": "bash ~/.gemini/config/hooks/herdr-agent-state.sh session",
                "type": "command",
            }
        ]
    }
    # In the reported incident herdr wrote *through* the symlink, so the live
    # content (== the tracked file it pointed at) already carries the block.
    repo_seed = home / "checkout" / "agy" / "hooks.json"
    repo_seed.parent.mkdir(parents=True, exist_ok=True)
    repo_seed.write_text(json.dumps(live_document, indent=2) + "\n")
    dest = home / ".gemini" / "config" / "hooks.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.symlink_to(repo_seed)

    ctx = make_ctx(home, harnesses=("agy",), repo_root=home / "checkout")
    ctx.manifest.record_symlink(dest, repo_seed)
    install.migrate_herdr_hook_ownership(ctx)

    assert not dest.is_symlink()
    written = json.loads(dest.read_text())
    assert written["herdr"] == live_document["herdr"]
    assert kinds(ctx, "symlink-created") == []
    assert kinds(ctx, "file-copied") == [{"kind": "file-copied", "dest": str(dest)}]



def test_migration_prunes_only_the_retired_claude_entry(home):
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    keep = {
        "matcher": "^(startup|resume)$",
        "hooks": [
            {
                "type": "command",
                "command": "bash ~/.claude/hooks/herdr-agent-state.sh session",
            }
        ],
    }
    retired = {
        "matcher": "*",
        "hooks": [
            {"type": "command", "command": harness_spec.RETIRED_HOOK_COMMANDS[0]}
        ],
    }
    dest.write_text(
        json.dumps(
            {"permissions": {"allow": []}, "hooks": {"SessionStart": [retired, keep]}}
        )
    )

    ctx = make_ctx(home, harnesses=("claude",))
    install.migrate_herdr_hook_ownership(ctx)

    written = json.loads(dest.read_text())
    assert written["hooks"]["SessionStart"] == [keep]
    assert (dest.parent / "settings.json.bak").exists()
    assert kinds(ctx, "file-backed-up")



def test_migration_is_a_no_op_under_adopt(home):
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "hooks": {
            "SessionStart": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": harness_spec.RETIRED_HOOK_COMMANDS[0],
                        }
                    ],
                }
            ]
        }
    }
    dest.write_text(json.dumps(body))
    ctx = make_ctx(home, harnesses=("claude",), adopt=True)
    install.migrate_herdr_hook_ownership(ctx)
    assert json.loads(dest.read_text()) == body



def test_migration_prunes_a_retired_entry_sharing_a_matcher_group(home):
    """A retired command inside a mixed matcher group is dropped, not kept —

    the walker must see the removal at entry level: a mixed group yields one
    kept group and one removed group, so a group-count check reads it as
    no-change and the duplicate survives.
    """
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [
                        {
                            "matcher": "*",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": (
                                        "python3 "
                                        "~/.agent-toolkit/scripts/sessionstart_checks.py"
                                    ),
                                },
                                {
                                    "type": "command",
                                    "command": harness_spec.RETIRED_HOOK_COMMANDS[0],
                                },
                            ],
                        }
                    ]
                }
            }
        )
    )

    ctx = make_ctx(home, harnesses=("claude",))
    install.migrate_herdr_hook_ownership(ctx)

    written = json.loads(dest.read_text())
    assert written["hooks"]["SessionStart"] == [
        {
            "matcher": "*",
            "hooks": [
                {
                    "type": "command",
                    "command": "python3 ~/.agent-toolkit/scripts/sessionstart_checks.py",
                }
            ],
        }
    ]


def test_agy_adopt_reports_a_toolkit_block_difference(tmp_path, home, monkeypatch):
    """Adopting a live agy hooks.json with a changed toolkit block describes
    the drift instead of crashing on the missing text-level helper."""
    repo = tmp_path / "repo"
    seed = repo / "agy" / "hooks.json"
    seed.parent.mkdir(parents=True)
    seed.write_text((REPO_ROOT / "agy" / "hooks.json").read_text())
    _stub_clean_git(monkeypatch)
    live = agy_seed_document()
    live["worktree-guard"]["PreToolUse"][0]["hooks"][0]["command"] = "python3 other.py"
    dest = home / ".gemini" / "config" / "hooks.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(live, indent=2) + "\n")

    ctx = make_ctx(home, harnesses=("agy",), adopt=True, repo_root=repo)
    _, drift = install.seed_agy_hooks(ctx)

    assert drift == ""
    adopted = json.loads(seed.read_text())
    assert (
        adopted["worktree-guard"]["PreToolUse"][0]["hooks"][0]["command"]
        == "python3 other.py"
    )


def test_migration_never_overwrites_an_existing_backup(home):
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [
                        {
                            "matcher": "*",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": harness_spec.RETIRED_HOOK_COMMANDS[0],
                                }
                            ],
                        }
                    ]
                }
            }
        )
    )
    backup = dest.parent / "settings.json.bak"
    backup.write_text("untracked original")

    ctx = make_ctx(home, harnesses=("claude",))
    install.migrate_herdr_hook_ownership(ctx)

    assert backup.read_text() == "untracked original"
    assert kinds(ctx, "file-backed-up") == []



def test_uninstall_owned_destinations_covers_agy_hooks_only_when_selected(home):
    class _Ctx:
        def __init__(self, harnesses):
            self.home = home
            self._harnesses = harnesses

        def has_harness(self, name):
            return name in self._harnesses

    deps = install._uninstall_deps()
    agy_dest = home / ".gemini" / "config" / "hooks.json"

    with_agy = uninstall_exec._uninstall_owned_destinations(
        deps, _Ctx(("agy",)), []
    )
    without_agy = uninstall_exec._uninstall_owned_destinations(
        deps, _Ctx(("claude",)), []
    )
    assert agy_dest in with_agy
    assert agy_dest not in without_agy


def test_uninstall_owned_destinations_covers_codex_rules_only_when_selected(home):
    """--uninstall must restore/remove the seeded Codex rules file.

    This inventory is hardcoded per harness; a missing entry leaves the file
    behind after uninstall even though --rollback (manifest-driven) removes it.
    """

    class _Ctx:
        def __init__(self, harnesses):
            self.home = home
            self._harnesses = harnesses

        def has_harness(self, name):
            return name in self._harnesses

    deps = install._uninstall_deps()
    codex_dest = home / ".codex" / "rules" / "agent-toolkit.rules"

    with_codex = uninstall_exec._uninstall_owned_destinations(
        deps, _Ctx(("codex",)), []
    )
    without_codex = uninstall_exec._uninstall_owned_destinations(
        deps, _Ctx(("claude",)), []
    )
    assert codex_dest in with_codex
    assert codex_dest not in without_codex


def test_adopt_never_copies_a_herdr_hook_entry_into_the_seed(
    tmp_path, home, monkeypatch
):
    """Adoption must not re-import the wiring this change removed."""
    _herdr_marked(home / ".claude" / "hooks" / "herdr-agent-state.sh")
    toolkit_entry = {
        "type": "command",
        "command": "python3 ~/.agent-toolkit/scripts/sessionstart_checks.py",
    }
    seed_body = {
        "permissions": {"allow": []},
        "hooks": {"SessionStart": [{"hooks": [toolkit_entry]}]},
    }
    repo, seed = _adopt_repo(
        tmp_path, name="settings.json", content=json.dumps(seed_body, indent=2) + "\n"
    )
    live = json.loads(seed.read_text())
    live["hooks"]["SessionStart"].append(
        {
            "matcher": "^(startup|resume)$",
            "hooks": [
                {
                    "type": "command",
                    "command": "bash ~/.claude/hooks/herdr-agent-state.sh session",
                }
            ],
        }
    )
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(live, indent=2) + "\n")
    _stub_clean_git(monkeypatch)

    ctx = make_ctx(home, harnesses=("claude",), adopt=True, repo_root=repo)
    drift = install.seed_claude_settings(ctx)[1]

    assert drift == ""
    assert seed.read_text() == json.dumps(seed_body, indent=2) + "\n"


def test_reseed_keeps_live_herdr_entries_and_unescaped_text(tmp_path, home):
    _herdr_marked(home / ".claude" / "hooks" / "herdr-agent-state.sh")
    # A non-ASCII seed value, so an escaping writer would fail this test.
    repo = tmp_path / "seed-repo"
    (repo / "claude").mkdir(parents=True)
    seed_body = json.loads((REPO_ROOT / "claude" / "settings.json").read_text())
    seed_body["permissions"]["allow"].append("Bash(echo —)")
    (repo / "claude" / "settings.json").write_text(
        json.dumps(seed_body, indent=2, ensure_ascii=False) + "\n"
    )
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    live = json.loads((REPO_ROOT / "claude" / "settings.json").read_text())
    live["model"] = "drifted — em dash stays literal"
    live["hooks"]["SessionStart"].append(
        {
            "matcher": "^(startup|resume)$",
            "hooks": [
                {
                    "type": "command",
                    "command": "bash ~/.claude/hooks/herdr-agent-state.sh session",
                }
            ],
        }
    )
    dest.write_text(json.dumps(live, indent=2, ensure_ascii=False) + "\n")

    ctx = make_ctx(home, harnesses=("claude",), reseed=True, repo_root=repo)
    drift = install.seed_claude_settings(ctx)[1]

    assert drift == ""
    written = dest.read_text()
    assert "—" in written
    assert "\\u2014" not in written
    reseeded = json.loads(written)
    assert reseeded["model"] != "drifted — em dash stays literal"
    assert len(reseeded["hooks"]["SessionStart"]) == 2
    assert (
        reseeded["hooks"]["SessionStart"][1]["hooks"][0]["command"]
        == "bash ~/.claude/hooks/herdr-agent-state.sh session"
    )


def test_reseed_refuses_when_the_live_file_does_not_parse(home):
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("{ this is not json")

    ctx = make_ctx(home, harnesses=("claude",), reseed=True)
    drift = install.seed_claude_settings(ctx)[1]

    assert drift
    assert dest.read_text() == "{ this is not json"
    assert kinds(ctx, "file-backed-up") == []


def test_herdr_migration_leaves_the_link_and_history_on_write_failure(
    home, monkeypatch
):
    """A failed write must not leave the live path missing or unowned."""
    repo_seed = home / "checkout" / "agy" / "hooks.json"
    repo_seed.parent.mkdir(parents=True, exist_ok=True)
    repo_seed.write_text((REPO_ROOT / "agy" / "hooks.json").read_text())
    dest = home / ".gemini" / "config" / "hooks.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.symlink_to(repo_seed)

    ctx = make_ctx(home, harnesses=("agy",), repo_root=home / "checkout")
    ctx.manifest.record_symlink(dest, repo_seed)

    def _raise(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(install.cli_common, "atomic_write_text", _raise)
    install.migrate_herdr_hook_ownership(ctx)

    assert dest.is_symlink()
    assert len(kinds(ctx, "symlink-created")) == 1
    assert kinds(ctx, "file-copied") == []
    assert ctx.reporter.skipped


def test_herdr_migration_resolves_a_relative_target_against_the_link(
    home, monkeypatch
):
    """A relative link is relative to its own directory, not the process cwd."""
    checkout = home / "checkout"
    repo_seed = checkout / "agy" / "hooks.json"
    repo_seed.parent.mkdir(parents=True, exist_ok=True)
    repo_seed.write_text((REPO_ROOT / "agy" / "hooks.json").read_text())
    dest = home / ".gemini" / "config" / "hooks.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.symlink_to(Path("../../checkout/agy/hooks.json"))

    ctx = make_ctx(home, harnesses=("agy",), repo_root=checkout)
    install.migrate_herdr_hook_ownership(ctx)

    assert not dest.is_symlink()
    assert json.loads(dest.read_text()) == agy_seed_document()


def test_migration_dry_run_previews_without_writing(home, capsys):
    dest = home / ".claude" / "settings.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "hooks": {
            "SessionStart": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": harness_spec.RETIRED_HOOK_COMMANDS[0],
                        }
                    ],
                }
            ]
        }
    }
    dest.write_text(json.dumps(body, indent=2) + "\n")
    ctx = make_ctx(home, harnesses=("claude",), dry_run=True)

    install.migrate_herdr_hook_ownership(ctx)

    assert json.loads(dest.read_text()) == body
    assert "would prune" in capsys.readouterr().out

def test_uninstall_removes_a_migrated_agy_hooks_copy(home):
    """The fresh-install baseline captures the agy hooks copy for removal."""
    class _Ctx:
        def __init__(self, harnesses):
            self.home = home
            self._harnesses = harnesses

        def has_harness(self, name):
            return name in self._harnesses

    deps = install._uninstall_deps()
    dest = home / ".gemini" / "config" / "hooks.json"
    assert dest in uninstall_exec._uninstall_owned_destinations(
        deps, _Ctx(("agy",)), []
    )

    state_dir = home / ".local" / "state" / "agent-toolkit"
    state_dir.mkdir(parents=True, exist_ok=True)
    records = uninstall_exec.capture_destination_records(
        [dest], home=home, state_dir=state_dir, blob_dir=None
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text((REPO_ROOT / "agy" / "hooks.json").read_text())

    recorded = records[uninstall_state.file_key(dest)]
    live = uninstall_state.capture_file(dest)
    verdict = uninstall_state.classify_ownership_key(
        uninstall_state.file_key(dest), recorded, live
    )
    assert verdict.bucket == uninstall_state.BUCKET_OWNED
    assert verdict.action == uninstall_state.ACTION_REMOVE


# ── AGENT_TOOLKIT_HOME root alias ──────────────────────────────────────────


def _root_alias(home):
    return home / ".agent-toolkit"


def _alias_history(ctx, dest):
    return [
        e
        for e in history(ctx)
        if e.get("kind") == "symlink-created" and e.get("dest") == str(dest)
    ]


def test_root_alias_places_tree_under_override(home, links, offline_install, monkeypatch):
    target = home / "relocated"
    monkeypatch.setenv("AGENT_TOOLKIT_HOME", str(target))
    ctx = make_ctx(home)
    assert install.run_install(ctx, links) == 0

    alias = _root_alias(home)
    assert alias.is_symlink()
    assert os.readlink(alias) == str(target)
    assert (target / "scripts" / "dev_status.py").is_symlink()
    assert len(_alias_history(ctx, alias)) == 1

    # Unset, default and equivalent spellings are no-op controls here.
    for value in (
        None,
        str(home / ".agent-toolkit"),
        str(home / "x" / ".." / ".agent-toolkit"),
    ):
        if value is None:
            monkeypatch.delenv("AGENT_TOOLKIT_HOME")
        else:
            monkeypatch.setenv("AGENT_TOOLKIT_HOME", value)
        assert install.run_install(make_ctx(home), links) == 0
        assert os.readlink(alias) == str(target)
        assert len(_alias_history(ctx, alias)) == 1


@pytest.mark.parametrize(
    "kind",
    [
        "dir",
        "file",
        "wrong-link",
        "nested",
        "ancestor",
        "target-file",
        "alias-to-home",
        "relative",
    ],
)
def test_root_alias_conflict_refuses_before_mutation(
    home, links, offline_install, monkeypatch, kind
):
    alias = _root_alias(home)
    target = home / "relocated"
    if kind == "dir":
        alias.mkdir()
        (alias / "sentinel").write_text("keep")
        value = str(target)
    elif kind == "file":
        alias.write_text("keep")
        value = str(target)
    elif kind == "wrong-link":
        alias.symlink_to(home / "elsewhere")
        value = str(target)
    elif kind == "nested":
        value = str(alias / "storage")
    elif kind == "ancestor":
        value = str(home)
    elif kind == "target-file":
        target.write_text("keep")
        value = str(target)
    elif kind == "alias-to-home":
        alias.symlink_to(home)
        value = str(home)
    else:
        value = "relative/path"
    monkeypatch.setenv("AGENT_TOOLKIT_HOME", value)

    ctx = make_ctx(home)
    assert install.run_install(ctx, links) != 0
    assert not ctx.manifest.path.exists()
    assert not (home / ".agent-toolkit.bak").exists()
    assert not (home / ".local" / "state" / STATE_DIR_NAME / "baseline.json").exists()
    if kind == "wrong-link":
        assert os.readlink(alias) == str(home / "elsewhere")
    elif kind == "alias-to-home":
        assert os.readlink(alias) == str(home)
    elif kind == "dir":
        assert (alias / "sentinel").read_text() == "keep"
    elif kind == "target-file":
        assert target.read_text() == "keep"
    else:
        assert not alias.is_symlink()


def test_root_alias_dry_run_previews_without_placing(
    home, links, offline_install, monkeypatch
):
    target = home / "relocated"
    monkeypatch.setenv("AGENT_TOOLKIT_HOME", str(target))
    placed = []
    real_symlink = install.symlink

    def _spy(ctx, src, dest):
        placed.append((src, dest))
        return real_symlink(ctx, src, dest)

    monkeypatch.setattr(install, "symlink", _spy)
    assert install.run_install(make_ctx(home, dry_run=True), links) == 0
    assert (target, _root_alias(home)) in placed
    assert not _root_alias(home).exists()
    assert not target.exists()


def test_uninstall_removes_root_alias_and_leaves_target(
    home, links, offline_install, monkeypatch
):
    target = home / "relocated"
    monkeypatch.setenv("AGENT_TOOLKIT_HOME", str(target))
    assert install.run_install(make_ctx(home), links) == 0
    alias = _root_alias(home)
    nested = target / "scripts" / "dev_status.py"
    assert nested.is_symlink()
    (target / "user-file.txt").write_text("keep")

    assert install.do_uninstall(make_ctx(home, yes=True)) == 0
    assert not alias.is_symlink()
    assert not alias.exists()
    assert (target / "user-file.txt").read_text() == "keep"
    assert not nested.is_symlink()


def test_root_alias_is_not_an_orphan(home, monkeypatch):
    target = home / "relocated"
    target.mkdir()
    alias = _root_alias(home)
    alias.symlink_to(target)
    ctx = make_ctx(home)
    ctx.manifest.record_symlink(alias, target)

    orphans = link_inspect.find_orphaned_links(
        [], manifest_entries=ctx.manifest.entries(), home=home
    )
    assert alias not in orphans
    findings: dict[str, list[str]] = defaultdict(list)
    install._check_orphaned_links(ctx, [], findings)
    assert not findings["orphaned"]


def test_root_alias_normalizes_override_spelling(home, links, offline_install, monkeypatch):
    target = home / "relocated"
    monkeypatch.setenv(
        "AGENT_TOOLKIT_HOME", str(home / ".agent-toolkit" / ".." / "relocated")
    )
    assert install.run_install(make_ctx(home), links) == 0
    assert os.readlink(_root_alias(home)) == str(target)
    assert not (home / ".agent-toolkit.bak").exists()
    assert (target / "scripts" / "dev_status.py").is_symlink()


def test_root_alias_already_linked_recreates_missing_target(
    home, links, offline_install, monkeypatch
):
    target = home / "relocated"
    monkeypatch.setenv("AGENT_TOOLKIT_HOME", str(target))
    assert install.run_install(make_ctx(home), links) == 0
    shutil.rmtree(target)
    assert install.run_install(make_ctx(home), links) == 0
    assert target.is_dir()
    assert (target / "scripts" / "dev_status.py").is_symlink()
    assert len(_alias_history(make_ctx(home), _root_alias(home))) == 1


def test_root_alias_default_symlink_is_not_an_override(
    home, links, offline_install, monkeypatch
):
    external = home / "external"
    _root_alias(home).symlink_to(external)
    monkeypatch.delenv("AGENT_TOOLKIT_HOME", raising=False)
    placed = []
    real_symlink = install.symlink

    def _spy(ctx, src, dest):
        placed.append(dest)
        return real_symlink(ctx, src, dest)

    monkeypatch.setattr(install, "symlink", _spy)
    install.run_install(make_ctx(home), links)
    assert _root_alias(home) not in placed


def test_root_alias_keeps_a_relative_correct_link(home, links, offline_install, monkeypatch):
    target = home / "relocated"
    target.mkdir()
    alias = _root_alias(home)
    alias.symlink_to("relocated")
    monkeypatch.setenv("AGENT_TOOLKIT_HOME", str(target))
    assert install.run_install(make_ctx(home), links) == 0
    assert os.readlink(alias) == "relocated"
    assert not _alias_history(make_ctx(home), alias)


def test_root_alias_accepts_symlinked_override_target(
    home, links, offline_install, monkeypatch
):
    real = home / "mnt"
    real.mkdir()
    link = home / "storage"
    link.symlink_to(real)
    monkeypatch.setenv("AGENT_TOOLKIT_HOME", str(link))
    assert install.run_install(make_ctx(home), links) == 0
    assert os.readlink(_root_alias(home)) == str(real)
    assert (real / "scripts" / "dev_status.py").is_symlink()
