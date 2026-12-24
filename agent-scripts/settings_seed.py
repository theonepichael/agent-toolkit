#!/usr/bin/env python3
"""Copy-once settings seeding, adoption, reseed, and drift detection.

Extracted from install.py (the ``── copy-once seeds and drift detection ──``
region) so the settings subsystem lives in one stdlib-only module instead of
inside the 5000-line installer. install.py keeps the orchestration: the four
harness entrypoints (``seed_claude_settings``, ``seed_pi_settings``,
``seed_opencode_config``, ``seed_vscode_settings``), and summary consumption.
This module holds what they delegate to, including the WSL/Windows VS Code probe.

Installer-context contract
--------------------------
The seed machinery consumes exactly this surface of install.Context, passed
in duck-typed (typed ``install.Context`` under ``typing.TYPE_CHECKING`` only,
so the module never imports install at runtime):

- ``ctx.opts.adopt`` / ``ctx.opts.dry_run`` / ``ctx.opts.reseed`` /
  ``ctx.opts.quiet`` — mode flags,
- ``ctx.display(path) -> str`` — path formatting for every printed line,
- ``ctx.reporter.skip(label, reason)`` — the skip-and-report channel,
- ``ctx.manifest.record_copy(dest)`` / ``ctx.manifest.has_backup(dest)`` /
  ``ctx.manifest.record_backup(dest, backup)`` — run-history bookkeeping,
- ``ctx.repo_root`` — the repo root, for the git-cleanliness safeguard.

Subprocess access is injected, not imported: ``seed_file`` takes a required
keyword-only ``run_command`` (the installer's subprocess wrapper) so the
git-tracked-and-clean adoption safeguard stays steerable from install.py's
namespace — tests stub ``install.run_command`` and the entrypoints pass it
through at call time. Required, not defaulted, so a future caller cannot
silently skip the safeguard.

Drift helpers (``json_key_drift``, ``describe_*_drift``, ...) are pure and
print nothing — they are the seam ``settings_seed_drift_check.py``
eventually imports instead of its vendored copies. Printing in the seed
machinery goes through the sibling ``cli_common`` (``qprint``, the canonical
``PALETTE``, and ``preview``), exactly as it did inside install.py.
"""

import copy
import json
import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import cli_common

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "harness-owned"

if TYPE_CHECKING:
    import install

    Context = install.Context
else:
    Context = object  # duck-typed at runtime; see module docstring


class CommandOutcome(Protocol):
    """Duck-type of install.CommandResult, what an injected run_command returns."""

    ok: bool
    stdout: str


def json_key_drift(seed: dict[str, object], live: dict[str, object]) -> list[str]:
    """Return the top-level keys whose values differ between seed and live."""
    return sorted(k for k in set(seed) | set(live) if seed.get(k) != live.get(k))


# Claude's permission rule lists: order carries no meaning, so a live file that
# only reordered them is not drift. `fix` appends missing seed rules at the
# end, which would otherwise make every repair look like fresh drift forever.
_PERMISSION_RULE_LISTS = ("allow", "deny", "ask")


def _canonical_permissions(value: object) -> object:
    """Return a copy of a ``permissions`` object with its rule lists sorted.

    Only all-string lists are canonicalized; any other shape (a non-list, or
    one holding non-string entries) is returned unchanged so the caller's
    plain equality decides it. Duplicates survive sorting, so the comparison
    stays multiset-exact.
    """
    if not isinstance(value, dict):
        return value
    canonical = dict(value)
    for key in _PERMISSION_RULE_LISTS:
        rules = canonical.get(key)
        if isinstance(rules, list) and all(isinstance(r, str) for r in rules):
            canonical[key] = sorted(rules)
    return canonical


def settings_drift_keys(seed: dict[str, object], live: dict[str, object]) -> list[str]:
    """Return top-level keys whose values differ, with Claude's
    ``permissions.allow``/``deny``/``ask`` rule lists compared unordered.

    This is Claude's settings.json semantics specifically: ``json_key_drift``
    stays order-sensitive and generic for every other caller (opencode's
    ``permission`` map, VS Code files, install.py's alias).
    """
    seed_comparable = dict(seed)
    live_comparable = dict(live)
    for side in (seed_comparable, live_comparable):
        if "permissions" in side:
            side["permissions"] = _canonical_permissions(side["permissions"])
    return json_key_drift(seed_comparable, live_comparable)


# ── herdr-managed hook entries ──────────────────────────────────────────────
# Herdr owns its own agent-integration hook wiring: this toolkit seeds none of
# it (harness_spec.RETIRED_HOOK_COMMANDS records what it used to) and
# `herdr integration install <harness>` is the only writer. An entry is herdr's
# when its command runs one of herdr's installed scripts — the script's path,
# never the entry's matcher or wording, which herdr rewrites on release.

