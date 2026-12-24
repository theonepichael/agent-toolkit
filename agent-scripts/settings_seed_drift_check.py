#!/usr/bin/env python3
"""SessionStart hook + CLI: detect (and optionally fix) drift between the
live ``~/.claude/settings.json`` / ``~/.config/opencode/opencode.jsonc`` /
``~/.pi/agent/settings.json`` / ``~/.gemini/config/hooks.json`` / (under WSL)
the Windows-side VS Code ``settings.json`` and ``keybindings.json`` and their
seeds in this repo.

Herdr's agent-integration hook entries are not drift: herdr owns that wiring
(``herdr integration install <harness>`` writes it into the same files) and
the toolkit stopped seeding it, so every hook comparison here strips
herdr-managed entries from both sides first. Recognition is structural — the
managed script an entry runs, never its matcher or wording — see
``settings_seed.is_herdr_entry``. This includes the toolkit's own retired
herdr seed command (it runs herdr's script), which ``install.py``'s one-time
migration prunes instead. ``fix`` splices live's herdr entries back onto the
seed payload instead of deleting them, and ``sync-to-seed`` never copies them
into the repo.

Why this exists
---------------
install.py's seed_file contract is copy-once: settings.json and
opencode.jsonc are written the first time install.py runs on a machine,
then never overwritten (except a hook config gaining the toolkit's missing
hook entries when it had none) — because Claude Code and opencode both rewrite
these files in place as permissions get approved live, which would replace
a symlink with a plain file and silently detach the seed. install.py
already has helpers (``describe_settings_drift``, ``describe_opencode_drift``,
``opencode_bypass_drift``, ``json_key_drift``, ``_load_json_pair``) to report
divergence — but they only run when install.py is manually re-executed.
Nothing runs them automatically, so a live settings.json can silently drift
from the repo seed for days (this happened 2026-07-24 -> 2026-07-30). This
script closes that gap: a SessionStart hook prints a one-liner per drifted
file at the start of every Claude Code session.

What counts as drift
--------------------
A *denylist* of cosmetic keys is silently allowed to differ (per-machine
preferences). Everything else is reported as drift by default, so a
future security-relevant key Claude Code ships (``autoCompact``, ``sandbox``,
the already-shipped ``skipDangerousModePermissionPrompt``) is caught on the
first session after the schema change rather than silently ignored —
forcing a human to either silence it (add to cosmetics) or investigate.

    settings.json   cosmetic: theme, model, voice, voiceEnabled, agent,
                    tui, statusLine, autoMode
                    reported: everything else (permissions, hooks, and any
                    unknown future top-level key)
    opencode.jsonc  cosmetic: $schema, agent, model
                    reported: everything else (permission, and any unknown
                    future top-level key); a curated allowlist bypass
                    under ``permission.bash`` is surfaced verbatim as a
                    ``SECURITY:`` line, exactly as install.py prints it.
    pi settings.json report-only, no cosmetic split and no fix path: each
                    seed key missing from the live file is reported by its
                    dotted path (e.g. ``retry.maxRetries``); pi-maintained
                    keys (``lastChangelogVersion``) are ignored, and extra
                    or differing live keys are never reported. Missing or
                    unparseable live file is handled like the other seeds.
    VS Code         no cosmetic split — every setting/keybinding is a
    settings.json / legitimate user edit, not a security-relevant key.
    keybindings.json Drift is a plain whole-file text comparison (not a
                    JSON key diff): these are legal JSONC (comments,
                    trailing commas), which ``json.loads`` can't always
                    parse, so text equality is the only signal that can't
                    misreport a commented file as drift-free. Only checked
                    under WSL, when a Windows-side ``code`` CLI is found on
                    PATH (see ``_vscode_wsl_user_dir``).

Why the drift helpers are imported, not vendored
------------------------------------------------
A SessionStart hook is leaf infrastructure; importing a 1800-line
installer to reuse ~30 lines of pure drift helpers would have traded
trivial one-time duplication for permanent coupling — an import failure
(any ``ImportError`` propagating from a future edit to install.py)
would silently no-op the whole hook, disconnecting the smoke detector
from its battery. So ``json_key_drift`` and ``opencode_bypass_drift``
were vendored by hand — and drifted: install.py's bypass curation grew
from two patterns to sixteen without this hook noticing.

They are now imported from ``agent-scripts/settings_seed.py`` (the
small, stdlib-only module install.py's drift layer was extracted into,
which imports only its ``cli_common`` sibling — already this hook's
dependency), so the failure-isolation concern does not transfer and the
"keep in sync if it drifts" burden is gone: the check path tracks
settings_seed's canonical curation automatically. The fix path strips
that same reported set (curated patterns allowed live but absent from
seed) — stripping patterns from a live config is destructive, so the
policy decision to widen it from two patterns to the full curation is
explicit: a reported bypass is now always auto-repaired, and ``check``
and ``fix`` cannot disagree about which patterns those are.

Subcommands
-----------
    check   print a one-liner per drifted file (default). Silent when
            there's nothing to report. Any report — drift or a parse
            failure — exits 1, so ``check && echo CLEAN`` can't print CLEAN
            over a drift report. With ``--hook`` (the SessionStart hook):
            same messages, but always exits 0 — a hook must never fail the
            session, and Claude Code only keeps a zero-exit hook's stdout as
            context.
            Loud-fails (prints to stdout AND exits nonzero) when a file
            should be parseable but isn't — e.g. opencode.jsonc grew a
            ``//`` comment that ``json.loads`` can't read. Never pretends
            "no drift" on a parse failure. Under ``--hook`` that message is
            printed but the exit code is still 0, so a broken live file
            can't fail a session either. VS Code drift never loud-fails
            this way (there's no strict JSON loader for it — see above);
            its message is direction-neutral — ``check`` can't know
            algorithmically which side of a whole-file VS Code diff is
            "correct", so it names both ``push-vscode`` (repo->live) and
            ``sync-to-seed`` (live->repo) rather than recommending one by
            default.
    fix     additively merge drifted keys from the seed into the live
            file, preserving all live-only entries (which are almost
            certainly live approvals). Does NOT cover VS Code — VS Code
            drift is a whole-file text diff (see "What counts as drift"
            above), not a per-key JSON merge, so it isn't a fit for this
            additive-merge model in either direction. Also does NOT cover
            pi — pi drift is report-only (``check`` flags a missing seed
            key, nothing writes the live pi file). See ``push-vscode``
            below for the repo->live direction and ``sync-to-seed`` for
            live->repo:

            * ``permissions.allow``: union — append seed entries not in
              live; never remove live entries.
            * ``permissions.deny`` / ``permissions.ask``: union — append
              seed entries not in live; never remove live entries (adding
              a deny or ask only ever adds a block or a prompt).
            * ``permission.bash`` (opencode): union of seed patterns into
              live, placed for last-match-wins — the ``"*"`` catch-all
              first, a new allow right after it, a new ask just before the
              first live deny, a new deny last; never
              remove live patterns — **except** the allowlist bypasses
              ``check`` reports (curated patterns allowed live but absent
              from the seed), which are stripped from live even under
              additive policy.
            * ``fix`` never narrows a live allow or repairs a live key
              order it did not write; run ``gen_permissions.py
              --audit-live`` afterwards to see what still differs.
            * ``hooks``: wholesale-overwrite from seed (hooks are not
              live-modified by approval flows, so any divergence is
              genuine drift) — **except** when the seed's SessionStart
              hook groups are a weakened version of live's (the seed is
              missing, in count, any matcher group the live file has —
              counted as a multiset per matcher, malformed seed structure
              counting as zero). That shape is more plausibly a corrupted
              seed (a lossy rewrite, the 2026-09-04 incident) than an
              intentional removal, so fix refuses the overwrite, prints a
              loud warning, and leaves live hooks unchanged. Intentional
              seed-side removals go through sync-to-seed (the live->seed
              direction) instead. The refusal is hooks-scoped: other
              repairs proceed and the exit code stays 0. Herdr's own hook
              entries are spliced back onto the seed payload rather than
              deleted (herdr installs them itself and owns them), and so is
              this toolkit's retired herdr seed command — it runs herdr's
              script, so it is herdr's wiring too; ``install.py``'s one-time
              migration is what removes it. The group-count guard above
              ignores both kinds entirely.
            * Any key that exists in both but differs in a way that isn't
              one of the above is *flag-and-skip*: printed, not touched.

            Backs up the prior live file to
            ``<path>.bak.YYYYmmdd-HHMMSS`` first; writes atomically
            (``cli_common.atomic_write_text``, defense in depth
            against torn reads). Refuses to run while any Claude Code
            session is active — Claude Code holds settings in memory
            for the session's lifetime and serializes its in-memory state
            on every approval, so a mid-session fix gets silently
            clobbered on the next approval and SessionStart never re-fires
            (the session never restarted). Close your Claude Code
            sessions, then run ``fix``.
    sync-to-seed
            the reverse direction: mirror live settings back into the
            repo seed. For a live-first edit (e.g. testing a
            SessionStart hook fix immediately in
            ``~/.claude/settings.json``) that needs forwarding into git.
            Does NOT cover pi — pi drift is report-only (nothing here
            writes the pi seed either).

            * ``hooks``: wholesale-mirrored live->seed (same rationale as
              fix()'s seed->live direction — hooks aren't live-modified by
              approval flows, so any divergence is genuine drift) **minus**
              herdr-managed entries and this toolkit's retired herdr seed
              command: the repo must never carry either.
            * ``permissions`` / opencode's ``permission.*``: never
              written, only reported — live approvals are often
              profile-specific, so a live-only entry isn't necessarily
              drift to repair.
            * VS Code's ``settings.json`` / ``keybindings.json``: the
              live->repo direction of VS Code drift repair (``push-vscode``
              below is the repo->live direction; ``fix`` covers neither —
              see above). Whole-file text copy, not a JSON round-trip, so
              it can't fail on native JSONC and can't silently reformat
              the user's file.

            No active-session guard needed (unlike ``fix``) — this only
            writes the seed file, never the live files Claude Code/
            opencode hold in memory. Same backup-then-atomic-write pattern
            as ``fix``. Accepts ``--repo-root PATH`` to target a
            worktree instead of the live checkout (the default, resolved
            from this script's own location) — point it at a fresh worktree
            per the repo-first git policy rather than writing directly
            into the main checkout.
    push-vscode
            the repo->live direction for VS Code: push the repo seed's
            ``settings.json`` / ``keybindings.json`` out to the live
            Windows user directory. WSL-only (see ``_vscode_wsl_user_dir``);
            refuses with an explicit error off WSL rather than a silent
            no-op, since this is a single-purpose command, not a multi-file
            "check everything" command like ``sync-to-seed`` where skipping
            VS Code off-WSL is normal.

            For each file with a diff, prints it and asks for confirmation
            (``--yes``/``-y`` to skip the prompt; refuses on non-interactive
            stdin without ``--yes``). Confirmations for both files are
            collected before anything is written. Only once something is
            confirmed does it check whether native Windows VS Code
            (``Code.exe``) is currently running, via ``tasklist.exe`` —
            checked as late as possible, immediately before the write, to
            keep the human-response pause during confirmation out of the
            TOCTOU window. If VS Code is detected, refuses the whole push
            (no partial writes — safe because nothing was written before
            this check). The process check is best-effort (assumes "not
            running" if ``tasklist.exe`` is missing, times out, or errors)
            and backup-protected, not a guarantee: each live file gets a
            timestamped ``.bak`` before being overwritten, same convention
            as ``fix``/``sync-to-seed``. Accepts ``--repo-root PATH``,
            same as ``sync-to-seed``.

Usage
-----
    settings_seed_drift_check.py           # check (default)
    settings_seed_drift_check.py check [--hook]
    settings_seed_drift_check.py fix
    settings_seed_drift_check.py sync-to-seed [--repo-root PATH]
    settings_seed_drift_check.py push-vscode [--repo-root PATH] [--yes]

Exits 0 from ``check`` when there is no drift and no parse failure;
exits nonzero (1) from ``check`` whenever it reported anything — drift or
a parse failure — so ``check && echo CLEAN`` can't print CLEAN over a
drift report. ``check --hook`` is the SessionStart form: same messages,
always exits 0 (parse failures included), because a hook must never fail
the session and Claude Code only keeps a zero-exit hook's stdout as
context. ``fix`` exits 1 when it
refused to run (active sessions) or hit a parse failure, 0 otherwise.
``sync-to-seed`` exits 1 on a parse failure or a ``--repo-root`` that
doesn't exist, 0 otherwise. ``push-vscode`` exits 1 when it refused to run
(off WSL, VS Code detected as running, or confirmation required on
non-interactive stdin without ``--yes``), 0 otherwise (including "nothing
to push").

Flags
  --quiet, -q    suppress non-essential output
  --verbose, -v  emit extra diagnostic messages to stderr
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import cli_common
from settings_seed import (
    describe_agy_hooks_drift,
    describe_vscode_drift,
    json_key_drift,
    opencode_bypass_drift,
    preserve_herdr_entries,
    settings_drift_keys,
    split_hook_entries,
)

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "harness-owned"

HOME = Path.home()
REPO_ROOT = Path(__file__).resolve().parents[1]

# Cosmetic keys — per-machine preferences explicitly allowed to drift
# silently. Anything NOT in this set is reported as drift by default, so a
# future security-relevant key Claude Code ships is caught on the first
# session after the schema change rather than silently ignored. (The prior
# allowlist design silently missed ``skipDangerousModePermissionPrompt``,
# which is security-relevant and shipped today.)
SETTINGS_COSMETIC_KEYS: frozenset[str] = frozenset(
    {
        "theme",
        "model",
        "voice",
        "voiceEnabled",
        "agent",
        "tui",
        "statusLine",
        "agentPushNotifEnabled",
        "effortLevel",
        "enabledPlugins",
        "autoMode",
    }
)
OPENCODE_COSMETIC_KEYS: frozenset[str] = frozenset({"$schema", "agent", "model"})

# pi settings.json: keys pi itself maintains are ignored, never reported as
# drift (pi rewrites them in place). Every other seed key is checked for
# *absence* from the live file — report-only, see pi_settings_drift.
PI_MAINTAINED_KEYS: frozenset[str] = frozenset({"lastChangelogVersion"})

PROFILE_MARKER = HOME / ".local" / "state" / "agent-toolkit" / "profile"


class DriftCheckError(Exception):
    """Raised when drift checking can't proceed (parse failure, not a
    missing file). Missing files are not errors — there is simply nothing
    to compare against."""


# ── drift helpers: imported, not vendored ────────────────────────────
# json_key_drift and opencode_bypass_drift are imported from
# agent-scripts/settings_seed.py (see the import above) — the canonical
# home of install.py's extracted drift layer, replacing the hand-vendored
# copies this hook carried since the install.py:1173-1226 era.
# describe_vscode_drift is delegated to the same way (vscode_drift below is
# now a named alias of it, closing the last reimplemented helper).
# The original reason for vendoring was failure isolation: importing a
# multi-thousand-line installer into a leaf SessionStart hook meant any
# import error there silently no-op'd the hook. That concern does not
# transfer to settings_seed.py: it is small and stdlib-only, importing
# only its cli_common sibling (already this hook's dependency) plus — lazily,
# and only to read the retired-command list — the equally stdlib-only
# harness_spec, so the failure surface of the import is the same directory of
# files that ship together.
#
# Scope note: both the check path and the fix path use the imported bypass
# curation — the fix path strips exactly what check reports for the same
# seed/live pair, so the two cannot drift apart.
# Also deliberately NOT delegated: the strict loaders (_load_json_strict /
# _load_json_pair — loud-fail on parse failure, unlike settings_seed's
# silent-None model, which would disconnect the smoke detector from its
# battery) and settings_drift/opencode_drift's cosmetic-denylist filtering
# and message wording — this module's own policy, not duplication.


def _vscode_wsl_user_dir() -> Path | None:
    """Locate the Windows-side VS Code user directory from WSL.

    Under WSL, VS Code is normally driven from the Windows GUI via the
    Remote-WSL extension, so the real user settings.json lives in the
    Windows user profile, not the WSL filesystem. The profile directory is
    derived from the Windows-side ``code`` shim's own path (inherited onto
    PATH via WSL interop) rather than hardcoding a username.

    Returns:
        The ``.../AppData/Roaming/Code/User`` directory, or None if no
        Windows-side ``code`` CLI is on PATH.
    """
    # Fast path: check PATH directories containing '/mnt/' and 'Code' first
    # to avoid slow full-PATH traversal across dozens of Windows dirs under WSL.
    path_env = os.environ.get("PATH", "")
    code_bin: str | None = None
    for d in path_env.split(":"):
        if "/mnt/" in d and ("VS Code" in d or "Code" in d):
            cand = Path(d) / "code"
            if cand.is_file():
                code_bin = str(cand)
                break
    if not code_bin:
        code_bin = shutil.which("code")
    if not code_bin:
        return None
    parts = Path(code_bin).parts
    if "AppData" not in parts or not code_bin.startswith("/mnt/"):
        return None
    win_user_dir = Path(*parts[: parts.index("AppData")])
    if "Users" not in parts:
        return None
    return win_user_dir / "AppData" / "Roaming" / "Code" / "User"


# ── JSON loading: loud-fail on parse failure, silent on missing file ────────


def _load_json_strict(path: Path) -> dict[str, object]:
    """Read and parse a JSON object from ``path``.

    Raise :class:`DriftCheckError` on a parse failure (the file exists but
    isn't valid JSON — e.g. opencode.jsonc grew a ``//`` comment that
    ``json.loads`` can't read) or on any non-missing read error. Re-raise
    :class:`FileNotFoundError` unchanged so callers can tell "file is
    missing, nothing to compare" apart from "file is present but broken".
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise DriftCheckError(f"cannot read {path}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DriftCheckError(
            f"cannot parse {path} as JSON — {exc}. If this is opencode.jsonc "
            "and has // comments, json.loads can't read JSONC; remove the "
            "comments or install a JSONC parser."
        ) from exc
    if not isinstance(data, dict):
        raise DriftCheckError(
            f"{path} parsed to {type(data).__name__}, expected a JSON object"
        )
    return data


def _load_json_pair(
    seed: Path, live: Path
) -> tuple[dict[str, object], dict[str, object]] | None:
    """Load a (seed, live) JSON pair.

    Return ``None`` if either file is *missing* (there is simply nothing
    to compare against — the caller stays silent). Raise
    :class:`DriftCheckError` if either file is present but unparseable —
    a smoke detector that silently disconnects its own battery on a parse
    failure is the failure mode to avoid here.
    """
    try:
        seed_data = _load_json_strict(seed)
    except FileNotFoundError:
        return None
    try:
        live_data = _load_json_strict(live)
    except FileNotFoundError:
        return None
    return seed_data, live_data


# ── profile resolution, seed paths ───────────────────────────────────────────


def resolve_profile() -> str:
    """Return "work" if this machine is work-provisioned, else "personal"."""
    try:
        return "work" if PROFILE_MARKER.read_text().strip() == "work" else "personal"
    except OSError:
        return "personal"


def settings_seed_path(root: Path | None = None) -> Path:
    """Return the seed settings.json path for this machine's profile,
    under ``root`` (default the ``REPO_ROOT`` module constant — resolved at
    call time, not bound at import, so callers that don't pass ``root``
    still pick up a patched/overridden ``REPO_ROOT``)."""
    name = "settings.work.json" if resolve_profile() == "work" else "settings.json"
    return (root if root is not None else REPO_ROOT) / "claude" / name


def opencode_seed_path(root: Path | None = None) -> Path | None:
    """Return the opencode.jsonc seed path under ``root``, or None on a
    work machine.

    opencode is never installed on a work machine (install.py rejects
    --profile=work --harness=opencode outright), so there's no seed to
    compare against there.
    """
    if resolve_profile() == "work":
        return None
    return (root if root is not None else REPO_ROOT) / "opencode" / "opencode.jsonc"


def vscode_seed_path(name: str, root: Path | None = None) -> Path:
    """Return the seed path for a VS Code file (``settings.json`` or
    ``keybindings.json``) under ``root``.

    No work/personal split like ``settings_seed_path`` — VS Code settings
    aren't profile-specific the way Claude Code's are.
    """
    return (root if root is not None else REPO_ROOT) / "vscode" / name


def agy_hooks_seed_path(root: Path | None = None) -> Path:
    """Return the agy hooks.json seed path under ``root``.

    agy's hook config is a copy-once seed like Claude Code's settings.json —
    herdr's integration installer rewrites the live file, so a symlink would
    make it rewrite a tracked repo file.
    """
    return (root if root is not None else REPO_ROOT) / "agy" / "hooks.json"


def pi_seed_path(root: Path | None = None) -> Path:
    """Return the pi settings.json seed path under ``root``.

    No work/personal split like ``settings_seed_path`` — pi settings are not
    profile-specific the way Claude Code's are.
    """
    return (root if root is not None else REPO_ROOT) / "pi" / "settings.json"


# ── drift detection ──────────────────────────────────────────────────────────


def _flatten_json(data: dict[str, object], prefix: str = "") -> list[str]:
    """Return dotted paths to every scalar / empty-dict leaf of ``data``.

    A non-dict value (scalar or list), or an *empty* dict, is a leaf at its
    own path (``{"retry": {}}`` -> ``["retry"]``); a non-empty dict recurses
    (``{"retry": {"maxRetries": 10}}`` -> ``["retry.maxRetries"]``).
    """
    paths: list[str] = []
    for key, value in data.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict) and value:
            paths.extend(_flatten_json(value, path))
        else:
            paths.append(path)
    return paths