HERDR_HOOK_SCRIPTS: tuple[str, ...] = (
    "~/.claude/hooks/herdr-agent-state.sh",
    "~/.copilot/hooks/herdr-agent-state.sh",
    "~/.gemini/config/hooks/herdr-agent-state.sh",
)


def is_herdr_entry(entry: object, home: Path | None = None) -> bool:
    """Whether a hook entry runs a script herdr installed and manages."""
    if not isinstance(entry, dict):
        return False
    command = next(
        (v for k in ("command", "bash") if isinstance(v := entry.get(k), str)), None
    )
    if command is None:
        return False
    base = home if home is not None else Path.home()
    return any(
        str(base / p[2:] if p.startswith("~/") else Path(p)) in command or p in command
        for p in HERDR_HOOK_SCRIPTS
    )


def _split_groups(
    groups: list[object], matches: Callable[[object], bool]
) -> tuple[list[object], list[object], bool]:
    """One event's groups as ``(kept, matched, changed)``; a mixed group keeps
    its matcher.

    ``changed`` is entry-level, not a group count: splitting a mixed group
    yields one kept and one matched group from a single original group, so
    comparing kept-group counts would read a real removal as no-change.
    """
    kept: list[object] = []
    herdr: list[object] = []
    changed = False
    for group in groups:
        nested = group.get("hooks") if isinstance(group, dict) else None
        if not isinstance(nested, list):
            if matches(group):
                herdr.append(group)
                changed = True
            else:
                kept.append(group)
            continue
        mine = [e for e in nested if not matches(e)]
        theirs = [e for e in nested if matches(e)]
        if theirs:
            herdr.append({**group, "hooks": theirs})
            changed = True
        if mine or not theirs:
            kept.append({**group, "hooks": mine} if theirs else group)
    return kept, herdr, changed


def split_hook_entries(
    data: dict[str, object],
    *,
    layout: str,
    home: Path | None = None,
    matches: Callable[[object], bool] | None = None,
) -> tuple[dict[str, object], dict[str | None, dict[str, list[object]]]]:
    """Return ``(document without matched entries, the removed groups by section)``.

    The one walker both directions use: the drift checks compare the first value
    on each side, and a seed->live write appends the second to the seed.
    ``layout`` is ``"settings"`` (claude's ``hooks``) or ``"agy"`` (one section
    per top-level block). ``matches`` defaults to herdr's own entries
    (``is_herdr_entry``); callers pruning something else — e.g. the installer
    dropping this toolkit's retired seed command by exact string — pass their
    own predicate. Only containers a removal emptied are dropped; a malformed
    sub-value is left alone, so it still compares unequal (drift).
    """
    if matches is None:

        def matches(entry: object) -> bool:
            return is_herdr_entry(entry, home)

    filtered = copy.deepcopy(data)
    if layout == "settings":
        hooks = filtered.get("hooks")
        sections = {None: hooks} if isinstance(hooks, dict) else {}
    elif layout == "agy":
        sections = {k: v for k, v in filtered.items() if isinstance(v, dict)}
    else:
        raise ValueError(f"unknown hook layout: {layout!r}")
    preserved: dict[str | None, dict[str, list[object]]] = {}
    for key, section in sections.items():
        removed = False
        for event, groups in list(section.items()):
            if not isinstance(groups, list):
                continue
            kept, herdr, changed = _split_groups(groups, matches)
            if herdr:
                preserved.setdefault(key, {})[event] = herdr
            if not changed:
                continue
            removed = True
            if kept:
                section[event] = kept
            else:
                section.pop(event, None)
        if removed and not section:
            filtered.pop("hooks" if layout == "settings" else key, None)
    return filtered, preserved


def filter_hook_entries(
    data: dict[str, object],
    *,
    layout: str,
    home: Path | None = None,
    matches: Callable[[object], bool] | None = None,
) -> dict[str, object]:
    """The document without the hook entries ``matches`` selects."""
    return split_hook_entries(data, layout=layout, home=home, matches=matches)[0]


def _append_hook_groups(
    target: dict[str, object],
    groups: dict[str | None, dict[str, list[object]]],
    *,
    layout: str,
    strict: bool = False,
) -> bool:
    """Append hook groups by section; strict refuses malformed live containers."""
    for key, events in groups.items():
        sk = "hooks" if layout == "settings" else key
        section = target.get(sk)
        if not isinstance(section, dict):
            if strict and sk in target:
                return False
            section = target[sk] = {}
        for event, gs in events.items():
            cur = section.get(event)
            if strict and event in section and not isinstance(cur, list):
                return False
            section[event] = [*cur, *gs] if isinstance(cur, list) else list(gs)
    return True


def preserve_herdr_entries(
    seed_text: str, live_text: str, *, layout: str, home: Path | None = None
) -> str | None:
    """Return ``seed_text`` carrying live's herdr entries — what a seed->live
    write publishes, so a reseed refreshes our entries without deleting
    herdr's. None when either side is not a JSON object (the caller then
    refuses the write rather than overwriting a file it could not read)."""
    try:
        seed_data = json.loads(seed_text)
        live_data = json.loads(live_text)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(seed_data, dict) or not isinstance(live_data, dict):
        return None
    merged = split_hook_entries(seed_data, layout=layout, home=home)[0]
    _append_hook_groups(
        merged,
        split_hook_entries(live_data, layout=layout, home=home)[1],
        layout=layout,
    )
    if merged == seed_data:
        return seed_text
    return json.dumps(merged, indent=2, ensure_ascii=False) + "\n"


def _describe_hook_texts(
    seed_text: str, live_text: str, *, layout: str, home: Path | None
) -> str:
    """Describe hook drift between two payloads, herdr entries filtered out."""
    if seed_text == live_text:
        return ""
    pair = _load_json_pair_text(seed_text, live_text)
    if pair is None:
        return "content differs from the repo copy (unreadable or invalid JSON)"
    left = filter_hook_entries(pair[0], layout=layout, home=home)
    right = filter_hook_entries(pair[1], layout=layout, home=home)
    if left == right:
        return ""
    if layout == "settings":
        return ", ".join(settings_drift_keys(left, right))
    differing = sorted(k for k in set(left) | set(right) if left.get(k) != right.get(k))
    return ", ".join(differing) or "content differs from the repo copy"


def _describe_hook_drift(
    seed: Path, live: Path, *, layout: str, home: Path | None
) -> str:
    """Describe a live hook config's drift from its seed (see above).

    agy's file has no top-level ``hooks`` key, so ``describe_settings_drift``
    cannot read it; this path-level wrapper serves both layouts.
    """
    if not seed.is_file() or not live.is_file():
        return ""
    try:
        seed_text = seed.read_text(encoding="utf-8")
        live_text = live.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return "content differs from the repo copy (not valid UTF-8)"
    except OSError:
        return ""
    return _describe_hook_texts(seed_text, live_text, layout=layout, home=home)


def describe_agy_hooks_drift(
    seed: Path, live: Path, *, home: Path | None = None
) -> str:
    """Describe how a live agy hooks.json diverged from its seed."""
    return _describe_hook_drift(seed, live, layout="agy", home=home)


def _describe_settings_text(
    seed_text: str, live_text: str, *, home: Path | None = None
) -> str:
    """Describe settings drift, ignoring herdr's own hook entries."""
    return _describe_hook_texts(seed_text, live_text, layout="settings", home=home)


def _describe_agy_hooks_text(
    seed_text: str, live_text: str, *, home: Path | None = None
) -> str:
    """Describe agy hooks drift, ignoring herdr's own hook entries."""
    return _describe_hook_texts(seed_text, live_text, layout="agy", home=home)


def _bash_permissions(config: dict[str, object]) -> dict[str, object]:
    """Return ``permission.bash`` from an opencode config, or ``{}``."""
    permission = config.get("permission")
    if not isinstance(permission, dict):
        return {}
    bash = permission.get("bash")
    return bash if isinstance(bash, dict) else {}


def _load_json_pair_text(
    seed_text: str, live_text: str
) -> tuple[dict[str, object], dict[str, object]] | None:
    """Load a JSON object pair from already-read text."""
    try:
        seed_data = json.loads(seed_text)
        live_data = json.loads(live_text)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(seed_data, dict) or not isinstance(live_data, dict):
        return None
    return seed_data, live_data


_BYPASS_BASH_PATTERNS = (
    # Take an arbitrary command as their own argument (awk via
    # ``system()``), so their presence isn't "individually risky command
    # a profile could allow" — it defeats the allowlist entirely.
    "xargs *",
    "awk *",
    "sqlite3 *",  # .shell/.system dot-commands run arbitrary shell
    "nohup *",
    # Broaden an otherwise-narrow, already-approved command into a wider
    # category that can reach arbitrary code.
    "git --no-pager *",  # matches any git subcommand, incl. commit/push
    "uv *",  # broadens past the 4 named uv commands; `uv run` is arbitrary
    "python3 -m *",  # any installed module, incl. ones with side effects
    # Inline arbitrary code evaluation.
    "node -e *",
    "python3 -c *",
    "python3 - *",
    # Fetches and runs arbitrary packages. (`npm install*` also runs lifecycle
    # scripts but is a deliberate allow in permission_matrix.py, user-decided
    # 2026-09-30, so it is not listed: an entry the seed itself allows could
    # never fire, and would only contradict the policy.)
    "npx *",
    # Delegates to a CLI with its own separate permission model, or the
    # same CLI redirected/auto-approved via specific flags.
    "opencode run*",  # --auto/--dir make this a real bypass
    "copilot *",
    # Dropped from the shared allow when permission_matrix.py replaced the
    # hand-kept lists; a live config that still allows one is surfaced here
    # and stripped by fix. Both env spellings are permanent
    # security detectors, not transition aliases: a live broad allow running
    # any python3 script stays dangerous after the old CLI is removed.
    "DEVSTATUS_AGENT=1 python3 *",  # any python3 script, not just dev_status.py
    "env DEVSTATUS_AGENT=1 python3 *",
    "WORK_TRACKER_AGENT=1 python3 *",
    "env WORK_TRACKER_AGENT=1 python3 *",
    "find *",  # -exec/-delete/-fprint run commands or write files
    "sed -n *",  # GNU sed's e/w commands run shell or write files
)