def _nested_has(live: dict[str, object], path: str) -> bool:
    """Return True if every dotted segment of ``path`` is present as a key
    in ``live``. A scalar where a dict is needed stops the walk (False).

    Presence is by path, not value — a present key with a different value
    still counts as present (so it is never reported as missing/removable).
    """
    node: object = live
    for segment in path.split("."):
        if not isinstance(node, dict) or segment not in node:
            return False
        node = node[segment]
    return True


def _non_cosmetic_drift(
    seed: dict[str, object], live: dict[str, object], cosmetics: frozenset[str]
) -> list[str]:
    """Return non-cosmetic top-level keys whose values differ between
    seed and live. Everything in ``cosmetics`` is silently permitted to
    drift; everything else is reported. The key-diff itself is the shared
    ``json_key_drift`` (already sorted), not a local re-derivation."""
    return [k for k in json_key_drift(seed, live) if k not in cosmetics]


def _strip_settings(data: dict[str, object]) -> dict[str, object]:
    """Drop herdr's hook entries, expanding ``~`` against this run's HOME."""
    return split_hook_entries(data, layout="settings", home=HOME)[0]


def settings_drift(seed: Path, live: Path) -> list[str]:
    """Return the non-cosmetic settings.json keys that diverged, or [] if
    either file is missing. Raise on a parse failure.

    Claude's ``permissions.allow``/``deny``/``ask`` rule lists compare
    unordered (``settings_seed.settings_drift_keys``), so the order ``fix``
    itself appends rules in never reads as drift.
    """
    pair = _load_json_pair(seed, live)
    if pair is None:
        return []
    seed_data, live_data = pair
    stripped_seed = _strip_settings(seed_data)
    stripped_live = _strip_settings(live_data)
    return [
        k
        for k in settings_drift_keys(stripped_seed, stripped_live)
        if k not in SETTINGS_COSMETIC_KEYS
    ]


def opencode_drift(seed: Path, live: Path) -> str:
    """Return a drift description for opencode.jsonc non-cosmetic keys, or "".

    A SECURITY bypass (a curated pattern allowed live but absent from
    seed) outranks a plain permission-key diff and is returned verbatim
    with the ``SECURITY:`` prefix, matching install.describe_opencode_drift.
    Raise on a parse failure.
    """
    pair = _load_json_pair(seed, live)
    if pair is None:
        return ""
    bypasses = opencode_bypass_drift(*pair)
    if bypasses:
        return (
            f"SECURITY: {', '.join(bypasses)} still allowed in your live "
            "opencode.jsonc (allowlist bypass) — run "
            "`python3 ~/.agent-toolkit/scripts/settings_seed_drift_check.py fix` to repair"
        )
    drifted = _non_cosmetic_drift(*pair, OPENCODE_COSMETIC_KEYS)
    return ", ".join(drifted)


def pi_settings_drift(seed: Path, live: Path) -> list[str]:
    """Return the dotted-path pi seed keys (such as ``retry.maxRetries``)
    missing from the live file, or [] if either file is missing. Raise on a
    parse failure.

    Report-only: pi-maintained keys (``PI_MAINTAINED_KEYS``) are ignored,
    and extra or differing live keys are never reported — only seed keys
    *absent* from live are named.
    """
    pair = _load_json_pair(seed, live)
    if pair is None:
        return []
    seed_data, live_data = pair
    return sorted(
        path
        for path in _flatten_json(seed_data)
        if path not in PI_MAINTAINED_KEYS and not _nested_has(live_data, path)
    )


def vscode_drift(seed: Path, live: Path) -> str:
    """Describe how a live VS Code settings.json/keybindings.json diverged
    from its seed, or "" if there's nothing to compare or nothing drifted.

    Delegates to settings_seed's ``describe_vscode_drift`` — the canonical
    home of the text-equality-first, parse-to-enrich logic this module used
    to reimplement by hand (see the "imported, not vendored" note above).
    Never raises — there is no loud-fail path for VS Code drift (see module
    docstring). Kept as a named wrapper because the tests and this module's
    callers reference it directly.
    """
    return describe_vscode_drift(seed, live)


def _print_loud(msg: str) -> None:
    """Print to both stdout and stderr so the message survives both the
    SessionStart hook's ``2>/dev/null`` (which only suppresses stderr) and
    manual piping of stdout elsewhere."""
    print(msg)
    print(msg, file=sys.stderr)