def opencode_bypass_drift(
    seed: dict[str, object], live: dict[str, object]
) -> list[str]:
    """Return curated bypass patterns allowed live but absent from the seed.

    This is a curated, fixed set — not a generalized "any key live has
    that seed doesn't" diff. A generalized version would flag a live-only
    key that's merely narrower than, but already behaviorally covered by,
    an existing seed glob (e.g. a one-off interactively-approved
    ``git log --all`` against seed's ``git log*``) as false-positive drift. Every pattern here instead shares one of two properties that
    makes a legitimate interactive approval unlikely to ever collide with
    it: it takes an arbitrary command as its own argument (``xargs``,
    ``awk``, ``sqlite3``'s ``.shell``/``.system``, ``nohup``), or it
    broadens an otherwise-narrow, already-approved command into a wider
    category, evaluates code inline, fetches and runs external code, or
    delegates to a separate CLI/permission model entirely.

    Callers usually invoke it after detecting seed≠live, though the drift
    hook calls it unconditionally; either way it reports only this
    bypass-shaped subset and deliberately doesn't attempt full policy
    compliance. It's also a snapshot of known bypass
    shapes, not a taxonomy: a future bypass-shaped tool not in this tuple
    (e.g. ``perl -e *``) isn't automatically caught here or by the seed's
    own policy-compliance test — a policy review has to catch that, same
    as any other undocumented addition. Full policy compliance for the
    *seed* itself (not just this bypass subset, and unconditional on any
    diff existing) is a separate, CI-only pytest check — see
    ``test/test_install.py``'s ``_APPROVED_BASH_PATTERNS``.
    """
    seed_bash = _bash_permissions(seed)
    live_bash = _bash_permissions(live)
    return [
        pattern
        for pattern in _BYPASS_BASH_PATTERNS
        if live_bash.get(pattern) == "allow" and pattern not in seed_bash
    ]


def _describe_opencode_text(
    seed_text: str, live_text: str, *, adopt: bool = False
) -> str:
    """Describe opencode drift without rereading either side."""
    if seed_text == live_text:
        return ""
    pair = _load_json_pair_text(seed_text, live_text)
    if pair is None:
        return "content differs from the repo copy (unreadable or invalid JSON)"
    bypasses = opencode_bypass_drift(*pair)
    if bypasses:
        action = (
            "resolve manually before adopting"
            if adopt
            else "re-run with --reseed to fix"
        )
        return (
            f"SECURITY: {', '.join(bypasses)} still allowed in your live "
            f"opencode.jsonc (allowlist bypass) — {action}"
        )
    return ", ".join(json_key_drift(*pair))


def _describe_vscode_text(seed_text: str, live_text: str) -> str:
    """Describe VS Code JSON/JSONC drift without rereading either side."""
    if seed_text == live_text:
        return ""
    try:
        seed_data: object = json.loads(seed_text)
    except json.JSONDecodeError:
        seed_data = None
    try:
        live_data: object = json.loads(live_text)
    except json.JSONDecodeError:
        live_data = None
    if isinstance(seed_data, dict) and isinstance(live_data, dict):
        return ", ".join(json_key_drift(seed_data, live_data))
    if isinstance(seed_data, list) and isinstance(live_data, list):
        if len(seed_data) != len(live_data):
            return f"{len(live_data)} bindings live vs {len(seed_data)} in seed"
        return f"binding definitions differ ({len(live_data)} bindings)"
    return "content differs from the repo copy"


def describe_settings_drift(seed: Path, live: Path, *, home: Path | None = None) -> str:
    """Describe how a live settings.json diverged from its seed, ignoring
    herdr's own hook entries."""
    return _describe_hook_drift(seed, live, layout="settings", home=home)


def describe_opencode_drift(seed: Path, live: Path) -> str:
    """Describe how a live opencode.jsonc diverged from its seed.

    A returned allowlist bypass outranks (and replaces) the generic key
    list: it's a security regression, not config drift to skim past. Text
    equality is checked before any JSON parsing, same as
    ``describe_settings_drift`` — this is what keeps a byte-identical
    ``opencode.jsonc`` containing a ``//`` comment from being misreported as
    drifted just because ``json.loads`` can't parse it.
    """
    if not seed.is_file() or not live.is_file():
        return ""
    return _describe_opencode_text(
        seed.read_text(encoding="utf-8"), live.read_text(encoding="utf-8")
    )