def cmd_check(quiet: bool = False, hook: bool = False) -> int:
    """Print a one-liner per drifted file; silent when nothing drifted.

    Return 1 when anything was reported (drift or a parse failure), 0
    otherwise — except with ``hook=True``, which always returns 0: a
    SessionStart hook must never fail the session, and Claude Code only
    keeps a zero-exit hook's stdout as context.
    """
    messages: list[str] = []

    settings_live = HOME / ".claude" / "settings.json"
    settings_seed = settings_seed_path()
    try:
        drifted = settings_drift(settings_seed, settings_live)
    except DriftCheckError as exc:
        messages.append(
            f"[settings_seed_drift_check] cannot check settings drift: {exc}"
        )
    else:
        if drifted:
            messages.append(
                f"settings.json drifted from seed ({settings_seed.name}) on: "
                f"{', '.join(drifted)} — "
                "run `python3 ~/.agent-toolkit/scripts/settings_seed_drift_check.py fix`"
            )

    oc_seed = opencode_seed_path()
    if oc_seed is not None:
        oc_live = HOME / ".config" / "opencode" / "opencode.jsonc"
        try:
            oc_drifted = opencode_drift(oc_seed, oc_live)
        except DriftCheckError as exc:
            messages.append(
                f"[settings_seed_drift_check] cannot check opencode drift: {exc}"
            )
        else:
            if oc_drifted.startswith("SECURITY:"):
                messages.append(oc_drifted)
            elif oc_drifted:
                messages.append(
                    f"opencode.jsonc drifted from seed on: {oc_drifted} — "
                    "run `python3 ~/.agent-toolkit/scripts/settings_seed_drift_check.py fix`"
                )

    pi_seed = pi_seed_path()
    pi_live = HOME / ".pi" / "agent" / "settings.json"
    try:
        pi_drifted = pi_settings_drift(pi_seed, pi_live)
    except DriftCheckError as exc:
        messages.append(
            f"[settings_seed_drift_check] cannot check pi settings drift: {exc}"
        )
    else:
        if pi_drifted:
            messages.append(
                f"pi settings drifted from seed (pi/settings.json) on: "
                f"{', '.join(pi_drifted)} — missing from ~/.pi/agent/settings.json"
            )

    agy_drift = describe_agy_hooks_drift(
        agy_hooks_seed_path(), HOME / ".gemini" / "config" / "hooks.json", home=HOME
    )
    if agy_drift:
        messages.append(
            f"agy hooks.json drifted from seed ({agy_hooks_seed_path().name}) on: "
            f"{agy_drift} — re-run install.py with --reseed to refresh the "
            "toolkit's blocks (herdr's own block is left alone; refresh it with "
            "`herdr integration install antigravity-cli`)"
        )

    vscode_user_dir = _vscode_wsl_user_dir()
    if vscode_user_dir is not None:
        for name in ("settings.json", "keybindings.json"):
            seed = vscode_seed_path(name)
            live = vscode_user_dir / name
            drift = vscode_drift(seed, live)
            if drift:
                messages.append(
                    f"{name} (VS Code) drifted from seed ({seed.name}): {drift} — "
                    "run `python3 ~/.agent-toolkit/scripts/settings_seed_drift_check.py "
                    "push-vscode` to push the repo's version to Windows, or "
                    "`sync-to-seed` to pull the Windows version into the repo, "
                    "depending on which side has the change you want to keep"
                )

    if messages:
        cli_common.qprint("\n".join(messages), quiet=quiet)
    return 0 if hook else int(bool(messages))


# ── fix ───────────────────────────────────────────────────────────────────────


def _merge_permissions_additive(
    seed_perm: dict[str, object], live_perm: dict[str, object]
) -> tuple[dict[str, object], list[str], list[str]]:
    """Additively merge seed permissions into live.

    Return ``(new_perm, applied, skipped)`` where ``applied`` lists the
    changes that will be written and ``skipped`` lists the differing keys
    that were intentionally left untouched (flag-and-skip).

    * ``allow``: union — append seed entries not in live; never remove.
    * ``deny`` / ``ask``: union — append seed entries not in live; never
      remove live entries. Adding a deny or ask can only add a block or a
      prompt, so this is safe to apply unattended. (It replaced a "restore
      only when live is a weakened subset" rule, which missed a same-count
      replacement such as a stale deny on an old script path.)
    * Other ``permissions`` sub-keys: append from seed if missing in live;
      flag-and-skip if present in both but differ.
    """
    new: dict[str, object] = dict(live_perm)
    applied: list[str] = []
    skipped: list[str] = []

    # allow: additive union
    seed_allow = seed_perm.get("allow", [])
    live_allow = new.get("allow", [])
    if isinstance(seed_allow, list) and isinstance(live_allow, list):
        missing = [e for e in seed_allow if e not in live_allow]
        if missing:
            new["allow"] = list(live_allow) + missing
            applied.append(
                "permissions.allow +[" + ", ".join(repr(e) for e in missing) + "]"
            )
    elif "allow" in seed_perm and seed_perm.get("allow") != live_allow:
        skipped.append("permissions.allow differs — leaving live")

    # deny, ask: additive union (can only add blocks / prompts)
    for sub in ("deny", "ask"):
        seed_v = seed_perm.get(sub, [])
        live_v = new.get(sub, [])
        if not isinstance(seed_v, list) or not isinstance(live_v, list):
            if sub in seed_perm and seed_perm.get(sub) != live_v:
                skipped.append(f"permissions.{sub} differs — leaving live")
            continue
        missing = [e for e in seed_v if e not in live_v]
        if missing:
            new[sub] = list(live_v) + missing
            applied.append(
                f"permissions.{sub} +[" + ", ".join(repr(e) for e in missing) + "]"
            )

    # other permission sub-keys
    for key, value in seed_perm.items():
        if key in ("allow", "deny", "ask"):
            continue
        if key not in new:
            new[key] = value
            applied.append(f"permissions.{key} added from seed")
        elif new.get(key) != value:
            skipped.append(f"permissions.{key} differs — leaving live")

    return new, applied, skipped


def _sessionstart_group_counts(config: dict[str, object]) -> dict[object, int] | None:
    """Count SessionStart hook groups per matcher value in a settings
    document. Missing/null matcher (and a non-dict group) counts under
    ``None``.

    # vendored, keep in sync with seed_hook_subset_guard's
    # _sessionstart_matcher_counts — same loss semantics, different
    # direction: the guard compares HEAD vs staged at commit time; this
    # compares seed vs live at fix time. Vendored rather than imported for
    # the same leaf-hook reason as the install.py block above: this module
    # is a SessionStart hook that must not gain import dependencies that
    # can silently no-op it.
    #
    # Callers strip herdr-managed entries (and this toolkit's retired herdr
    # command) from both sides before counting: herdr installs its own group
    # into the live file, and counting it here would read a healthy live file
    # as "the seed lost a group" and block the repair. The commit-time guard
    # deliberately still counts raw seed groups — a herdr group must never be
    # committed into the seed in the first place.

    Return ``None`` when the structure isn't countable (``hooks`` or
    ``SessionStart`` missing or of the wrong type) — the caller treats
    that as "no group evidence either way".
    """
    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        return None
    groups = hooks.get("SessionStart", [])
    if not isinstance(groups, list):
        return None
    counts: dict[object, int] = {}
    for group in groups:
        matcher = group.get("matcher") if isinstance(group, dict) else None
        key = matcher if matcher is None else str(matcher)
        counts[key] = counts.get(key, 0) + 1
    return counts


def _hooks_weakened_seed(seed: dict[str, object], live: dict[str, object]) -> list[str]:
    """Return descriptions of SessionStart hook groups the seed is missing
    that live has (``[]`` when none — the seed is not weakened).

    A seed whose ``hooks``/``SessionStart`` is malformed counts as zero
    groups: corruption can take structural as well as content form, and a
    wholesale overwrite would wipe live's valid groups either way. The
    check is a multiset comparison, not a set subset, so a seed that also
    *added* a group still refuses when it lost another (mixed divergence).
    Contents inside a group are deliberately not compared — same boundary
    as seed_hook_subset_guard (wrapper-collapse refactors are an approved
    shape).
    """
    seed_counts = _sessionstart_group_counts(_strip_settings(seed)) or {}
    live_counts = _sessionstart_group_counts(_strip_settings(live))
    if not live_counts:
        return []
    lost = []
    for matcher in sorted(live_counts, key=lambda m: (m is not None, str(m))):
        have = seed_counts.get(matcher, 0)
        want = live_counts[matcher]
        if have < want:
            name = "(no matcher)" if matcher is None else f"matcher {matcher!r}"
            lost.append(f"{name}: seed has {have}, live has {want}")
    return lost


def _hooks_fix(
    seed: dict[str, object], live: dict[str, object]
) -> tuple[object | None, str]:
    """Decide the wholesale-overwrite action for ``hooks``.

    Return ``(new_value, description)``; ``None`` means no change is needed.

    hooks are wholesale (not additive) because they are not live-modified by
    approval flows — any divergence is genuine drift — but herdr's own entries
    are carried over from live (herdr owns that wiring; it is never copied into
    the repo seed, which is the sync-to-seed direction).

    The seed-corruption guard is separate — see :func:`_hooks_weakened_seed`
    and ``_fix_settings_file``.
    """
    payload = preserve_herdr_entries(
        json.dumps({k: v for k, v in seed.items() if k == "hooks"}),
        json.dumps(live),
        layout="settings",
        home=HOME,
    )
    new_hooks = json.loads(payload).get("hooks") if payload is not None else None
    if new_hooks == live.get("hooks"):
        return None, ""
    if not new_hooks:
        return {}, "hooks dropped (seed and live have none)"
    return new_hooks, "hooks overwritten from seed (herdr's own entries kept)"


def _hooks_reverse_sync(
    live: dict[str, object], seed: dict[str, object]
) -> tuple[object | None, str]:
    """Decide the wholesale live -> seed action for hooks (sync-to-seed's
    counterpart to :func:`_hooks_fix`).

    Not a swapped call to ``_hooks_fix`` any more: the two directions differ in
    what they do with a third-party tool's entries. seed->live *preserves* live's
    herdr entries; live->seed must not copy them into the repo at all, so this
    direction strips herdr-managed entries (and this toolkit's retired herdr
    command) from the live payload and mirrors only what remains.
    """
    stripped_live = _strip_settings(live)
    if stripped_live.get("hooks") == _strip_settings(seed).get("hooks"):
        return None, ""
    new_value = stripped_live.get("hooks")
    if new_value is None:
        return {}, "hooks dropped from seed (live has none)"
    return new_value, "hooks mirrored from live (herdr's own entries excluded)"


def _settings_permissions_live_only(
    seed_perm: dict[str, object], live_perm: dict[str, object]
) -> list[str]:
    """Return description fragments like "allow +[...]" for permissions
    sub-keys (allow/deny/ask) present live but not in seed. These are
    plain string lists (patterns), so presence is the only signal — there
    is no per-entry value to diverge. Report-only — never used to write
    anything."""
    fragments = []
    for sub in ("allow", "deny", "ask"):
        seed_v = seed_perm.get(sub, [])
        live_v = live_perm.get(sub, [])
        if not isinstance(seed_v, list) or not isinstance(live_v, list):
            continue
        missing = [e for e in live_v if e not in seed_v]
        if missing:
            fragments.append(f"{sub} +{missing!r}")
    return fragments


def _opencode_permission_live_only(
    seed_perm: dict[str, object], live_perm: dict[str, object]
) -> list[str]:
    """Same idea for opencode's ``permission.bash`` and
    ``permission.external_directory`` — both dicts of pattern/path ->
    verdict. Unlike settings.json's lists, a shared key can carry a
    *different* verdict live vs seed (e.g. "ask" -> "allow"), which is
    real drift even though the key exists in both — so both presence and
    value mismatches are reported."""
    fragments = []
    for sub in ("bash", "external_directory"):
        seed_d = seed_perm.get(sub, {})
        live_d = live_perm.get(sub, {})
        if not isinstance(seed_d, dict) or not isinstance(live_d, dict):
            continue
        parts = []
        missing = [k for k in live_d if k not in seed_d]
        if missing:
            parts.append(f"+{missing!r}")
        differing = [k for k in live_d if k in seed_d and live_d[k] != seed_d[k]]
        if differing:
            detail = ", ".join(
                f"{k!r} live={live_d[k]!r} seed={seed_d[k]!r}" for k in differing
            )
            parts.append(f"differs[{detail}]")
        if parts:
            fragments.append(f"{sub} " + " ".join(parts))
    return fragments


def _possibly_overlap(p: str, q: str) -> bool:
    """Conservative "can one command match both?" check for ``*``-globs.

    Two prefix globs (``literal*`` or exact) can match a shared command
    when their literal prefixes are prefix-compatible. Any pattern with a
    mid-pattern wildcard (or ``?``) falls back to ``True`` — never claim
    non-overlap that cannot be proven, since a false "no overlap" would
    place an ask that a live allow silently defeats.
    """

    def literal(pattern: str) -> str | None:
        if "?" in pattern:
            return None
        if pattern.endswith("*") and "*" in pattern[:-1]:
            return None
        return pattern.removesuffix("*")

    plit, qlit = literal(p), literal(q)
    if plit is None or qlit is None:
        return True
    return plit.startswith(qlit) or qlit.startswith(plit)


def _merge_opencode_permission(
    seed_perm: dict[str, object], live_perm: dict[str, object]
) -> tuple[dict[str, object], list[str], list[str]]:
    """Additively merge seed ``permission`` into live for opencode.jsonc.

    The args are the ``permission`` sub-dicts (NOT whole top-level
    configs), so ``bash`` is read directly from the sub-dict rather than
    via a whole-config lookup like settings_seed's private
    ``_bash_permissions`` helper (which expects a top-level config and
    looks up ``config["permission"]["bash"]``).

    * ``permission.bash``: union — add seed patterns not in live, placed
      for last-match-wins (a seed catch-all first only when live has none;
      a live "*" keeps its owner's position — a trailing backstop must not
      be hoisted; a new allow right after the "*"; a new ask just before
      the first live deny; a new deny last); differing verdicts on shared
      patterns are flag-and-skip; seed allows *and asks* are skipped under
      a live deny catch-all (both would loosen the lockdown), as are asks
      an overlapping live allow after the first deny would shadow (last
      match wins — the ask would be inert); curated bypass patterns
      allowed live but absent from the seed are filtered out before those
      placement decisions (security regression takes priority over
      preserving live-only entries).
    * ``permission.external_directory``: union of path keys (append seed
      paths not in live; differing verdicts flag-and-skip).
    * Other ``permission`` sub-keys: append from seed if missing;
      flag-and-skip if both but differ.
    """
    new: dict[str, object] = dict(live_perm)
    applied: list[str] = []
    skipped: list[str] = []

    # bash patterns: additive union + bypass removal + flag-and-skip differing
    # No `{}` default: when neither side has a bash dict there is nothing to
    # merge, so a malformed live `bash` is left alone. Seed rules stay
    # authoritative when the seed does have a bash dict.
    seed_bash = seed_perm.get("bash")
    live_bash = new.get("bash")
    if isinstance(seed_bash, dict) or isinstance(live_bash, dict):
        seed_bash_d = seed_bash if isinstance(seed_bash, dict) else {}
        live_bash_d = live_bash if isinstance(live_bash, dict) else {}
        # Strip exactly what the check path reports for this same pair.
        # Filter `live_pairs` (never `live_bash_d`: `new` is a shallow copy,
        # so mutating it would suppress the write-back at the end) and do
        # it before star_pos/first_deny are computed from those indices,
        # or a removed entry before "*" would shift them and let a new
        # allow override a live deny.
        stripped = opencode_bypass_drift(
            {"permission": seed_perm}, {"permission": live_perm}
        )
        for pat in stripped:
            applied.append(f"permission.bash -[{pat!r}] (allowlist bypass removed)")
        # Last match wins in opencode, so placement decides the verdict:
        # - the "*" catch-all goes first (anywhere later it shadows rules);
        # - a new allow goes right after it, before every other live key, so
        #   it can never override a live ask or deny;
        # - a new ask goes just before the first live deny (or last when live
        #   has none), so it overrides live allows but never weakens a deny;
        # - a new deny goes last.
        added: dict[str, dict[str, object]] = {"allow": {}, "ask": {}, "deny": {}}
        added_catch_all: dict[str, object] = {}
        live_denies_all = live_bash_d.get("*") == "deny"
        live_pairs = [
            (pat, verdict)
            for pat, verdict in live_bash_d.items()
            if pat not in stripped
        ]
        star_pos = next((i for i, (p, _) in enumerate(live_pairs) if p == "*"), None)
        # A new ask is inserted just before the first live deny so it can
        # never weaken one — but a live *allow* positioned after that point
        # still decides under last-match-wins, leaving the added ask inert.
        # Skip asks only when such an allow can actually match the same
        # command (conservative prefix-glob overlap); an unrelated allow
        # must not suppress the repair. (A live "*": "deny" implies
        # live_denies_all, which already skips asks, so a deny found here
        # is a real anchor.)
        first_deny = next(
            (i for i, (p, v) in enumerate(live_pairs) if v == "deny" and p != "*"),
            None,
        )
        for pat, verdict in seed_bash_d.items():
            if pat not in live_bash_d:
                if pat == "*":
                    added_catch_all[pat] = verdict
                elif verdict == "deny":
                    added["deny"][pat] = verdict
                elif live_denies_all:
                    # A live "*": "deny" is a deliberate lockdown; a seed
                    # allow or ask placed after it would loosen it under
                    # last-match-wins. Report, never add.
                    skipped.append(
                        f"permission.bash +[{pat!r}] skipped — live catch-all is deny"
                    )
                    continue
                elif (
                    verdict != "allow"
                    and first_deny is not None
                    and any(
                        v == "allow" and _possibly_overlap(pat, p)
                        for p, v in live_pairs[first_deny:]
                    )
                ):
                    skipped.append(
                        f"permission.bash +[{pat!r}] skipped — a live allow after "
                        "the first live deny would shadow it (last match wins)"
                    )
                    continue
                else:
                    tier = "allow" if verdict == "allow" else "ask"
                    added[tier][pat] = verdict
                applied.append(f"permission.bash +[{pat!r}]")
            elif live_bash_d.get(pat) != verdict:
                skipped.append(
                    f"permission.bash[{pat!r}] verdict differs "
                    f"(live={live_bash_d.get(pat)!r}, seed={verdict!r}) — leaving live"
                )
        # Assemble while preserving live order: a live "*" keeps the
        # position its owner chose (a trailing deny backstop must not be
        # hoisted — reordering live rules alone flips verdicts). Seed
        # catch-all first only when live has none; added allows right
        # after the "*"; added asks before the first live deny; added
        # denies last.
        merged_pairs: list[tuple[str, object]] = list(added_catch_all.items())
        if star_pos is not None:
            merged_pairs.extend(live_pairs[: star_pos + 1])
        merged_pairs.extend(added["allow"].items())
        asks_placed = False
        for i, (pat, verdict) in enumerate(live_pairs):
            if star_pos is not None and i <= star_pos:
                continue  # already appended, before the added allows
            if not asks_placed and verdict == "deny" and pat != "*":
                merged_pairs.extend(added["ask"].items())
                asks_placed = True
            merged_pairs.append((pat, verdict))
        if not asks_placed:
            merged_pairs.extend(added["ask"].items())
        merged_pairs.extend(added["deny"].items())
        merged_bash: dict[str, object] = dict(merged_pairs)
        # Write back only when the merge produced an actual change. A live
        # non-dict `bash` normalises to `{}` on both sides, so an unrelated
        # non-bash repair neither materialises `bash: {}` nor clobbers a
        # live shorthand verdict with an empty map.
        if merged_bash != live_bash_d:
            new["bash"] = merged_bash

    # external_directory: additive union of path keys
    for sub in ("external_directory",):
        seed_sub = seed_perm.get(sub)
        live_sub = new.get(sub)
        if isinstance(seed_sub, dict) and isinstance(live_sub, dict):
            merged: dict[str, object] = dict(live_sub)
            for key, verdict in seed_sub.items():
                if key not in merged:
                    merged[key] = verdict
                    applied.append(f"permission.{sub} +[{key!r}]")
                elif merged.get(key) != verdict:
                    skipped.append(
                        f"permission.{sub}[{key!r}] verdict differs "
                        f"(live={merged.get(key)!r}, seed={verdict!r}) — leaving live"
                    )
            if merged != live_sub:
                new[sub] = merged
        elif isinstance(seed_sub, dict) and sub not in new:
            merged = dict(seed_sub)
            new[sub] = merged
            applied.append(f"permission.{sub} added from seed")

    # other permission sub-keys
    for key, value in seed_perm.items():
        if key in ("bash", "external_directory"):
            continue
        if key not in new:
            new[key] = value
            applied.append(f"permission.{key} added from seed")
        elif new.get(key) != value:
            skipped.append(f"permission.{key} differs — leaving live")

    return new, applied, skipped