def _vscode_wsl_user_dir() -> Path | None:
    """Windows-side VS Code User dir under WSL, or None if no ``code`` on PATH.

    Under WSL, VS Code normally runs from the Windows GUI, so the real user
    settings live in the Windows profile. That profile is derived from the
    path of the ``code`` shim on PATH rather than a hardcoded username.
    """
    code_bin: str | None = None
    # Check likely /mnt/ dirs first: a full PATH walk is slow under WSL.
    for d in os.environ.get("PATH", "").split(":"):
        if "/mnt/" in d and ("VS Code" in d or "Code" in d):
            cand = Path(d) / "code"
            if cand.is_file():
                code_bin = str(cand)
                break
    code_bin = code_bin or shutil.which("code")
    if not code_bin:
        return None
    parts = Path(code_bin).parts
    if "AppData" not in parts or not code_bin.startswith("/mnt/"):
        return None
    win_user_dir = Path(*parts[: parts.index("AppData")])
    if "Users" not in parts:
        return None
    return win_user_dir / "AppData" / "Roaming" / "Code" / "User"


def describe_vscode_drift(seed: Path, live: Path) -> str:
    """Describe how a live VS Code settings/keybindings file diverged from its seed.

    Text equality is the definitive drift signal, not JSON equality: VS
    Code's live files are legal JSONC (``//`` comments, trailing commas),
    which ``json.loads`` can't parse, so a JSON-first check would miss real
    drift whenever the live file merely contains a comment. JSON parsing
    below only runs after text drift is already confirmed, purely to
    enrich the message. A missing seed or live file means there's nothing
    to compare — not a difference to report.
    """
    if not seed.is_file() or not live.is_file():
        return ""
    seed_text = seed.read_text(encoding="utf-8")
    live_text = live.read_text(encoding="utf-8")
    if seed_text == live_text:
        return ""

    return _describe_vscode_text(seed_text, live_text)