def _fix_settings_file(live_path: Path, seed_path: Path, quiet: bool = False) -> int:
    """Additively fix settings.json drift. Return 0 on success or
    no-action, 1 on parse failure."""
    try:
        live = _load_json_strict(live_path)
    except FileNotFoundError:
        return 0  # no live file → nothing to fix
    except DriftCheckError as exc:
        _print_loud(f"[settings_seed_drift_check] cannot fix {live_path}: {exc}")
        return 1
    try:
        seed = _load_json_strict(seed_path)
    except FileNotFoundError:
        return 0  # no seed → can't fix
    except DriftCheckError as exc:
        _print_loud(
            f"[settings_seed_drift_check] cannot fix — seed {seed_path} unparseable: {exc}"
        )
        return 1

    applied: list[str] = []
    skipped: list[str] = []

    # permissions: additive
    if "permissions" in seed and isinstance(seed["permissions"], dict):
        live_perm = live.get("permissions", {})
        if not isinstance(live_perm, dict):
            skipped.append("permissions: live value not an object — skipping")
        else:
            new_perm, ap, sk = _merge_permissions_additive(
                seed["permissions"], live_perm
            )
            applied.extend(ap)
            skipped.extend(sk)
            if new_perm != live_perm:
                live["permissions"] = new_perm

    # hooks: wholesale from seed — except when the seed itself looks
    # corrupted. A seed missing SessionStart groups the live file has is
    # more plausibly a lossy rewrite of the seed than an intentional
    # removal (whose channel is sync-to-seed, live->seed), and fix must
    # not propagate the loss into live — the 2026-09-04 22:23:17 incident
    # did exactly that. The refusal is hooks-scoped: other repairs below
    # proceed, and exit stays 0 (the printed warning is the signal; the
    # residual hooks drift keeps `check` alarming until a human resolves
    # the seed).
    lost_groups = _hooks_weakened_seed(seed, live)
    if lost_groups:
        _print_loud(
            f"settings_seed_drift_check: REFUSING to overwrite live hooks in "
            f"{live_path}: the seed ({seed_path}) is missing SessionStart hook "
            f"group(s) the live file has ({'; '.join(lost_groups)}).\n"
            "  The seed looks corrupted (a lossy rewrite may have propagated it). "
            "Repair the seed (git restore it in this repo), or — if "
            "live's extra group(s) are intentional — run `sync-to-seed` to "
            "forward them into the seed. Live hooks left unchanged."
        )
    else:
        new_hooks, hook_desc = _hooks_fix(seed, live)
        if new_hooks is not None:
            if new_hooks == {}:
                live.pop("hooks", None)
            else:
                live["hooks"] = new_hooks  # type: ignore[assignment]
            applied.append(hook_desc)

    # Other non-cosmetic top-level keys are NOT auto-fixed — only
    # permissions and hooks are critical-and-repairable. Anything else
    # (an unknown future security key) is reported by `check` but left
    # alone by `fix`; a human decides whether to add it to the seed or
    # silence it in cosmetics.

    if not applied:
        cli_common.qprint(
            f"settings_seed_drift_check: {live_path.name} — no auto-repairable drift.",
            quiet=quiet,
        )
        for s in skipped:
            cli_common.qprint(f"  skipped: {s}", quiet=quiet)
        return 0

    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    backup = live_path.with_suffix(live_path.suffix + f".bak.{stamp}")
    shutil.copy2(live_path, backup)
    cli_common.atomic_write_text(
        live_path, json.dumps(live, indent=2) + "\n", mode=0o600
    )
    cli_common.qprint(
        f"settings_seed_drift_check: repaired {live_path} "
        f"(applied: {', '.join(applied)}) — backup at {backup}",
        quiet=quiet,
    )
    for s in skipped:
        cli_common.qprint(f"  skipped: {s}", quiet=quiet)
    return 0


def _fix_opencode_file(live_path: Path, seed_path: Path, quiet: bool = False) -> int:
    """Additively fix opencode.jsonc drift. Return 0 on success or
    no-action, 1 on parse failure."""
    try:
        live = _load_json_strict(live_path)
    except FileNotFoundError:
        return 0
    except DriftCheckError as exc:
        _print_loud(f"[settings_seed_drift_check] cannot fix {live_path}: {exc}")
        return 1
    try:
        seed = _load_json_strict(seed_path)
    except FileNotFoundError:
        return 0
    except DriftCheckError as exc:
        _print_loud(
            f"[settings_seed_drift_check] cannot fix — seed {seed_path} unparseable: {exc}"
        )
        return 1

    applied: list[str] = []
    skipped: list[str] = []

    seed_perm = seed.get("permission")
    live_perm = live.get("permission", {})
    # Enter the merge when either side has a permission object: a seed
    # without one can still have a reported live bypass that fix must strip.
    # Keep the skip message for the case the seed actually declares.
    if isinstance(live_perm, dict):
        new_perm, ap, sk = _merge_opencode_permission(
            seed_perm if isinstance(seed_perm, dict) else {}, live_perm
        )
        applied.extend(ap)
        skipped.extend(sk)
        if new_perm != live_perm:
            live["permission"] = new_perm
    elif isinstance(seed_perm, dict):
        skipped.append("permission: live value not an object — skipping")

    if not applied:
        cli_common.qprint(
            f"settings_seed_drift_check: {live_path.name} — no auto-repairable drift.",
            quiet=quiet,
        )
        for s in skipped:
            cli_common.qprint(f"  skipped: {s}", quiet=quiet)
        return 0

    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    backup = live_path.with_suffix(live_path.suffix + f".bak.{stamp}")
    shutil.copy2(live_path, backup)
    cli_common.atomic_write_text(
        live_path, json.dumps(live, indent=2) + "\n", mode=0o600
    )
    cli_common.qprint(
        f"settings_seed_drift_check: repaired {live_path} "
        f"(applied: {', '.join(applied)}) — backup at {backup}",
        quiet=quiet,
    )
    for s in skipped:
        cli_common.qprint(f"  skipped: {s}", quiet=quiet)
    return 0


# ── sync-to-seed: reverse direction (live -> seed) ─────────────────────────


def _sync_settings_to_seed(
    live_path: Path, seed_path: Path, quiet: bool = False
) -> int:
    """Mirror live settings.json back into the seed. Return 0 on success
    or no-action, 1 on parse failure.

    hooks are wholesale-mirrored live->seed (they're not live-modified by
    approval flows, so any divergence is genuine drift, same rationale as
    fix()'s seed->live direction). permissions are never written here —
    live approvals are often profile-specific — only reported.
    """
    try:
        live = _load_json_strict(live_path)
    except FileNotFoundError:
        return 0  # no live file → nothing to sync
    except DriftCheckError as exc:
        _print_loud(f"[settings_seed_drift_check] cannot sync {live_path}: {exc}")
        return 1
    try:
        seed = _load_json_strict(seed_path)
    except FileNotFoundError:
        return 0  # no seed → silent no-op
    except DriftCheckError as exc:
        _print_loud(
            f"[settings_seed_drift_check] cannot sync — seed {seed_path} unparseable: {exc}"
        )
        return 1

    new_hooks, hook_desc = _hooks_reverse_sync(live, seed)

    report_lines: list[str] = []
    live_perm = live.get("permissions", {})
    seed_perm = seed.get("permissions", {})
    if isinstance(live_perm, dict) and isinstance(seed_perm, dict):
        fragments = _settings_permissions_live_only(seed_perm, live_perm)
        if fragments:
            report_lines.append(
                f"settings.json permissions live-only (not synced): {', '.join(fragments)}"
            )

    if new_hooks is not None:
        if new_hooks == {}:
            seed.pop("hooks", None)
        else:
            seed["hooks"] = new_hooks  # type: ignore[assignment]
        stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
        backup = seed_path.with_suffix(seed_path.suffix + f".bak.{stamp}")
        shutil.copy2(seed_path, backup)
        cli_common.atomic_write_text(
            seed_path,
            json.dumps(seed, indent=2, ensure_ascii=False) + "\n",
            mode=0o600,
        )
        cli_common.qprint(
            f"settings_seed_drift_check: synced {seed_path} "
            f"({hook_desc}) — backup at {backup}",
            quiet=quiet,
        )

    for line in report_lines:
        cli_common.qprint(line, quiet=quiet)
    return 0


def _sync_opencode_to_seed(
    live_path: Path, seed_path: Path, quiet: bool = False
) -> int:
    """Mirror live opencode.jsonc permission drift back into the seed as a
    report only — there is no hooks-equivalent key in opencode.jsonc, so
    nothing is ever wholesale-written for this file. Return 0 on success,
    1 on parse failure."""
    try:
        live = _load_json_strict(live_path)
    except FileNotFoundError:
        return 0
    except DriftCheckError as exc:
        _print_loud(f"[settings_seed_drift_check] cannot sync {live_path}: {exc}")
        return 1
    try:
        seed = _load_json_strict(seed_path)
    except FileNotFoundError:
        return 0
    except DriftCheckError as exc:
        _print_loud(
            f"[settings_seed_drift_check] cannot sync — seed {seed_path} unparseable: {exc}"
        )
        return 1

    live_perm = live.get("permission", {})
    seed_perm = seed.get("permission", {})
    if isinstance(live_perm, dict) and isinstance(seed_perm, dict):
        fragments = _opencode_permission_live_only(seed_perm, live_perm)
        if fragments:
            cli_common.qprint(
                f"opencode.jsonc permission live-only (not synced): {', '.join(fragments)}",
                quiet=quiet,
            )
    return 0


def _sync_vscode_to_seed(live_path: Path, seed_path: Path, quiet: bool = False) -> int:
    """Mirror a live VS Code settings.json/keybindings.json file back into
    its seed. Return 0 always — there's no active-session guard needed
    (this only writes the seed) and no parse-failure path to fail on,
    since this never parses JSON.

    Whole-file copy of the raw text through ``cli_common.atomic_write_text``,
    never a JSON round-trip: VS Code's live files are legal JSONC (comments,
    trailing commas) that a parse-and-reserialize round-trip would break on,
    or silently reformat even when it didn't break.
    """
    if not live_path.is_file():
        return 0  # nothing live to sync
    live_text = live_path.read_text(encoding="utf-8")
    try:
        seed_text: str | None = seed_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        seed_text = None
    if seed_text == live_text:
        return 0

    backup_msg = ""
    if seed_path.is_file():
        stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
        backup = seed_path.with_suffix(seed_path.suffix + f".bak.{stamp}")
        shutil.copy2(seed_path, backup)
        backup_msg = f" — backup at {backup}"
    cli_common.atomic_write_text(seed_path, live_text, mode=0o600)
    cli_common.qprint(
        f"settings_seed_drift_check: synced {seed_path} (from {live_path}){backup_msg}",
        quiet=quiet,
    )
    return 0


# ── push-vscode: repo -> live (guarded) ──────────────────────────────────────