def _merge_hooks_into_existing(
    ctx: Context,
    seed: Path,
    dest: Path,
    skip_label: str,
    hook_layout: str,
    hook_guard: Callable[[Path], bool],
    drift: Callable[[Path, Path], str],
) -> str:
    """Merge a seed's hook groups into an existing un-hooked live file."""

    def skip(reason: str) -> str:
        ctx.reporter.skip(skip_label, reason)
        return drift(seed, dest)

    try:
        live = json.loads(dest.read_text(encoding="utf-8"))
        seed_data = json.loads(seed.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return skip("the live file or seed does not parse, resolve manually")
    if not isinstance(live, dict) or not isinstance(seed_data, dict):
        return skip("the live file or seed is not a JSON object, resolve manually")
    if hook_guard(dest):
        return drift(seed, dest)
    commands: set[str] = set()

    def collect(entry: object) -> bool:
        if isinstance(entry, dict):
            commands.update(
                v for k in ("command", "bash") if isinstance(v := entry.get(k), str)
            )
        return True

    groups = split_hook_entries(
        seed_data, layout=hook_layout, home=ctx.home, matches=collect
    )[1]
    if not groups or not commands:
        return skip("the profile seed declares no hook entries, resolve manually")

    def matches(entry: object) -> bool:
        return isinstance(entry, dict) and any(
            isinstance(v := entry.get(k), str) and v in commands
            for k in ("command", "bash")
        )

    if split_hook_entries(live, layout=hook_layout, home=ctx.home, matches=matches)[1]:
        return skip("it holds some toolkit hooks but the write guard is missing")
    merged = copy.deepcopy(live)
    if not _append_hook_groups(merged, groups, layout=hook_layout, strict=True):
        return skip("the live file has a malformed hook section — left unchanged")
    backup = dest.with_name(dest.name + ".bak")
    has_backup = ctx.manifest.has_backup(dest)
    if backup.is_symlink() or (not has_backup and backup.exists()):
        return skip(f"{backup.name}: isn't a recorded backup — resolve manually")
    needs_backup = not backup.exists()
    if ctx.opts.dry_run:
        cli_common.preview(
            f"would merge hook entries from {seed.name} into {ctx.display(dest)}",
            quiet=ctx.opts.quiet,
        )
        return drift(seed, dest)
    try:
        if needs_backup:
            shutil.copy2(dest, backup)
            ctx.manifest.record_backup(dest, backup)
        payload = json.dumps(merged, indent=2, ensure_ascii=False) + "\n"
        cli_common.atomic_write_text(dest, payload)
    except OSError:
        return skip("hook merge backup or write failed")
    cli_common.qprint(
        cli_common.PALETTE.ok(f"  added the toolkit's hooks to {ctx.display(dest)}"),
        quiet=ctx.opts.quiet,
    )
    return drift(seed, dest)


def seed_file(
    ctx: Context,
    seed: Path,
    dest: Path,
    *,
    skip_label: str,
    drift: Callable[[Path, Path], str],
    adopt_drift: Callable[[str, str], str] | None = None,
    adopt_blocker: Callable[[Context, Path, Path, str, str], str | None] | None = None,
    hook_layout: str | None = None,
    hook_guard: Callable[[Path], bool] | None = None,
    run_command: Callable[..., CommandOutcome],
) -> str:
    """Copy ``seed`` to ``dest`` once, merge missing hook entries, or report drift.

    These files (Claude Code's settings.json, opencode's opencode.jsonc,
    Pi's settings.json) are copied rather than symlinked because each tool
    rewrites its own copy in place live (permissions approved, settings
    edited, etc.), which would replace a symlink with a plain file and
    silently detach it from the repo. So the repo copy is a *seed*: written
    once; hook configs gain missing hooks when live has none.

    Args:
        ctx: The run context (see the module docstring for the consumed
            Context surface).
        seed: Repo-side seed file (already profile-resolved by the caller).
        dest: Live destination path.
        skip_label: Step name used if the copy fails.
        drift: Callback describing divergence when ``dest`` already exists.
        hook_layout: ``"settings"``/``"agy"`` when this seed is a hook config.
            Adopt then drops herdr's entries from what it writes into the repo
            (and refuses unparseable live text), and reseed publishes the seed
            plus the live file's herdr entries instead of deleting them.
        hook_guard: Callback for whether ``dest`` already has its guard hook.
        run_command: The installer's subprocess wrapper, injected by the
            caller so the adoption git-cleanliness check stays steerable
            from install.py's namespace (tests stub it there). Required —
            never defaulted — so a caller can't silently skip the
            safeguard.

    Returns:
        A drift description for the end-of-run summary, or ``""``.
    """
    if ctx.opts.adopt:
        return _adopt_seed(
            ctx,
            seed,
            dest,
            skip_label=skip_label,
            drift=adopt_drift,
            blocker=adopt_blocker,
            hook_layout=hook_layout,
            run_command=run_command,
        )

    if not dest.is_file():
        if ctx.opts.dry_run:
            cli_common.preview(
                f"would copy {ctx.display(dest)} (from {seed.name})",
                quiet=ctx.opts.quiet,
            )
            return ""
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(seed, dest)
        except OSError:
            ctx.reporter.skip(skip_label, "copy failed")
            return ""
        ctx.manifest.record_copy(dest)
        cli_common.qprint(
            cli_common.PALETTE.ok(f"  copied {ctx.display(dest)} (from {seed.name})"),
            quiet=ctx.opts.quiet,
        )
        return ""

    if not ctx.opts.reseed and hook_layout is not None and hook_guard is not None:
        return _merge_hooks_into_existing(
            ctx, seed, dest, skip_label, hook_layout, hook_guard, drift
        )
    drift_desc = drift(seed, dest)
    if not drift_desc or not ctx.opts.reseed:
        return drift_desc
    return _reseed_file(
        ctx,
        seed,
        dest,
        skip_label=skip_label,
        drift_desc=drift_desc,
        hook_layout=hook_layout,
    )


def _adopt_seed(
    ctx: Context,
    seed: Path,
    dest: Path,
    *,
    skip_label: str,
    drift: Callable[[str, str], str] | None,
    blocker: Callable[[Context, Path, Path, str, str], str | None] | None,
    hook_layout: str | None,
    run_command: Callable[..., CommandOutcome],
) -> str:
    """Validate one live snapshot, then adopt it into a clean repo seed."""
    if not dest.exists() and not dest.is_symlink():
        return ""
    if seed.is_symlink():
        ctx.reporter.skip(
            skip_label,
            f"repo seed {ctx.display(seed)} is a symlink — resolve manually",
        )
        return "content differs from the repo copy"

    try:
        live_text = dest.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError):
        ctx.reporter.skip(
            skip_label,
            f"could not read live file {ctx.display(dest)} — repair it before rerunning",
        )
        return "content differs from the repo copy"
    if not live_text:
        ctx.reporter.skip(
            skip_label,
            f"live file {ctx.display(dest)} is empty — repair it before rerunning",
        )
        return "content differs from the repo copy"

    try:
        seed_text = seed.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        ctx.reporter.skip(
            skip_label,
            f"could not read repo seed {ctx.display(seed)} — repair it before rerunning",
        )
        return "content differs from the repo copy"

    normalized_seed = _normalize_seed_text(seed_text)
    normalized_live = _normalize_seed_text(live_text)
    if hook_layout is not None:
        # A hook config: adopt what the toolkit owns, never herdr's entries,
        # and never a payload that does not parse (the seed is tracked).
        try:
            parsed = json.loads(normalized_live)
        except (json.JSONDecodeError, UnicodeDecodeError):
            parsed = None
        if not isinstance(parsed, dict):
            ctx.reporter.skip(
                skip_label,
                f"live hook config {ctx.display(dest)} is not a JSON object — "
                "resolve it manually before adopting",
            )
            return "content differs from the repo copy (unreadable or invalid JSON)"
        filtered = split_hook_entries(parsed, layout=hook_layout, home=ctx.home)[0]
        if filtered != parsed:
            # Re-serialize only when something was dropped, so adopting a file
            # with no herdr entry keeps its exact bytes.
            normalized_live = json.dumps(filtered, indent=2, ensure_ascii=False) + "\n"
    if normalized_seed == normalized_live:
        return ""

    drift_desc = (
        drift(normalized_seed, normalized_live)
        if drift is not None
        else "content differs from the repo copy"
    )
    reasons: list[str] = []
    if blocker is not None:
        reason = blocker(ctx, seed, dest, normalized_seed, normalized_live)
        if reason:
            reasons.append(reason)
    git_reason = _adopt_git_reason(ctx, seed, run_command=run_command)
    if git_reason:
        reasons.append(git_reason)
    if reasons:
        ctx.reporter.skip(skip_label, "; ".join(reasons))
        return drift_desc or "content differs from the repo copy"

    if ctx.opts.dry_run:
        cli_common.preview(
            f"would adopt {ctx.display(dest)} → {ctx.display(seed)} "
            "(repo seed will become dirty)",
            quiet=ctx.opts.quiet,
        )
        return ""

    if not _adopt_file(ctx, seed, normalized_live, skip_label=skip_label):
        return drift_desc or "content differs from the repo copy"
    cli_common.qprint(
        cli_common.PALETTE.ok(
            f"  adopted {ctx.display(dest)} → {ctx.display(seed)} "
            "(commit the repo seed before adopting another edit)"
        ),
        quiet=ctx.opts.quiet,
    )
    return ""


def _normalize_seed_text(text: str) -> str:
    """Normalize Windows CRLF text without changing other content."""
    return text.replace("\r\n", "\n")


def _adopt_git_reason(
    ctx: Context, seed: Path, *, run_command: Callable[..., CommandOutcome]
) -> str:
    """Return a refusal reason unless Git proves the seed is tracked and clean."""
    try:
        relative = seed.relative_to(ctx.repo_root).as_posix()
    except ValueError:
        return "repo seed is outside the Git checkout — repair the path manually"
    prefix = ["git", "-C", str(ctx.repo_root)]
    tracked = run_command(
        [*prefix, "ls-files", "--error-unmatch", "--", relative], capture=True
    )
    if not tracked.ok or not tracked.stdout.strip():
        return (
            f"repo seed {ctx.display(seed)} is untracked or Git is unavailable "
            "— track it and repair Git access before rerunning"
        )
    status = run_command(
        [*prefix, "status", "--porcelain", "--", relative], capture=True
    )
    if not status.ok:
        return (
            f"Git could not inspect {ctx.display(seed)} — repair Git access "
            "before rerunning"
        )
    if status.stdout:
        return (
            f"repo seed {ctx.display(seed)} is dirty — commit or stash it "
            "before rerunning"
        )
    return ""


def _adopt_file(ctx: Context, seed: Path, live_text: str, *, skip_label: str) -> bool:
    """Atomically write normalized live text while preserving the seed mode."""
    if seed.is_symlink():
        ctx.reporter.skip(
            skip_label,
            f"repo seed {ctx.display(seed)} is a symlink — resolve manually",
        )
        return False
    try:
        mode = stat.S_IMODE(seed.stat().st_mode)
        cli_common.atomic_write_text(seed, _normalize_seed_text(live_text), mode=mode)
    except OSError:
        ctx.reporter.skip(
            skip_label,
            f"could not atomically write {ctx.display(seed)} — "
            "repair the writable directory or disk before rerunning",
        )
        return False
    return True


def _opencode_adopt_blocker(
    ctx: Context,
    seed: Path,
    dest: Path,
    seed_text: str,
    live_text: str,
) -> str | None:
    """Refuse live parses that fail or would make the generated seed stale.

    An allow verdict on a curated pattern is reported as an allowlist
    bypass; a deny/ask on one is refused with generated-seed wording,
    since that key does not belong in the generated repo copy either.
    """
    try:
        live_data = json.loads(live_text)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return (
            f"live opencode file {ctx.display(dest)} is not a JSON object "
            "(comments, trailing commas, or invalid JSON are unsupported) — "
            "resolve it manually before adopting"
        )
    if not isinstance(live_data, dict):
        return (
            f"live opencode file {ctx.display(dest)} is not a JSON object — "
            "resolve it manually before adopting"
        )

    seed_data: object
    try:
        seed_data = json.loads(seed_text)
    except (json.JSONDecodeError, UnicodeDecodeError):
        seed_data = {}
    if not isinstance(seed_data, dict):
        seed_data = {}

    seed_bash = _bash_permissions(seed_data)
    live_bash = _bash_permissions(live_data)
    bypasses = opencode_bypass_drift(seed_data, live_data)
    if bypasses:
        return (
            f"SECURITY: {', '.join(bypasses)} present in live {ctx.display(dest)} "
            "(allowlist bypass) — resolve the security change manually before adopting"
        )
    # Different invariant from the live check: opencode.jsonc is generated,
    # so a curated key in live would make the adopted seed stale whatever
    # its verdict. Refuse it without calling a deny an allowlist bypass.
    curated = [
        pattern
        for pattern in _BYPASS_BASH_PATTERNS
        if pattern in live_bash and pattern not in seed_bash
    ]
    if curated:
        return (
            f"live {ctx.display(dest)} has curated bash patterns "
            f"{', '.join(curated)} that would make the generated opencode.jsonc "
            "seed stale — resolve the security change manually before adopting"
        )
    return None