def _vscode_process_running() -> bool | None:
    """Best-effort check whether native Windows VS Code (``Code.exe``) is
    currently running, via ``tasklist.exe`` from WSL.

    Matches the image name directly with a word-boundary regex, not a
    substring of the "no tasks found" message — that informational string
    is localized per-language on Windows, so substring matching on it
    would be unreliable across locales.

    Returns ``True`` if confirmed running, ``False`` if confirmed not
    running, or ``None`` if ``tasklist.exe`` isn't found, the call times
    out, or it errors — undetermined is distinct from confirmed-not-running
    so callers can decide how to treat "couldn't check" for themselves.
    """
    try:
        result = subprocess.run(
            ["tasklist.exe", "/FI", "IMAGENAME eq Code.exe"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return bool(re.search(r"\bCode\.exe\b", result.stdout, re.IGNORECASE))


def _push_vscode_to_live(seed_path: Path, live_path: Path) -> tuple[bool, str] | None:
    """Pure diff-and-plan logic for pushing one VS Code file from the repo
    seed to the live Windows path. No process check, no prompt, no write —
    those live in :func:`cmd_push_vscode`, so the same confirm-then-check-
    then-write sequence covers both files exactly once.

    ``seed_path`` must exist (it's this repo's own seed). A missing
    ``live_path`` is treated as empty content — meaning this push will
    create the file.

    Return ``None`` if ``seed_path`` and ``live_path`` already have
    identical content (nothing to do for this file). Python's
    ``Path.read_text()`` universal-newline translation already normalizes a
    Windows-saved CRLF to LF on read, so this equality check isn't
    dominated by line-ending noise. Otherwise return ``(live_exists,
    diff)``: ``live_exists`` tells the caller whether a ``.bak`` backup
    applies; ``diff`` is a unified diff from live to seed.
    """
    seed_text = seed_path.read_text(encoding="utf-8")
    live_exists = live_path.is_file()
    live_text = live_path.read_text(encoding="utf-8") if live_exists else ""
    if seed_text == live_text:
        return None
    diff = "".join(
        difflib.unified_diff(
            live_text.splitlines(keepends=True),
            seed_text.splitlines(keepends=True),
            fromfile=str(live_path),
            tofile=str(seed_path),
        )
    )
    return live_exists, diff


# ── active-session detection ─────────────────────────────────────────────────


def _roster_sessions_active() -> int:
    """Return count of active Claude Code sessions reported by the daemon
    roster (``~/.claude/daemon/roster.json``), or 0 if the roster is
    absent or reports no live supervisor / empty workers."""
    roster_path = HOME / ".claude" / "daemon" / "roster.json"
    try:
        data = json.loads(roster_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    if not isinstance(data, dict):
        return 0
    supervisor_pid = data.get("supervisorPid")
    workers = data.get("workers", {})
    if not isinstance(supervisor_pid, int) or not isinstance(workers, dict):
        return 0
    if not workers:
        return 0
    # supervisor must be alive for the workers to be considered active
    if not _pid_alive(supervisor_pid):
        return 0
    return len(workers)


def _pid_alive(pid: int) -> bool:
    """Return True if ``pid`` is a live process owned by this user."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # not our process, but it does exist
        return True
    except OSError:
        return False
    return True


def _proc_scan_sessions_active() -> int:
    """Return count of running processes whose executable basename is
    ``claude``. Linux-only (scans ``/proc``); on other platforms falls
    back to ``pgrep -x claude``."""
    if os.path.exists("/proc"):
        count = 0
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                exe = os.readlink(f"/proc/{entry}/exe")
            except OSError:
                continue
            if os.path.basename(exe) == "claude":
                count += 1
        return count
    # non-Linux fallback
    try:
        result = subprocess.run(
            ["pgrep", "-x", "claude"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, FileNotFoundError):
        return 0
    if result.returncode != 0:
        return 0
    return len([ln for ln in result.stdout.splitlines() if ln.strip()])


def _sessions_active() -> int:
    """Return the number of active Claude Code sessions detected.

    Combines two signals (either indicates active sessions): the daemon
    roster's live supervisor with non-empty workers, and a /proc scan for
    processes whose executable basename is ``claude``. Max of the two —
    one signal catching what the other misses.
    """
    return max(_roster_sessions_active(), _proc_scan_sessions_active())


# ── subcommand entry points ──────────────────────────────────────────────────


def cmd_fix(quiet: bool = False) -> int:
    """Additively repair drifted critical keys in live files from seeds.
    Refuse to run while any Claude Code session is active — Claude Code
    holds settings in memory for the session's lifetime and serializes its
    in-memory state (not a fresh read-merge-write) on every approval, so a
    mid-session fix gets silently clobbered on the next approval and
    SessionStart never re-fires.

    Exit-code contract: 0 also when a hooks repair was REFUSED
    (weakened-seed guard) but other repairs applied — the loud warning is
    the signal, not the exit code; the refused hooks drift keeps `check`
    alarming until the seed is repaired."""
    n = _sessions_active()
    if n > 0:
        _print_loud(
            f"[settings_seed_drift_check] refusing to fix: {n} Claude Code "
            "session(s) active — close them first to avoid losing the fix "
            "on next approval."
        )
        return 1

    exit_code = 0
    settings_live = HOME / ".claude" / "settings.json"
    settings_seed = settings_seed_path()
    if settings_live.is_file() and settings_seed.is_file():
        exit_code = (
            _fix_settings_file(settings_live, settings_seed, quiet=quiet) or exit_code
        )

    oc_seed = opencode_seed_path()
    if oc_seed is not None and oc_seed.is_file():
        oc_live = HOME / ".config" / "opencode" / "opencode.jsonc"
        if oc_live.is_file():
            exit_code = _fix_opencode_file(oc_live, oc_seed, quiet=quiet) or exit_code

    return exit_code


def cmd_sync_to_seed(repo_root: Path, quiet: bool = False) -> int:
    """Mirror live settings back into the repo's seed files (reverse of
    fix()). No active-session guard needed — this only writes the seed
    file in ``repo_root``, never the live files Claude Code/opencode
    hold in memory for a session's lifetime."""
    if not repo_root.is_dir():
        _print_loud(
            f"[settings_seed_drift_check] --repo-root {repo_root} "
            "does not exist or is not a directory."
        )
        return 1

    exit_code = 0
    settings_live = HOME / ".claude" / "settings.json"
    settings_seed = settings_seed_path(repo_root)
    exit_code = (
        _sync_settings_to_seed(settings_live, settings_seed, quiet=quiet) or exit_code
    )

    oc_seed = opencode_seed_path(repo_root)
    if oc_seed is not None:
        oc_live = HOME / ".config" / "opencode" / "opencode.jsonc"
        exit_code = _sync_opencode_to_seed(oc_live, oc_seed, quiet=quiet) or exit_code

    vscode_user_dir = _vscode_wsl_user_dir()
    if vscode_user_dir is not None:
        for name in ("settings.json", "keybindings.json"):
            vscode_live = vscode_user_dir / name
            vscode_seed = vscode_seed_path(name, repo_root)
            exit_code = (
                _sync_vscode_to_seed(vscode_live, vscode_seed, quiet=quiet) or exit_code
            )

    return exit_code


def _diff_summary(diff: str) -> str:
    """Return a one-line "N lines added, M removed" summary of a unified
    diff string, for orienting a large diff. Not required for correctness
    — the diff itself, printed alongside this, is the actual record."""
    added = sum(
        1
        for line in diff.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    )
    removed = sum(
        1
        for line in diff.splitlines()
        if line.startswith("-") and not line.startswith("---")
    )
    return f"{added} lines added, {removed} removed"


def cmd_push_vscode(repo_root: Path, quiet: bool = False, yes: bool = False) -> int:
    """Push the repo seed's VS Code settings.json/keybindings.json out
    to the live Windows user directory (the repo->live direction; see the
    module docstring's ``push-vscode`` section for the full guard
    rationale).

    Confirms each file's diff before writing, then checks for a running
    native Windows VS Code process immediately before writing — deliberately
    last, not first, so the (unbounded) human-response pause during
    confirmation isn't inside the TOCTOU window. No partial writes: nothing
    is written until every file needing confirmation has been confirmed
    and the process check has passed.
    """
    vscode_user_dir = _vscode_wsl_user_dir()
    if vscode_user_dir is None:
        _print_loud(
            "[settings_seed_drift_check] push-vscode only applies under WSL "
            "with a Windows-side `code` CLI on PATH."
        )
        return 1

    to_write: list[tuple[Path, Path, bool]] = []  # (seed, live, live_exists)
    for name in ("settings.json", "keybindings.json"):
        seed = vscode_seed_path(name, repo_root)
        live = vscode_user_dir / name
        result = _push_vscode_to_live(seed, live)
        if result is None:
            continue
        live_exists, diff = result
        cli_common.qprint(f"{name}: {_diff_summary(diff)}", quiet=quiet)
        print(diff)  # always printed regardless of --quiet — the record of
        # what a destructive command is about to overwrite isn't chatter.

        if yes:
            confirmed = True
        elif not sys.stdin.isatty():
            _print_loud(
                "[settings_seed_drift_check] refusing: confirmation required, "
                "stdin is not interactive — pass --yes"
            )
            return 1
        else:
            answer = input(f"Push {name} to the live Windows VS Code config? [y/N] ")
            confirmed = answer.strip().lower() == "y"

        if confirmed:
            to_write.append((seed, live, live_exists))

    if not to_write:
        cli_common.qprint("settings_seed_drift_check: nothing to push.", quiet=quiet)
        return 0

    if _vscode_process_running() is not False:
        _print_loud(
            "[settings_seed_drift_check] refusing to push: VS Code appears to "
            "be running on Windows, or its status could not be verified — "
            "close it first, then re-run push-vscode (it could clobber this "
            "write on its next save)."
        )
        return 1

    pushed: list[str] = []
    for seed, live, live_exists in to_write:
        if live_exists:
            stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
            backup = live.with_suffix(live.suffix + f".bak.{stamp}")
            shutil.copy2(live, backup)
        cli_common.atomic_write_text(live, seed.read_text(encoding="utf-8"), mode=0o600)
        pushed.append(live.name)

    cli_common.qprint(
        f"settings_seed_drift_check: pushed {', '.join(pushed)} to {vscode_user_dir}",
        quiet=quiet,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="settings_seed_drift_check")
    # --quiet/-v are defined once, on every leaf subcommand parser only
    # (via this shared `parents=` parser) -- never on `parser` itself. See
    # work_tracker_impl.py's build_parser() for the full rationale.
    verbosity_parent = argparse.ArgumentParser(add_help=False)
    cli_common.add_verbosity_args(verbosity_parent)
    subparsers = parser.add_subparsers(dest="subcommand")
    check_parser = subparsers.add_parser("check", parents=[verbosity_parent])
    check_parser.add_argument(
        "--hook",
        action="store_true",
        help=(
            "SessionStart-hook mode: print the same messages but always exit 0 "
            "(a hook must never fail the session)"
        ),
    )
    subparsers.add_parser("fix", parents=[verbosity_parent])
    sync_parser = subparsers.add_parser("sync-to-seed", parents=[verbosity_parent])
    sync_parser.add_argument(
        "--repo-root", type=Path, default=REPO_ROOT, dest="repo_root"
    )
    push_parser = subparsers.add_parser("push-vscode", parents=[verbosity_parent])
    push_parser.add_argument(
        "--repo-root", type=Path, default=REPO_ROOT, dest="repo_root"
    )
    push_parser.add_argument("--yes", "-y", action="store_true")

    args = parser.parse_args(argv)
    quiet = getattr(args, "quiet", False)
    # The bare no-subcommand invocation parses no --hook, so it must default
    # here rather than being read directly off args.
    hook = getattr(args, "hook", False)
    subcommand = args.subcommand or "check"
    if subcommand == "check":
        return cmd_check(quiet=quiet, hook=hook)
    if subcommand == "fix":
        return cmd_fix(quiet=quiet)
    if subcommand == "push-vscode":
        return cmd_push_vscode(args.repo_root, quiet=quiet, yes=args.yes)
    return cmd_sync_to_seed(args.repo_root, quiet=quiet)


if __name__ == "__main__":
    sys.exit(main())