def _reseed_file(
    ctx: Context,
    seed: Path,
    dest: Path,
    *,
    skip_label: str,
    drift_desc: str,
    hook_layout: str | None = None,
) -> str:
    """Back up and overwrite a drifted copy-once seed with the repo's version.

    Only called once ``seed_file`` has already confirmed real drift and
    ``--reseed`` is set. ``dest``'s true original is preserved exactly
    once, tracked via the manifest (not merely a ``<name>.bak``'s presence
    on disk — see ``Manifest.has_backup``): a foreign, unrecorded ``.bak``
    blocks the reseed entirely rather than risking either file, and a
    recorded backup whose ``.bak`` was since deleted is treated as if no
    backup had ever been taken.

    ``hook_layout`` (when given) turns the payload into the seed plus the live
    file's herdr entries instead of a plain copy, so a reseed refreshes the
    toolkit's own entries without deleting herdr's. The live text is read
    *before* the backup move, and a side that does not parse refuses the
    reseed: an unreadable file must never be overwritten.
    """
    backup = dest.with_name(dest.name + ".bak")
    has_backup = ctx.manifest.has_backup(dest)
    backup_exists = backup.exists()

    payload: str | None = None
    payload_mode: int | None = None
    if hook_layout is not None:
        try:
            payload = preserve_herdr_entries(
                seed.read_text(encoding="utf-8"),
                dest.read_text(encoding="utf-8"),
                layout=hook_layout,
                home=ctx.home,
            )
            payload_mode = stat.S_IMODE(dest.stat().st_mode)
        except (OSError, UnicodeDecodeError):
            payload = None
        if payload is None:
            if ctx.opts.dry_run:
                cli_common.preview(
                    f"would skip reseeding {ctx.display(dest)} — the live file or "
                    "the seed does not parse, resolve manually",
                    quiet=ctx.opts.quiet,
                )
                return drift_desc
            ctx.reporter.skip(
                skip_label,
                "live file or seed does not parse — refusing to reseed over it",
            )
            return drift_desc

    # A .bak this tool never recorded — don't touch either file.
    if not has_backup and backup_exists:
        if ctx.opts.dry_run:
            cli_common.preview(
                f"would skip reseeding {ctx.display(dest)} — {backup.name} exists "
                "but isn't a recorded backup, resolve manually",
                quiet=ctx.opts.quiet,
            )
            return drift_desc
        ctx.reporter.skip(
            skip_label,
            f"{backup} exists but isn't a recorded backup — resolve manually",
        )
        return drift_desc

    # True original not (or no longer) safely preserved anywhere.
    needs_backup = not has_backup or not backup_exists

    if ctx.opts.dry_run:
        if needs_backup:
            cli_common.preview(
                f"would back up {ctx.display(dest)} → {dest.name}.bak, "
                f"then reseed from {seed.name}",
                quiet=ctx.opts.quiet,
            )
        else:
            cli_common.preview(
                f"would reseed {ctx.display(dest)} from {seed.name} (already backed up)",
                quiet=ctx.opts.quiet,
            )
        return ""

    if needs_backup:
        try:
            shutil.move(str(dest), str(backup))
        except (OSError, shutil.Error):
            ctx.reporter.skip(skip_label, "reseed backup failed")
            return ""
        ctx.manifest.record_backup(dest, backup)
        cli_common.qprint(f"  Backing up {dest} → {backup}", quiet=ctx.opts.quiet)

    try:
        if payload is not None:
            cli_common.atomic_write_text(dest, payload, mode=payload_mode)
        else:
            shutil.copy(seed, dest)
    except OSError:
        ctx.reporter.skip(skip_label, "copy failed")
        if needs_backup:
            try:
                shutil.move(str(backup), str(dest))
            except (OSError, shutil.Error):
                ctx.reporter.skip(
                    skip_label,
                    f"could not restore {dest} from {backup} after failed "
                    f"reseed — {dest.name} is missing; restore manually",
                )
        return ""

    ctx.manifest.record_copy(dest)
    cli_common.qprint(
        cli_common.PALETTE.ok(f"  reseeded {ctx.display(dest)} (from {seed.name})"),
        quiet=ctx.opts.quiet,
    )
    return ""
