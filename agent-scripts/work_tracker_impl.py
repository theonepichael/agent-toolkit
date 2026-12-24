#!/usr/bin/env python3
"""work_tracker.py v2 — slug IDs, structured dependency graph, pure render.

Backs the personal task/pending-item dashboard shared by Claude Code and
other harnesses that read and write the same on-disk JSON store. Every
mutating subcommand acquires an exclusive file lock, reads the current
state, applies its change, writes atomically, and bumps a monotonic
revision counter so numeric positional references (e.g. ``done 3``) can be
guarded against staleness with ``--if-rev``.

Flags
  --compact      single-line structured confirmation on stdout (the default
                 for mutating commands)
  --full, --no-compact  render the full output instead of the compact
                 confirmation
  --quiet, -q    suppress non-essential output
  --verbose, -v  emit extra diagnostic messages to stderr

Environment: AGENT_TOOLKIT_TIMING=1 enables operational timing JSONL under
$XDG_STATE_HOME/agent-toolkit/timing.jsonl (default ~/.local/state).
Enabling it changes no exit code and records no prompts or argv. It does
change normal output in one way: ``render`` reads a bounded tail of that
log, read-only, and prints extra adversarial-review backend-health warnings from
it (latency regressions, review-only failures and fallback-chain cost) -- see
``_backend_health_warnings``. Turning timing off stops new evidence
accumulating; records already on disk keep being read until they age out.

Machine identity: every journalled mutation and claim is attributed to this
machine's id in ``<work-items>/_machine_id``. New ids are 8 lowercase hex
characters; an existing id may be any single token of 1-64 letters, digits,
``.``, ``_`` or ``-`` (older formats keep working). The id is never replaced
by a throwaway value. If it cannot be read, is
invalid, or cannot be created, a mutating command exits 3 with a one-line
message naming the file and the repair command, and nothing is written.
Read commands (``render``, ``list``, ``show``, ``ready``, ``runs``,
``cited-by``) keep
working: they skip the dead-claim sweep and print a warning (on stdout for
``render``, on stderr for the others). ``machine-id`` prints the id;
``machine-id --repair`` replaces an invalid id file (after backing it up),
creates a missing one, and refuses to touch an unreadable one.

Exit codes
  0  success
  1  state or validation errors, and the dispatch-level usage cases that
     print help (no command, bare ``pending``/``out-of-scope``, ``run``
     without a command) (the command's message says which)
  2  argument (argparse) usage errors (``reason=usage``, see ``--help``), the
     ``worktree`` with no item-or-``--repo``, ``cited-by`` with no paths, and
     ``slug-check`` usage refusals; also ``cited-by`` on a damaged store and
     ``slug-check``'s git and recording failures
  3  this machine's id is unavailable (see "Machine identity" above)
  75 a write was refused by the migration lock; the footer names the case
     ``migration-lock`` (held) or ``lock-unusable`` (unusable) — see
     migration_lock.py — or, for ``run``'s post-command evidence append,
     ``run-append-refused`` (the command already ran, so its evidence was
     not recorded)

Requires Python 3.12+.
"""

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import textwrap
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import NoReturn, TextIO, cast

import agent_toolkit_paths
import cli_common
import failure_contract
import llm_backends
import migration_lock
import rename_transition  # rename-transition: remove after the clean-break renames
import work_tracker_commands
import work_tracker_formatting
import work_tracker_storage
import work_tracker_types
import worktree
from work_tracker_mutation import (
    BACKLOG_MUTABLE_FIELDS,
    PENDING_MUTABLE_FIELDS,
    UNSET,
    AcceptanceSetRequest,
    BacklogMutationError,
    GatePassRequest,
    GateSetRequest,
    ItemUpdateRequest,
    MutationResult,
    NewItemRequest,
    PendingAddRequest,
    PendingUpdateRequest,
    RevisionConflictError,
    _claim_uses_ttl,
    _claim_within_ttl,
    _concat_order,
    _done_selection,
    _done_selection_stamp,
    _gate_blocks,
    _is_pid_alive,
    _pending_render_order,
    _purge_inbound_refs,
    _render_order,
    _run_state,
    _unified_order,
    _Unset,
    add_item,
    add_pending_item,
    approve_item,
    block_item,
    build_index,
    contract_touch,
    done_item,
    effective_blockers,
    obe_item,
    pass_gate,
    reject_item,
    remove_item,
    rename_item,
    reopen_item,
    require_kind,
    resolve_id,
    review_item,
    run_item,
    sendback_item,
    set_acceptance,
    set_gate,
    slug_check,
    start_item,
    today,
    unblock_item,
    update_item,
    update_pending_item,
    validate_slug,
    verifier_check,
)
from work_tracker_mutation import (
    BacklogTransaction as BacklogTransaction,
)
from work_tracker_mutation import (
    ClaimCollisionError as ClaimCollisionError,
)
from work_tracker_mutation import (
    CycleError as CycleError,
)
from work_tracker_mutation import (
    DuplicateSlugError as DuplicateSlugError,
)
from work_tracker_mutation import (
    GateUnmetError as GateUnmetError,
)
from work_tracker_mutation import (
    InvalidItemStateError as InvalidItemStateError,
)
from work_tracker_mutation import (
    NotFoundError as NotFoundError,
)
from work_tracker_mutation import (
    RunResult as RunResult,
)
from work_tracker_mutation import (
    ValidationError as ValidationError,
)
from work_tracker_mutation import (
    _argv0_basename as _argv0_basename,
)
from work_tracker_mutation import (
    _check_claim_collision as _check_claim_collision,
)
from work_tracker_mutation import (
    _claim_ttl_seconds as _claim_ttl_seconds,
)
from work_tracker_mutation import (
    _detect_harness as _detect_harness,
)
from work_tracker_mutation import (
    _find_owner_pid as _find_owner_pid,
)
from work_tracker_mutation import (
    _gate_block_message as _gate_block_message,
)
from work_tracker_mutation import (
    _gate_pass_refusal as _gate_pass_refusal,
)
from work_tracker_mutation import (
    _is_ephemeral_shell as _is_ephemeral_shell,
)
from work_tracker_mutation import (
    _is_unanchored_claim as _is_unanchored_claim,
)
from work_tracker_mutation import (
    _make_claim as _make_claim,
)
from work_tracker_mutation import (
    _pid_namespace_identity as _pid_namespace_identity,
)
from work_tracker_mutation import (
    _priority_rank as _priority_rank,
)
from work_tracker_mutation import (
    _proc_info as _proc_info,
)
from work_tracker_mutation import (
    _repo_root_for_path as _repo_root_for_path,
)
from work_tracker_mutation import (
    _validate_run_citation as _validate_run_citation,
)
from work_tracker_mutation import (
    detect_cycle as detect_cycle,
)
from work_tracker_mutation import (
    enforce_rev_guard as enforce_rev_guard,
)
from work_tracker_mutation import (
    mutation_transaction as mutation_transaction,
)
from work_tracker_types import BacklogIndex as BacklogIndex
from work_tracker_types import BacklogItem, PendingItem, RunRecord
from work_tracker_types import Gate as Gate

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "writer"


# rename-transition: remove after the clean-break renames
def _env(var: str, default: str | None = None) -> str | None:
    """Read ``var`` through the env fallback: new names win, old ones warn once."""
    return rename_transition.env(var, default)


def __getattr__(name: str) -> Path:
    """Serve the old upper-case store path names, resolved on every read.

    Store paths are resolved at each use (see ``work_tracker_storage``). Scripts
    outside this repo still read names like ``work_tracker.DATA_DIR``; each read
    returns the path for the current layout. Nothing in this repo uses them.
    """
    accessor = work_tracker_storage.COMPAT_PATH_ATTRS.get(name)
    if accessor is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return accessor()


# ── recap tuning knobs ──────────────────────────────────────────────────────
RECAP_TTL_SECONDS = 30 * 60
RECAP_STALE_MAX_HOURS = 24
RECAP_DISPATCH_WINDOW_HOURS = 48
RECAP_MAX_CHARS = 400
# Sentence-boundary truncation refuses to cut a boundary that would keep less
# than this much of the budget (a 3-char recap from "Hi." + a long run-on is a
# worse failure than a mid-sentence cut -- fall back to the hard cut instead).
RECAP_MIN_KEEP = RECAP_MAX_CHARS // 2
# Recap backend-call timeout, in seconds. Raised from 60 to 120
# (2026-11-06): backend_calls.jsonl showed opencode recap calls timing out at
# 60.0s (86 timeouts), with successful opencode recap calls running p50 ~41s /
# p90 ~57s — 60s was cutting off the normal latency tail. 120 matches
# adversarial_review.py's BACKEND_TIMEOUT_SECONDS global. NOTE the opencode runner
# retries once after a ~90s output stall, so a single opencode recap call's
# worst-case wall time is ~2 × this value (stall near the end of the first
# budget + a full fresh budget on the retry) — see
# llm_backends.run_opencode's docstring.
RECAP_TIMEOUT_SECONDS = float(_env("WORK_TRACKER_RECAP_TIMEOUT_SECONDS", "120"))
# agy recap-call timeout floor. agy's recap latency tail runs to ~119s, so it
# outruns the shared budget; floor it above RECAP_TIMEOUT_SECONDS without
# lifting opencode/pi/copilot. A raised shared override still applies (max).
RECAP_AGY_TIMEOUT_SECONDS = max(RECAP_TIMEOUT_SECONDS, 180.0)
# The id form `agy models` lists in its first column. A recap is a short
# summarisation, so the low thinking level is enough.
RECAP_AGY_MODEL = _env("WORK_TRACKER_RECAP_AGY_MODEL", "gemini-4-neon-low")
# Trailing-edge debounce for background recap regeneration: a burst of board
# mutations each spawns a detached ``_internal-regen`` child, but a child sleeps
# this long *before* taking the regen lock and then bails out (without a backend
# call) if a newer mutation has since written a journal line -- that newer
# mutation spawned its own child, which becomes the one that does the work. Only
# the last child of a burst finds a journal older than the window and generates,
# cutting N concurrent regens down to one. A render-triggered regen (stale
# cache, quiet journal) also waits one window, but its result is only shown on
# the next render anyway, so nothing observable is lost.
RECAP_DEBOUNCE_SECONDS = float(_env("WORK_TRACKER_RECAP_DEBOUNCE_SECONDS", "300"))

VALID_STATUSES = work_tracker_types.STATUSES
VALID_PRIORITIES = {"high", "normal", "low"}


def _agent_quiet() -> bool:
    """True when the caller asked to suppress agent-only stderr noise.

    Read as a function rather than a module-level constant so it reflects
    the environment at call time (a short-lived CLI process reads it once
    per invocation either way; a function also lets tests toggle it
    per-test without needing to reload the module).
    """
    return _env("WORK_TRACKER_AGENT") == "1"


def _is_compact(args: argparse.Namespace | None = None) -> bool:
    """True unless --full / --no-compact was explicitly requested.

    Mutating commands emit the single-line structured confirmation by
    default, with or without WORK_TRACKER_AGENT. The env read is kept for
    its deprecation-warning bookkeeping only.
    """
    _agent_quiet()
    return not (args is not None and getattr(args, "full", False))


def _sanitize_compact_detail(detail: str) -> str:
    """Collapse whitespace, truncate to 200 chars, and escape quotes."""
    cleaned = " ".join(str(detail).split())
    if len(cleaned) > 200:
        cleaned = cleaned[:197] + "..."
    return cleaned.replace('"', '\\"')


def format_compact_confirmation(
    cmd: str,
    slug: str,
    status: str,
    rev: int,
    ref: str | int | None = None,
    detail: str = "",
) -> str:
    """Format a single-line structured confirmation for mutating commands under compact mode."""
    ref_part = f' ref="{ref}"' if ref is not None and str(ref) != slug else ""
    sanitized_detail = _sanitize_compact_detail(detail)
    return (
        f"[{cmd}] slug={slug} status={status} rev={rev}{ref_part} "
        f'detail="{sanitized_detail}"'
    )


DONE_MAX_ITEMS = 5
DONE_SELECTION_VERSION = 2

# Sort rank for priority (absence == normal). Lower sorts first.
_PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}

VALID_PENDING_STATUSES = {"waiting_for_reply", "reply_received", "resolved"}
VALID_PENDING_KINDS = {"email", "chat", "approval"}
# PENDING_MUTABLE_FIELDS is imported from work_tracker_mutation, like
# BACKLOG_MUTABLE_FIELDS below, so the CLI can't refuse a field the library
# accepts.
IMMUTABLE_FIELDS = {"id", "created", "completed_at"}
# BACKLOG_MUTABLE_FIELDS is imported from work_tracker_mutation -- the single
# definition that drives cmd_update's unknown-field admission, replacing the
# duplicated set literal that used to live here and drift from its twin.
# Lifecycle-bearing fields (status, claimed_by, gate, blocked_by) are
# excluded there; cmd_update names each refused field with its own pointer
# message before the generic unknown-field check can fire.
DEFAULT_CLAIM_TTL_SECONDS = 2 * 60 * 60  # 2 hours
# The canonical subcommand surface lives in work_tracker_commands (single
# source shared with work_tracker_mutation's reserved-slug validation), so the
# reserved list cannot drift from it. See work_tracker_commands.SUBCOMMANDS for
# the exact-match reservation rationale (2026-07-25 decision).
SUBCOMMANDS = work_tracker_commands.SUBCOMMANDS
SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)+$")
SLUG_MIN, SLUG_MAX = 3, 40

CATEGORY_TAG = {"bug": "bug", "feature": "feat", "chore": "chore", "research": "rsrch"}
STALE_DAYS = 7
SECTION_WIDTH = 76
_LIST_SUMMARY_MAX = 46
_RESET = "\x1b[0m"
_COLORS = {
    "in_progress": "\x1b[33m",
    "ready": "\x1b[32m",
    "blocked": "\x1b[31m",
    "in_review": "\x1b[36m",
    "done": "\x1b[2m",
    "pending": "\x1b[35m",
    "warn": "\x1b[31m",
    "prio_high": "\x1b[1;31m",
    "prio_low": "\x1b[2m",
    "dim": "\x1b[2m",
}


# ── data model ───────────────────────────────────────────────────────────────
#
# Gate, RunRecord, BacklogItem, PendingItem, and BacklogIndex live in
# work_tracker_types — imported above, not redefined here.


type RenderOrder = tuple[
    list[BacklogItem],
    list[BacklogItem],
    list[BacklogItem],
    list[BacklogItem],
    list[BacklogItem],
]


# ── helpers ───────────────────────────────────────────────────────────────────


def machine_id() -> str:
    """Return this machine's stable short id, creating it on first use."""
    return work_tracker_storage.machine_id()


_machine_id = machine_id


def _check_worktree_guard(allow_main: bool = False, quiet: bool = False) -> None:
    """Check that start is not being executed from the main branch root of a git repository."""
    if allow_main:
        return
    is_main = False
    try:
        res = cli_common.run_git(
            [
                "rev-parse",
                "--git-common-dir",
                "--git-dir",
                "--abbrev-ref",
                "HEAD",
            ],
            timeout=5,
        )
        if res is None or getattr(res, "returncode", 1) != 0:
            return
        stdout = getattr(res, "stdout", "")
        if not isinstance(stdout, str):
            return
        lines = [line.strip() for line in stdout.strip().splitlines() if line.strip()]
        if len(lines) < 3:
            return
        git_common_dir, git_dir, branch = lines[0], lines[1], lines[2]
        common_path = Path(git_common_dir).resolve()
        dir_path = Path(git_dir).resolve()
        is_main_worktree = common_path == dir_path
        is_main = is_main_worktree and branch in ("main", "master")
    except Exception:
        return
    if is_main:
        _die(
            "[start] Refusing to start item on main/master checkout in a git repository.\n"
            "Create a dedicated worktree first (`python3 ~/.agent-toolkit/scripts/worktree.py <slug>`), "
            "or pass --allow-main to override.",
            state=TrackerState.MAIN_CHECKOUT,
        )


def _category_tag(category: str) -> str:
    """Render a category as a bracketed line prefix, e.g. ``"[bug] "``.

    Unknown categories are truncated to 5 characters rather than rejected,
    since the tag is cosmetic only.

    Args:
        category: The item's category, or ``""`` for none.

    Returns:
        A bracketed, space-suffixed tag, or ``""`` if ``category`` is falsy.
    """
    if not category:
        return ""
    tag = CATEGORY_TAG.get(category, category[:5])
    return f"[{tag}] "


def _age_days(updated_str: str) -> int | None:
    """Return the number of days between today and an ISO date string.

    Args:
        updated_str: An ISO-8601 date string, or any invalid/empty value.

    Returns:
        Whole days elapsed since ``updated_str``, or ``None`` if it isn't a
        valid ISO date.
    """
    try:
        d = date.fromisoformat(updated_str)
    except (TypeError, ValueError):
        return None
    return (date.today() - d).days


def _closed_stamp(item: BacklogItem) -> str:
    """Return the date a terminal item closed, for retention decisions.

    ``completed_at`` for a done item, ``obe.at`` for an OBE item, falling
    back to ``updated`` when the stamp is missing (older records).
    """
    obe = item.get("obe")
    stamp = obe["at"] if obe is not None else item.get("completed_at")
    return stamp or item.get("updated", "")


def _use_color(out: TextIO) -> bool:
    """Return whether ANSI color codes should be written to ``out``."""
    return hasattr(out, "isatty") and out.isatty()


def _colorize(text: str, color_code: str, enabled: bool) -> str:
    """Wrap ``text`` in an ANSI color code, or return it unchanged.

    Args:
        text: The text to colorize.
        color_code: An ANSI escape sequence (e.g. from :data:`_COLORS`).
        enabled: Whether coloring is active (typically from
            :func:`_use_color`).
    """
    return f"{color_code}{text}{_RESET}" if enabled else text


def _parse_json_arg(raw: str, context: str) -> dict[str, object]:
    """Parse a CLI argument as a JSON object.

    Args:
        raw: The raw argument text.
        context: Command name to prefix onto any error message.

    Returns:
        The decoded JSON object.

    Raises:
        failure_contract.FailureExit: If ``raw`` isn't valid JSON (state
            ``invalid``, exit 1).
    """
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        _die(f"[{context}] invalid JSON: {e}", state=TrackerState.INVALID)
    if not isinstance(data, dict):
        _die(
            f"[{context}] JSON must be an object, got {type(data).__name__}",
            state=TrackerState.INVALID,
        )
    return cast(dict[str, object], data)


def _str_field(patch: dict[str, object], key: str, default: str = "") -> str:
    """Extract a string field from a JSON patch.

    Treats a missing key and an explicit JSON ``null`` identically, both
    collapsing to ``default``. Without this, code like
    ``cast(str, patch.get("summary", "")).strip()`` crashes with
    ``AttributeError`` on an explicit ``summary: null`` — the default only
    applies when the key is absent, not when it's present with value
    ``None`` — and every ``required`` check built on that pattern is
    bypassed the same way.

    Args:
        patch: The decoded JSON patch.
        key: The field to extract.
        default: Value to use when the field is missing or ``null``.
    """
    value = patch.get(key)
    return default if value is None else str(value)


def _list_field(patch: dict[str, object], key: str) -> list[object]:
    """Extract a list field from a JSON patch, treating null/missing as ``[]``.

    Without this, an explicit ``null`` for e.g. ``blocked_by`` passes
    ``.get(key, [])``'s default straight through as ``None`` (the default
    only applies when the key is absent), and the next ``for dep in
    blocked_by`` crashes with ``TypeError: 'NoneType' object is not
    iterable``.

    A non-null, non-list value (e.g. a string) is rejected with a
    ``failure_contract.FailureExit`` (state ``invalid``). Previously it was
    passed through via ``cast`` and
    the next iteration walked the string one character at a time, corrupting
    stored state silently on update.
    """
    value = patch.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        _die(
            f"field '{key}' must be a list, got {type(value).__name__}",
            state=TrackerState.INVALID,
        )
    return cast(list[object], value)


def _normalize_next_steps(value: object) -> str | list[str]:
    """Normalize a ``next_steps`` value to either a ``str`` or ``list[str]``.

    The stored type is a union, not list-only: a bare string is a valid
    single-step breakdown and several documented write paths supply one
    (the backlog-item grill-resume pointer, ``to_tickets_runner``), so
    rejecting a string would break live flows. What this refuses is silent
    *coercion* — the bug where ``add`` ran the value through ``_str_field``
    and a JSON list collapsed to its ``str()`` repr blob while ``update``
    stored the same list verbatim, so the two paths disagreed about the
    stored shape. Both now funnel through here, and each element of a list
    is validated as a ``str`` (a non-str element or a bare non-str/non-list
    value is refused with a clear message, mirroring :func:`_list_field`).

    A ``None`` value (absent key, or explicit ``null`` on ``add``) returns
    ``""`` to preserve ``add``'s prior default. ``update`` rejects ``null``
    earlier via :func:`_reject_null_fields`, so it never reaches this helper
    with ``None``; an empty list is a valid value and stays ``[]``.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        for idx, step in enumerate(value):
            if not isinstance(step, str):
                _die(
                    f"field 'next_steps' element {idx} must be a string, "
                    f"got {type(step).__name__}",
                    state=TrackerState.INVALID,
                )
        return cast(list[str], value)
    _die(
        f"field 'next_steps' must be a string or a list of strings, "
        f"got {type(value).__name__}",
        state=TrackerState.INVALID,
    )


def _dict_field(patch: dict[str, object], key: str) -> dict[str, object]:
    """Extract a dict field from a JSON patch, treating null/missing as ``{}``."""
    value = patch.get(key)
    return {} if value is None else cast(dict[str, object], value)


def _reject_null_fields(
    cmd: str, patch: dict[str, object], fields: tuple[str, ...]
) -> None:
    """Refuse a patch that sets any of ``fields`` to explicit JSON ``null``.

    Used before a raw ``dict.update(patch)`` merge (``update``, ``pending
    update``) for fields that have no "unset" state in the schema — unlike
    ``priority``, they're always present with a meaningful default, never
    absent — so null has no defined meaning there. Without this check, the
    merge writes the null straight into a supposedly-never-null field:
    some call sites crash on the next read (e.g. ``blocked_by: null``
    breaks the next ``for dep in blocked_by``), others just quietly
    corrupt the stored record with a value that violates the schema until
    it's read again.

    Args:
        cmd: Command name to prefix onto the error message.
        patch: The JSON patch about to be merged.
        fields: Field names that must not be explicit null in ``patch``.

    Raises:
        failure_contract.FailureExit: If any of ``fields`` is present in
            ``patch`` with value ``None`` (state ``invalid``, exit 1).
    """
    nulled = sorted(f for f in fields if f in patch and patch[f] is None)
    if nulled:
        _die(
            f"[{cmd}] field(s) cannot be null: {', '.join(nulled)} "
            "— omit the field to leave it unchanged",
            state=TrackerState.INVALID,
        )


# ── I/O ───────────────────────────────────────────────────────────────────────


def load_items() -> list[BacklogItem]:
    """Load all backlog items from :func:`work_tracker_storage.items_file`."""
    return work_tracker_storage.load_items()


def save_items(items: list[BacklogItem]) -> None:
    """Atomically persist ``items`` to :func:`work_tracker_storage.items_file`."""
    work_tracker_storage.save_items(items)


def load_pending() -> list[PendingItem]:
    """Load all pending items from :func:`work_tracker_storage.pending_file`."""
    return work_tracker_storage.load_pending()


def save_pending(pending_items: list[PendingItem]) -> None:
    """Atomically persist ``pending_items`` to :func:`work_tracker_storage.pending_file`."""
    work_tracker_storage.save_pending(pending_items)


def load_archive() -> list[BacklogItem]:
    """Load all archived backlog items from :func:`work_tracker_storage.archive_file`."""
    return work_tracker_storage.load_archive()


def save_archive(items: list[BacklogItem]) -> None:
    """Atomically persist ``items`` to :func:`work_tracker_storage.archive_file`."""
    work_tracker_storage.save_archive(items)


def load_all_items() -> list[BacklogItem]:
    """Load all items across archive and live stores, with live items shadowing archive."""
    return work_tracker_storage.load_all_items()


@contextmanager
def backlog_lock(*, require_identity: bool = True) -> Iterator[None]:
    """Hold an exclusive lock over a mutating command's full read-modify-write cycle.

    ``require_identity=False`` is for snapshot reads: no machine id is
    resolved, so a broken id file cannot stop them.
    """
    with work_tracker_storage.backlog_lock(require_identity=require_identity):
        yield


MACHINE_ID_EXIT_CODE = 3


class TrackerState(StrEnum):
    """The failure states ``work_tracker.py`` can name in its footer.

    One member per distinct next step; the advice lives in :data:`_ADVICE`.
    ``interrupted`` and ``unclassified`` are the shared states every converted
    script carries. The migration-lock states are passthrough (handled by
    :func:`failure_contract.print_migration_lock_refusal`) and are not here.
    """

    INVALID = "invalid"
    WRONG_COMMAND = "wrong-command"
    ITEM_STATE = "item-state"
    ACCEPTANCE_FROZEN = "acceptance-frozen"
    OBE_BLOCKER = "obe-blocker"
    REVISION_CONFLICT = "revision-conflict"
    GATE_UNMET = "gate-unmet"
    GATE_SETUP = "gate-setup"
    VERIFIER = "verifier"
    CLAIM_COLLISION = "claim-collision"
    CYCLE = "cycle"
    COMMITTED_WORK = "committed-work"
    RETRY = "retry"
    MAIN_CHECKOUT = "main-checkout"
    MACHINE_ID = "machine-id"
    MACHINE_ID_UNREPAIRABLE = "machine-id-unrepairable"
    CONFIG = "config"
    STORE_UNREADABLE = "store-unreadable"
    RUN_APPEND_REFUSED = "run-append-refused"
    PUSH_FAILED = "push-failed"
    SENDBACK_UNRECORDED = "sendback-unrecorded"
    MERGE_CONFLICT = "merge-conflict"
    GIT_FAILED = "git-failed"
    DEST_EXISTS = "dest-exists"
    BASE_UNRESOLVABLE = "base-unresolvable"
    WORKTREE_ADD_TIMEOUT = "worktree-add-timeout"
    MARKER_WRITE_FAILED = "marker-write-failed"
    BOOTSTRAP_FAILED = "bootstrap-failed"
    USAGE = "usage"
    INTERRUPTED = "interrupted"
    UNCLASSIFIED = "unclassified"


_ADVICE: dict[TrackerState, str] = {
    TrackerState.INVALID: "correct the input named above and rerun",
    TrackerState.WRONG_COMMAND: "use the command named above instead",
    TrackerState.ITEM_STATE: (
        "the item is not in a status this command applies to — the message "
        "above names the right command, or says there is nothing to do"
    ),
    TrackerState.ACCEPTANCE_FROZEN: (
        "acceptance is frozen once work has started — only the operator may "
        "override (--operator-override)"
    ),
    TrackerState.OBE_BLOCKER: "reopen the OBE item first, or drop it from blocked_by",
    TrackerState.REVISION_CONFLICT: (
        "find the item's number in the dashboard above, then rerun with that "
        "number and its --if-rev"
    ),
    TrackerState.GATE_UNMET: (
        "record run evidence, then pass the gate; see the criteria above"
    ),
    TrackerState.GATE_SETUP: (
        "the gate does not cover acceptance — run gate-set with every "
        "acceptance text first"
    ),
    TrackerState.VERIFIER: (
        "an independent verifier must act — supply the verifier token, or have "
        "the verifier run gate-pass with its token"
    ),
    TrackerState.CLAIM_COLLISION: (
        "rerun with --force only on explicit user instruction, or have the "
        "claiming session release it"
    ),
    TrackerState.CYCLE: "remove the dependency that would create the cycle and rerun",
    TrackerState.COMMITTED_WORK: "commit or merge the item's local work first",
    TrackerState.RETRY: "retry — the store read or a concurrent change raced",
    TrackerState.MAIN_CHECKOUT: (
        "create the item's worktree and rerun start from inside it; --allow-main "
        "only if the user says so"
    ),
    TrackerState.MACHINE_ID: (
        "repair the machine id with `work_tracker.py machine-id --repair`, then "
        "rerun the command; never edit the id file by hand"
    ),
    TrackerState.MACHINE_ID_UNREPAIRABLE: (
        "the id file could not be repaired (permissions or ownership — see the "
        "message above); report it and stop, do not retry the repair"
    ),
    TrackerState.CONFIG: "fix the config file named above",
    TrackerState.STORE_UNREADABLE: (
        "stop and report the file and error above; do not edit, recreate or "
        "restore the store yourself"
    ),
    TrackerState.RUN_APPEND_REFUSED: (
        "the command already ran; report that its run evidence was not recorded, "
        "and do not rerun the command"
    ),
    TrackerState.PUSH_FAILED: (
        "the merge completed locally; push the branch separately, or fix the "
        "remote and push again (do not re-merge)"
    ),
    TrackerState.SENDBACK_UNRECORDED: (
        "report that the send-back was not recorded, and do not tell the worker "
        "about it"
    ),
    TrackerState.MERGE_CONFLICT: (
        "merge the integration branch into the item's branch, resolve and "
        "commit there, then rerun"
    ),
    TrackerState.GIT_FAILED: "fix the git error shown above, then rerun",
    TrackerState.DEST_EXISTS: worktree._ADVICE[worktree.WorktreeState.DEST_EXISTS],
    TrackerState.BASE_UNRESOLVABLE: worktree._ADVICE[
        worktree.WorktreeState.BASE_UNRESOLVABLE
    ],
    TrackerState.WORKTREE_ADD_TIMEOUT: worktree._ADVICE[
        worktree.WorktreeState.WORKTREE_ADD_TIMEOUT
    ],
    TrackerState.MARKER_WRITE_FAILED: worktree._ADVICE[
        worktree.WorktreeState.MARKER_WRITE_FAILED
    ],
    TrackerState.BOOTSTRAP_FAILED: worktree._ADVICE[
        worktree.WorktreeState.BOOTSTRAP_FAILED
    ],
    TrackerState.USAGE: (
        "name the command (or subcommand/argument) you meant; --help lists them"
    ),
    TrackerState.INTERRUPTED: "rerun if the interruption was not deliberate",
    TrackerState.UNCLASSIFIED: "stop and report the error above",
}


def _sweep_identity_problem() -> str | None:
    """Why the dead-claim sweep must be skipped, or None if it can run."""
    try:
        machine_id()
    except work_tracker_storage.MachineIdError as exc:
        return f"warning: dead-claim sweep skipped -- {exc}"
    return None


@contextmanager
def out_of_scope_lock() -> Iterator[None]:
    """Hold an exclusive lock over an out-of-scope command's read-modify-write cycle."""
    with work_tracker_storage.out_of_scope_lock():
        yield


def load_rev() -> int:
    """Read the current revision counter."""
    return work_tracker_storage.load_rev()


def bump_rev() -> int:
    """Increment and persist the revision counter."""
    return work_tracker_storage.bump_rev()


def _backup_before_bulk_delete(path: Path) -> None:
    """Snapshot a data file before a filter-based bulk deletion."""
    work_tracker_storage.backup_before_bulk_delete(path)


backup_before_bulk_delete = _backup_before_bulk_delete


# ── graph helpers ─────────────────────────────────────────────────────────────


def _priority_glyph(item: BacklogItem, color: bool) -> str:
    """Render the leading 2-char priority gutter for one dashboard line.

    Bold-red up-triangle for high, dim down-triangle for low, dim middle
    dot for normal/absent — keeps every line's tag column aligned and
    gives every row a mark instead of a blank hole.
    """
    p = item.get("priority")
    if p == "high":
        return _colorize("▲", _COLORS["prio_high"], color) + " "
    if p == "low":
        return _colorize("▽", _COLORS["prio_low"], color) + " "
    return _colorize("·", _COLORS["prio_low"], color) + " "


def _section_top(title: str, width: int = SECTION_WIDTH) -> str:
    """Render a section's top border with an embedded title."""
    return work_tracker_formatting.section_top(title, width)


def _section_bottom(width: int = SECTION_WIDTH) -> str:
    """Render a section's bottom border."""
    return work_tracker_formatting.section_bottom(width)


def _ellipsize(text: str, limit: int) -> str:
    """Truncate ``text`` to ``limit`` display chars with a trailing ``…``."""
    return work_tracker_formatting.ellipsize(text, limit)


def _project_divider(
    project: str,
    count: int,
    width: int = SECTION_WIDTH,
    color: bool = False,
) -> str:
    """Render a horizontal divider row for a project group within a section."""
    line = work_tracker_formatting.project_divider(project, count, width)
    return _colorize(line, _COLORS["dim"], color) if color else line


def _main_checkout_root_for_path(path: str) -> Path | None:
    """Main checkout root for one ``related_files`` path.

    The worker-eligibility boundary (:func:`item_target_repo`), so it is
    strict: the root is the main checkout's directory (via
    ``--git-common-dir``, so a worktree path names its repo). It resolves symlinks (including the final
    component), accepts future leaves by walking to their nearest existing
    ancestor, verifies containment in the discovered worktree, and fails
    closed whenever Git cannot provide both roots unambiguously.
    """
    try:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            return None
        canonical = candidate.resolve(strict=False)
        start: Path | None = None
        if canonical.is_dir():
            start = canonical
        elif canonical.is_file():
            start = canonical.parent
        else:
            for ancestor in canonical.parents:
                if ancestor.is_dir():
                    start = ancestor
                    break
    except (OSError, RuntimeError, ValueError):
        return None

    if start is None:
        return None

    result = cli_common.run_git(
        ["rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir"],
        cwd=start,
        timeout=5,
    )
    if result is None or result.returncode != 0:
        return None
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if len(lines) != 2:
        return None
    try:
        worktree_root = Path(lines[0]).resolve(strict=True)
        common_dir = Path(lines[1]).resolve(strict=False)
        canonical.relative_to(worktree_root)
    except (OSError, RuntimeError, ValueError):
        return None
    # Only a `.git` directory inside the main checkout names the repo by its
    # parent. A separate git dir (`--separate-git-dir`) or a bare repo's
    # parent is wherever the git data lives, so its name would let a listed
    # checkout past worker_unsafe_repos under another name.
    if common_dir.name != ".git":
        return None
    return common_dir.parent


def _repo_name_for_path(path: str) -> str | None:
    """Canonical repository name for one ``related_files`` path.

    The name of :func:`_main_checkout_root_for_path`'s root, or ``None`` when
    there is no root or it has no name (the filesystem root).
    """
    root = named_repo_root_for_path(path)
    return root.name if root is not None else None


def named_repo_root_for_path(path: str) -> Path | None:
    """:func:`_main_checkout_root_for_path`, refusing a root that has no name.

    Root-based callers refuse exactly what name-based ones do.
    """
    root = _main_checkout_root_for_path(path)
    return root if root is not None and root.name else None


def resolve_cli_repo_path(value: str) -> tuple[Path | None, str | None]:
    """Normalize and resolve a path-like CLI repository argument.

    Returns ``(main_checkout_root, None)``, or ``(None, reason)`` for blank,
    unknown tilde, or non-repository values. Bare repository names are handled
    by their own callers and are not resolved here.
    """
    if not value.strip():
        return None, f"{value!r} does not resolve to a repository's main checkout"
    try:
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = candidate.absolute()
    except (OSError, RuntimeError, ValueError) as exc:
        return None, f"cannot expand --repo path {value!r}: {exc}"
    root = named_repo_root_for_path(str(candidate))
    if root is None:
        return None, f"{value} does not resolve to a repository's main checkout"
    return root, None


def _is_serial_context_artifact(path: str) -> bool:
    """Whether a path is a mandated planning artifact, not a code target."""
    try:
        candidate = Path(path).resolve(strict=False)
        for domain in ("decisions", "plans"):
            artifact_root = agent_toolkit_paths.path_for(domain).resolve(strict=False)
            if candidate.is_relative_to(artifact_root):
                return True
    except (OSError, RuntimeError, ValueError, agent_toolkit_paths.LayoutError):
        return False
    return False


class BacklogConfigError(RuntimeError):
    """The backlog config file exists but cannot be trusted."""


@dataclass(frozen=True)
class BacklogConfig:
    """User settings for backlog routing, from ``<work-items>/config.json``."""

    worker_unsafe_repos: frozenset[str] = frozenset()
    """Repos a concurrent worker never takes items for (e.g. the harness's
    own repo, or a day-job repo with its own policy)."""
    land_allowed_repos: frozenset[str] = frozenset()
    """Repos ``foreman_land.py land`` may merge, push and clean up. Empty by
    default, so no repository may land until the operator lists it."""
    default_worker_kind: str | None = None
    """Harness a foreman worker launch uses when ``--kind`` is omitted; unset
    means ``pi``. The launcher, which owns the kind list, rejects unknown
    names."""
    default_worker_model: str | None = None
    """Model for a launch whose kind resolves to ``default_worker_kind``;
    never applied to any other kind."""


def backlog_config_path() -> Path:
    """Where :func:`load_backlog_config` reads from."""
    return agent_toolkit_paths.path_for("work-items") / "config.json"


def load_backlog_config(path: Path | None = None) -> BacklogConfig:
    """Read the backlog config; a missing file means no settings.

    A file that exists but is unreadable or malformed raises
    :class:`BacklogConfigError` rather than reading as empty: an empty
    ``worker_unsafe_repos`` makes every resolvable repo worker-safe, and an
    empty ``land_allowed_repos`` is the same key in the refuse-all direction,
    so a typo here must never fail open in either direction.
    """
    path = path if path is not None else backlog_config_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return BacklogConfig()
    except (OSError, UnicodeDecodeError) as exc:
        raise BacklogConfigError(f"cannot read {path}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BacklogConfigError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise BacklogConfigError(f"{path} must hold a JSON object")
    kind = _optional_config_name(data, "default_worker_kind", path)
    model = _optional_config_name(data, "default_worker_model", path)
    if model is not None and kind is None:
        raise BacklogConfigError(
            f"{path}: default_worker_model needs default_worker_kind; a model "
            "only ever applies to its configured kind"
        )
    return BacklogConfig(
        worker_unsafe_repos=_config_repo_names(data, "worker_unsafe_repos", path),
        land_allowed_repos=_config_repo_names(data, "land_allowed_repos", path),
        default_worker_kind=kind,
        default_worker_model=model,
    )


def _config_repo_names(data: dict[str, object], key: str, path: Path) -> frozenset[str]:
    """A config key holding a list of non-empty repository names (never null)."""
    repos = data.get(key, [])
    if not isinstance(repos, list) or not all(
        isinstance(repo, str) and repo for repo in repos
    ):
        raise BacklogConfigError(
            f"{path}: {key} must be a list of non-empty repo names"
        )
    return frozenset(repos)


def _optional_config_name(data: dict[str, object], key: str, path: Path) -> str | None:
    """A config value that is absent, or a non-empty string (never null)."""
    if key not in data:
        return None
    value = data[key]
    if not isinstance(value, str) or not value:
        raise BacklogConfigError(f"{path}: {key} must be a non-empty string")
    return value


def _item_single_target[T](
    item: Mapping[str, object], resolve: Callable[[str], T | None]
) -> tuple[T | None, str | None]:
    """The one value ``resolve`` maps every target ``related_files`` path to.

    Returns ``(value, None)``, or ``(None, reason)`` whenever the answer is not
    a single certain value. Planning artifacts under the registered decisions
    and plans domains are skipped; every other path must be absolute and resolve.
    """
    related = item.get("related_files")
    if not isinstance(related, list) or not related:
        return None, "related_files must name at least one repository path"

    repositories: set[T] = set()
    for entry in related:
        if not isinstance(entry, dict):
            return None, "related_files contains a malformed entry"
        path = entry.get("path")
        if not isinstance(path, str) or not path or not Path(path).is_absolute():
            return None, "related_files paths must be non-empty absolute strings"
        if _is_serial_context_artifact(path):
            continue
        repo = resolve(path)
        if repo is None:
            return None, f"cannot resolve related_files path to one repository: {path}"
        repositories.add(repo)

    if not repositories:
        return None, "related_files must name at least one target repository path"
    if len(repositories) != 1:
        return None, "related_files resolve to multiple repositories"
    return next(iter(repositories)), None


def item_target_repo(item: Mapping[str, object]) -> tuple[str | None, str | None]:
    """The one repository name an item's ``related_files`` resolve to.

    Returns ``(repo, None)``, or ``(None, reason)`` whenever the answer is not
    a single certain repo. Two checkouts that share a directory name count as
    one repo here; :func:`item_target_root` tells them apart.
    """
    return _item_single_target(item, _repo_name_for_path)


def item_target_root(item: Mapping[str, object]) -> tuple[Path | None, str | None]:
    """The one main checkout root an item's ``related_files`` resolve to.

    Same rules and reasons as :func:`item_target_repo`, but keyed by the
    root's path, so same-named checkouts at different paths stay distinct.
    """
    return _item_single_target(item, named_repo_root_for_path)


def worker_safety(
    item: Mapping[str, object], *, config: BacklogConfig | None = None
) -> tuple[bool, str | None]:
    """Whether a worker may take this item, and why not when it may not.

    Safe iff the item has not opted out (``no_worker``), its
    ``related_files`` resolve to exactly one repository, and that repository
    is not listed in the config's ``worker_unsafe_repos``. The slug is never
    consulted. Anything uncertain is unsafe.
    """
    if item.get("no_worker"):
        reason = item.get("no_worker_reason")
        return False, (
            str(reason)
            if isinstance(reason, str) and reason.strip()
            else "item opted out of worker delegation"
        )
    repo, reason = item_target_repo(item)
    if repo is None:
        return False, reason
    settings = config if config is not None else load_backlog_config()
    if repo in settings.worker_unsafe_repos:
        return False, (
            f"{repo} is listed in worker_unsafe_repos ({backlog_config_path()}), "
            "so no worker takes its items"
        )
    return True, None


def _blocker_check_reminder(
    items: list[BacklogItem],
    exclude_slug: str | None,
    *,
    cmd: str,
    err: TextIO | None = None,
    quiet: bool = False,
) -> None:
    """Print a one-line stderr reminder to check for blocker relationships.

    Fires after a successful ``add``/``pending add`` when other READY or
    IN PROGRESS items exist — under ``--full`` the dashboard above already
    printed them; the reminder names ``render`` for the default compact
    output. No matching heuristic; the caller (human or agent) makes the
    judgment call.

    Args:
        items: The current backlog items.
        exclude_slug: Slug to omit from the candidate count (typically the
            item that was just added), or ``None`` if nothing to exclude.
        cmd: Command name to prefix onto the reminder.
        err: Stream to print to; defaults to ``sys.stderr``.
        quiet: Suppress the reminder (combined with :func:`_agent_quiet`).
    """
    if err is None:
        err = sys.stderr
    in_progress, ready, _, _, _ = _render_order(items)
    candidates = [i for i in in_progress + ready if i["id"] != exclude_slug]
    if not candidates:
        return
    cli_common.qprint(
        f"[{cmd}] check the READY/IN PROGRESS items "
        "(run render, or see the dashboard above with --full) "
        "for blocker relationships",
        quiet=(quiet or _agent_quiet()),
        file=err,
    )


def _load_out_of_scope_index() -> dict[str, dict[str, object]]:
    """Load the out-of-scope concept index, or ``{}`` if it doesn't exist yet."""
    return work_tracker_storage.load_out_of_scope_index()


load_out_of_scope_index = _load_out_of_scope_index


def _save_out_of_scope_index(index: dict[str, dict[str, object]]) -> None:
    """Atomically persist the out-of-scope concept index."""
    work_tracker_storage.save_out_of_scope_index(index)


save_out_of_scope_index = _save_out_of_scope_index


def _out_of_scope_md_path(slug: str) -> Path:
    """Path to a concept's freeform-reason markdown file."""
    return work_tracker_storage.out_of_scope_md_path(slug)


out_of_scope_md_path = _out_of_scope_md_path


def _out_of_scope_check_reminder(
    cmd: str, *, err: TextIO | None = None, quiet: bool = False
) -> None:
    """Print a one-line stderr reminder about rejected concepts on file.

    Fires after a successful ``add``/``pending add`` when at least one
    rejected concept is on file. No matching heuristic, same as
    :func:`_blocker_check_reminder` -- the caller (human or agent) makes the
    judgment call.

    Args:
        cmd: Command name to prefix onto the reminder.
        err: Stream to print to; defaults to ``sys.stderr``.
        quiet: Suppress the reminder (combined with :func:`_agent_quiet`).
    """
    if err is None:
        err = sys.stderr
    index = _load_out_of_scope_index()
    if not index:
        return
    cli_common.qprint(
        f"[{cmd}] {len(index)} rejected concept(s) on file — "
        "'out-of-scope list' shows the slugs; 'out-of-scope show <slug>' gives "
        "the reason; if one matches, mention it to the user as context, not "
        "as a reason to drop or pause this request",
        quiet=(quiet or _agent_quiet()),
        file=err,
    )


# ── render ────────────────────────────────────────────────────────────────────


def _pending_suffix(item: dict[str, object], color: bool) -> str:
    """Render a pending item's line suffix: reply marker, then one date note.

    ``due`` wins over ``sent_at``, which wins over ``created``: a due date
    counts down, a send date is the real wait (or, once a reply is in, just
    its age), and an item with neither only knows when it was created -- not
    when the ask went out -- so it never claims a wait. A present field with
    an invalid date drops the note rather than falling through.
    """
    replied = item.get("status") == "reply_received"
    marker = (
        " " + _colorize("reply received", _COLORS["pending"], color) if replied else ""
    )
    due, sent_at = item.get("due"), item.get("sent_at")
    note = None
    if due is not None:
        age = _age_days(cast(str, due))
        if age is not None:
            if age < 0:
                note = f"due in {-age}d"
            elif age == 0:
                note = "due today"
            else:
                note = f"overdue {age}d"
    elif sent_at is not None:
        age = _age_days(cast(str, sent_at))
        if age is not None:
            note = f"sent {age}d ago" if replied else f"waiting {age}d"
    else:
        age = _age_days(cast(str, item.get("created", "")))
        if age is not None:
            note = f"created {age}d ago"
    return marker + (f" ({note})" if note else "")


def _gate_suffix(item: dict[str, object], color: bool) -> str:
    """Render a trailing marker for an item whose gate blocks completion.

    Without this, an item refused by :func:`_gate_block_message` looks
    identical to any other item on the dashboard until someone actually
    runs ``approve``/``done`` and hits the refusal.
    """
    gate = cast(dict[str, object] | None, item.get("gate"))
    if not _gate_blocks(gate):
        return ""
    return " " + _colorize("\U0001f512 gate", _COLORS["warn"], color)


def _in_progress_suffix(item: dict[str, object], color: bool) -> str:
    """Render gate suffix and claimed harness tag for in-progress items."""
    res = _gate_suffix(item, color)
    claim = cast(dict[str, object] | None, item.get("claimed_by"))
    if isinstance(claim, dict):
        harness = claim.get("harness")
        if harness and str(harness).strip():
            res += f" [{str(harness).strip()}]"
    return res


# ── adversarial-review backend health ────────────────────────────────
#
# Two read-only evidence sources feed one alert path:
#
# * backend_calls.jsonl -- one row per attempt, carrying a caller/mode/budget
#   (written by llm_backends at its single write site). This facet windows
#   per (backend, caller): it warns when one caller's success rate on a
#   backend over its last _HEALTH_WINDOW attempts falls below
#   _HEALTH_FAILURE_RATE, and names that caller, so a failing recap is not
#   reported as a failing review. Rows without a caller, or older than
#   _HEALTH_REVIEW_MAX_AGE_SECONDS, are not counted.
# * timing.jsonl ($XDG_STATE_HOME/agent-toolkit/timing.jsonl, written by
#   cli_common.timing_span) -- per-candidate "backend" spans joined by
#   trace_id to their "command" span, which names the caller. The review
#   facet scopes every sample to adversarial_review's own "review" command, so
#   fast recap calls can no longer dilute a review failure, and adds a p90
#   wall-time comparison against that backend's own earlier attempts. Both
#   review signals read only attempts from the last
#   _HEALTH_REVIEW_MAX_AGE_SECONDS: a backend demoted to last in rotation can
#   go days without a new attempt, and evidence that old says nothing about
#   present health.
#
# Both reads are bounded tails, and neither source can raise into the render:
# a missing, unreadable, non-regular or malformed log degrades to "no warning
# from that source". No new data, no daemon, no stored state.

_HEALTH_TAIL_BYTES = 256 * 1024
_HEALTH_WINDOW = 20
_HEALTH_FAILURE_RATE = 0.5

# Review-scoped evidence. One sample is one "backend" span -- a single
# candidate-model call attempt -- so a review that skipped through its pool
# contributes several, which is why the line says "review attempts", never
# "reviews".
_HEALTH_TIMING_TAIL_BYTES = 4 * 1024 * 1024
_HEALTH_REVIEW_WINDOW = 10
_HEALTH_REVIEW_MIN = 5
# How long a review attempt counts as evidence. A backend demoted to last in
# rotation can go days without a new attempt, so without an age bound its
# all-failure window never rolls over and a recovered backend keeps warning.
# It bounds both review signals, so the p90 comparison needs 20 attempts inside
# this window -- a backend reviewed less than ~20 times a day loses that signal.
_HEALTH_REVIEW_MAX_AGE_SECONDS = 24 * 60 * 60
_HEALTH_LATENCY_FLOOR_SECONDS = 120.0
_HEALTH_LATENCY_FACTOR = 2.0

# Only these records carry what the review facet reads; everything else in the
# log is skipped before ``json.loads``. Both spacings are accepted so a compact
# writer cannot silently disable the facet.
_HEALTH_TIMING_MARKERS: tuple[bytes, ...] = tuple(
    marker
    for _span_name in (b"backend", b"command")
    for marker in (b'"name": "%s"' % _span_name, b'"name":"%s"' % _span_name)
)


def _read_log_tail(path: Path, max_bytes: int) -> bytes:
    """Read at most the last ``max_bytes`` of ``path``, never the whole file.

    Opens non-blocking and requires a regular file first: a FIFO or device
    left at a log path must not block a render that only wanted telemetry. A
    read that starts mid-record drops the partial first line, and a window too
    small to hold one full line yields nothing rather than a fragment.
    """
    return cli_common.read_regular_file_tail(path, max_bytes)


def _finite_duration(value: object) -> float | None:
    """``value`` as a finite, non-negative float, or ``None`` when unusable."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        duration = float(value)
    except OverflowError:  # a huge JSON integer
        return None
    if not math.isfinite(duration) or duration < 0.0:
        return None
    return duration


def _p90(values: list[float]) -> float:
    """Nearest-rank 90th percentile (the ``ceil(0.9n)``-th smallest value)."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.9 * len(ordered)) - 1)]


def _clean_snippet(text: str) -> str:
    """Collapse whitespace and drop non-printable characters from a snippet."""
    return "".join(c for c in " ".join(text.split()) if c.isprintable())


def _top_error_snippet(window: list[tuple[str, str | None]]) -> str | None:
    """Most common non-empty snippet among ``window``'s failing attempts."""
    snippets = [s for outcome, s in window if outcome in ("timeout", "error") and s]
    if not snippets:
        return None
    [(top, _)] = Counter(snippets).most_common(1)
    return _ellipsize(top, 50)


def _health_now() -> datetime:
    """Current time for the review evidence window; patched in tests."""
    return datetime.now(UTC)


def _fresh_review_start(started: object, since: datetime) -> datetime | None:
    """``started`` as an aware datetime when it is at or after ``since``.

    ``None`` for anything unusable -- a missing, malformed or nonsensical
    timestamp is no evidence either way, and it must not reach
    ``_review_health_lines``'s outer guard, which would blank every backend's
    lines. Parse and comparison share one guard because an aware comparison
    can raise ``OverflowError`` on a timestamp near ``datetime.min``/``max``
    with a non-zero offset.
    """
    try:
        parsed = work_tracker_storage.parse_journal_ts(started)
        fresh = parsed is not None and parsed >= since
    except Exception:  # noqa: BLE001 — an unusable timestamp is no evidence
        return None
    return parsed if fresh else None


def _review_attempts(since: datetime) -> dict[str, list[tuple[float, bool]]]:
    """Per-backend adversarial_review review attempts, oldest first.

    One entry per ``backend`` span inside a trace whose ``command`` span is
    adversarial_review's ``review`` command, as ``(wall_seconds, succeeded)``, and
    only for spans that started at or after ``since`` -- older attempts are not
    evidence of present health. Spans are appended when they finish, so file
    order is completion order; ordering by the parsed start instant (never the
    raw text, whose lexicographic order stops matching chronology as soon as
    two records carry different UTC offsets) restores attempt order.
    Read-only and never raising -- an unusable log yields nothing.
    """
    try:
        raw = _read_log_tail(cli_common.timing_log_path(), _HEALTH_TIMING_TAIL_BYTES)
    except Exception:  # noqa: BLE001 — health check must never raise
        return {}
    if not raw:
        return {}

    commands: dict[str, tuple[str, str]] = {}
    rows: dict[str, list[tuple[str, float, bool, str]]] = {}
    for line in raw.splitlines():
        if not any(marker in line for marker in _HEALTH_TIMING_MARKERS):
            continue
        try:
            record = json.loads(line)
        except Exception:  # noqa: BLE001 — per-line parse boundary
            continue
        if not isinstance(record, dict):
            continue
        trace = record.get("trace_id")
        if not isinstance(trace, str):
            continue
        if record.get("name") == "command":
            script = record.get("script")
            command = record.get("command")
            if isinstance(script, str) and isinstance(command, str):
                commands[trace] = (script, command)
            continue
        backend = record.get("backend")
        duration = _finite_duration(record.get("duration_seconds"))
        started = record.get("started_at")
        if not isinstance(backend, str) or duration is None:
            continue
        if not isinstance(started, str):
            continue
        label = _clean_snippet(backend)
        if not label:
            continue
        rows.setdefault(trace, []).append(
            (label, duration, record.get("outcome") == "success", started)
        )

    samples: dict[str, list[tuple[datetime, float, bool]]] = {}
    for trace, spans in rows.items():
        if commands.get(trace) != ("adversarial_review", "review"):
            continue
        for label, duration, succeeded, started in spans:
            fresh = _fresh_review_start(started, since)
            if fresh is None:
                continue
            samples.setdefault(label, []).append((fresh, duration, succeeded))
    return {
        backend: [
            (duration, succeeded) for _started, duration, succeeded in sorted(spans)
        ]
        for backend, spans in samples.items()
    }


def _review_health_lines(color: bool) -> list[str]:
    """Review-scoped warning lines: failure rate, then p90 latency drift.

    Scoped to adversarial_review's own ``review`` command, which is what stops
    fast recap successes from diluting a review failure. Only attempts inside
    ``_HEALTH_REVIEW_MAX_AGE_SECONDS`` count, so a backend whose failures are
    all stale reports nothing. Two independent signals per backend, either of
    which may fire on its own; never raises.
    """
    try:
        since = _health_now() - timedelta(seconds=_HEALTH_REVIEW_MAX_AGE_SECONDS)
        attempts = _review_attempts(since)
    except Exception:  # noqa: BLE001 — health check must never raise
        return []

    lines: list[str] = []
    for backend, samples in attempts.items():
        window = samples[-_HEALTH_REVIEW_WINDOW:]
        if len(window) < _HEALTH_REVIEW_MIN:
            continue
        successes = sum(1 for _duration, ok in window if ok)
        if successes / len(window) < _HEALTH_FAILURE_RATE:
            percent = round(successes / len(window) * 100)
            lines.append(
                f"{_colorize('⚠️ ', _COLORS['warn'], color)}"
                f"adversarial-review: {backend} {percent}% success "
                f"({successes}/{len(window)} review attempts)"
            )
        if len(samples) < 2 * _HEALTH_REVIEW_WINDOW:
            continue
        recent = _p90([duration for duration, _ok in samples[-_HEALTH_REVIEW_WINDOW:]])
        baseline = _p90(
            [
                duration
                for duration, _ok in samples[
                    -2 * _HEALTH_REVIEW_WINDOW : -_HEALTH_REVIEW_WINDOW
                ]
            ]
        )
        if recent >= max(
            _HEALTH_LATENCY_FLOOR_SECONDS, _HEALTH_LATENCY_FACTOR * baseline
        ):
            lines.append(
                f"{_colorize('⚠️ ', _COLORS['warn'], color)}"
                f"adversarial-review: {backend} p90 {recent:.0f}s vs "
                f"{baseline:.0f}s baseline (last {_HEALTH_REVIEW_WINDOW} attempts)"
            )
    return lines


def _backend_health_warnings(color: bool) -> list[str]:
    """Backend-health warning lines for the dashboard render.

    Read-only; never raises, never writes. Two sources behind one alert path:
    ``backend_calls.jsonl`` (each caller's per-backend success rate) and
    ``timing.jsonl`` (adversarial_review's own review attempts -- failure rate
    and p90 latency against that backend's earlier attempts). Each source
    degrades on its own, so the call-log lines still print when the timing log
    is missing, unreadable or unusable. ``"skipped"`` records in the call log
    are decision markers, not call attempts, and are dropped; labels are
    cleaned before they can reach a printed line.

    Call-log lines are counted and quoted per ``caller`` (``<script>:<cmd>``)
    and name it: one pooled line under one caller's label misattributed every
    other caller's failures and quoted their error as its own. Rows with no
    caller predate the field -- every writer has set it since -- and cannot be
    attributed, so they are not counted.
    """
    lines = _review_health_lines(color)

    try:
        path = agent_toolkit_paths.path_for("backend-log")
        raw = _read_log_tail(path, _HEALTH_TAIL_BYTES)
    except Exception:  # noqa: BLE001 — health check must never raise
        return lines

    # The review lines' age limit: a caller that runs rarely has no newer calls
    # to push an old failure out of its own window, so without it one failed
    # probe would warn on every render until the log tail rolled past it.
    since = _health_now() - timedelta(seconds=_HEALTH_REVIEW_MAX_AGE_SECONDS)
    attempts: dict[tuple[str, str], list[tuple[str, str | None]]] = {}
    for entry in raw.decode("utf-8", errors="replace").splitlines():
        if not entry.strip():
            continue
        try:
            record = json.loads(entry)
        except Exception:  # noqa: BLE001 — per-line parse boundary
            continue
        if not isinstance(record, dict):
            continue
        backend = record.get("backend")
        outcome = record.get("outcome")
        if not isinstance(backend, str) or not isinstance(outcome, str):
            continue
        if outcome not in ("success", "timeout", "error"):
            continue
        fresh = _fresh_review_start(record.get("ts"), since)
        if fresh is None:
            continue
        now = _health_now()
        if fresh > now:
            continue
        backend = _clean_snippet(backend)
        if not backend:
            continue
        error_kind = record.get("error_kind")
        caller = record.get("caller")
        caller = _clean_snippet(caller) if isinstance(caller, str) else ""
        if not backend or not caller:
            continue
        if (
            outcome == "error"
            and error_kind == "quota"
            and caller != "adversarial_review:probe"
        ):
            continue
        snippet = record.get("error_snippet")
        if isinstance(snippet, str) and snippet:
            snippet = _clean_snippet(snippet) or None
        else:
            snippet = None
        attempts.setdefault((caller, backend), []).append((outcome, snippet))

    try:
        quota_health = llm_backends._quota_health_backends(now=_health_now())
    except Exception:  # noqa: BLE001 — quota evidence never aborts render
        quota_health = {}
    for backend, last_failed in quota_health.items():
        backend = _clean_snippet(backend)
        if not backend:
            continue
        stamp = (
            last_failed.astimezone(UTC)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
        lines.append(
            f"{_colorize('⚠️ ', _COLORS['warn'], color)}"
            f"{backend} quota; last failed {stamp}"
        )

    for (caller, backend), records in attempts.items():
        window = records[-_HEALTH_WINDOW:]
        total = len(window)
        successes = sum(1 for outcome, _ in window if outcome == "success")
        if total == 0 or successes / total >= _HEALTH_FAILURE_RATE:
            continue
        percent = round(successes / total * 100)
        line = (
            f"{_colorize('⚠️ ', _COLORS['warn'], color)}"
            f"{backend} {percent}% success for {caller} ({successes}/{total} calls)"
        )
        top_snippet = _top_error_snippet(window)
        if top_snippet is not None:
            line += f' — "{top_snippet}"'
        lines.append(line)
    return lines


def render(
    items: list[BacklogItem] | None = None,
    pending_items: list[PendingItem] | None = None,
    *,
    out: TextIO | None = None,
    err: TextIO | None = None,
    rev: int | None = None,
    dispatch: bool = False,
) -> None:
    """Render the full dashboard: pending items, then the five backlog sections.

    Pure render — no writes, no other side effects — with one exception:
    when ``dispatch`` is true, a recap-regen child may be spawned (fully
    detached; never blocks) after everything has printed. Loads current
    state from disk for any of ``items``/``pending_items``/``rev`` left as
    ``None``, so callers that already hold the data in memory (e.g. inside
    a lock) can pass it through instead of re-reading.

    Args:
        items: Backlog items to render, or ``None`` to load from disk.
        pending_items: Pending items to render, or ``None`` to load from
            disk.
        out: Stream for the dashboard body; defaults to ``sys.stdout``.
        err: Stream for the trailing ``item-map:`` line; defaults to
            ``sys.stderr``.
        rev: Revision to report in the ``item-map:`` line, or ``None`` to
            load the current one from disk.
        dispatch: Whether to check for and spawn a detached recap-regen
            child after rendering. Callers still holding :func:`backlog_lock`
            must leave this ``False`` (the default) and run the check
            themselves after releasing it — see :func:`_maybe_dispatch_recap_regen`.
    """
    if out is None:
        out = sys.stdout
    if err is None:
        err = sys.stderr

    if items is None:
        items = load_items()
    if pending_items is None:
        pending_items = load_pending()
    if rev is None:
        rev = load_rev()

    index = build_index(items)
    pending_index = {p["id"]: p for p in pending_items}
    buckets = _render_order(items)
    in_progress, ready, blocked, in_review, done = buckets
    current_fingerprint = _board_fingerprint(items, pending_items)
    pending_ordered = _pending_render_order(pending_items)
    ordered: list[BacklogItem | PendingItem] = _concat_order(pending_ordered, buckets)

    color = _use_color(out)
    for line in _backend_health_warnings(color):
        print(line, file=out)

    if not ordered:
        print("(backlog is empty)", file=out)
        print(
            "To add your first item, tell your agent what you want done, for "
            'example: "Add a backlog item: fix the typo in README.md"',
            file=out,
        )
        for line in _recap_section_lines(color, current_fingerprint) or []:
            print(line, file=out)
        if not _agent_quiet():
            print(f"item-map: rev={rev}", file=err)
        if dispatch:
            _maybe_dispatch_recap_regen(current_fingerprint)
        return

    pending_id_set = {p["id"] for p in pending_items}

    # Pre-assign all numbers so blocked-by annotations can reference any item
    slug_to_num = {item["id"]: n + 1 for n, item in enumerate(ordered)}
    item_map = {
        n + 1: (
            f"pending:{item['id']}"
            if item["id"] in pending_id_set
            else f"backlog:{item['id']}"
        )
        for n, item in enumerate(ordered)
    }

    sections: list[list[str]] = []

    def add_section(
        title: str,
        section_items: Sequence[BacklogItem | PendingItem],
        show_blockers: bool = False,
        show_age: bool = False,
        color_code: str | None = None,
        summary_key: str = "summary",
        show_category: bool = True,
        line_suffix: Callable[[dict[str, object], bool], str] | None = None,
        show_priority: bool = False,
        group_by_project: bool = False,
    ) -> None:
        """Append one rendered section (with its border) to ``sections``."""
        if not section_items:
            return
        frame_code = _COLORS.get(color_code) if color_code else None
        top = (
            _colorize(_section_top(title), frame_code, color)
            if frame_code
            else _section_top(title)
        )
        bottom = (
            _colorize(_section_bottom(), frame_code, color)
            if frame_code
            else _section_bottom()
        )
        lines = [top]
        current_project: str | None = None
        project_counts: dict[str, int] = {}
        if group_by_project:
            for item in section_items:
                p = work_tracker_formatting.slug_group(item["id"])
                project_counts[p] = project_counts.get(p, 0) + 1

        for item in section_items:
            if group_by_project:
                proj = work_tracker_formatting.slug_group(item["id"])
                if proj != current_project:
                    current_project = proj
                    if proj:
                        lines.append(
                            _project_divider(proj, project_counts[proj], color=color)
                        )

            item_d = cast(dict[str, object], item)
            n = slug_to_num[item["id"]]
            badge = (
                _priority_glyph(cast(BacklogItem, item), color) if show_priority else ""
            )
            tag = (
                _category_tag(cast(str, item_d.get("category", "")))
                if show_category
                else ""
            )
            line = (
                f"│  {n:2}  {_colorize(item['id'], _COLORS['dim'], color)}  "
                f"{badge}{tag}{item_d.get(summary_key, '')}"
            )
            if line_suffix:
                line += line_suffix(item_d, color)
            if show_age:
                age = _age_days(cast(str, item_d.get("updated", "")))
                if age is not None:
                    line += f" · {age}d"
                    if age > STALE_DAYS:
                        line += " " + _colorize("⚠️", _COLORS["warn"], color)
            lines.append(line)
            if show_blockers:
                eff = effective_blockers(cast(BacklogItem, item), index)
                if eff:
                    parts = []
                    for i, slug in enumerate(eff):
                        dep = index.get(slug)
                        dep_summary_key = "summary"
                        if dep is None:
                            dep = pending_index.get(slug)
                            dep_summary_key = "description"
                        dep_n = slug_to_num.get(slug)
                        ref = f"#{dep_n} {slug}" if dep_n else slug
                        if i == 0 and dep:
                            hint = dep.get(dep_summary_key, "")[:55]
                            parts.append(f"{ref} ({hint})")
                        else:
                            parts.append(ref)
                    lines.append(f"│      ↳ blocked by: {', '.join(parts)}")
        lines.append(bottom)
        sections.append(lines)

    add_section(
        "PENDING",
        pending_ordered,
        color_code="pending",
        summary_key="description",
        show_category=False,
        line_suffix=_pending_suffix,
    )
    add_section(
        "IN PROGRESS",
        in_progress,
        show_blockers=True,
        show_age=True,
        show_priority=True,
        color_code="in_progress",
        line_suffix=_in_progress_suffix,
    )
    add_section(
        "READY",
        ready,
        show_priority=True,
        color_code="ready",
        line_suffix=_gate_suffix,
        group_by_project=True,
    )
    add_section(
        "BLOCKED",
        blocked,
        show_blockers=True,
        show_age=True,
        show_priority=True,
        color_code="blocked",
        line_suffix=_gate_suffix,
        group_by_project=True,
    )
    add_section(
        "IN REVIEW",
        in_review,
        show_age=True,
        show_priority=True,
        color_code="in_review",
        line_suffix=_gate_suffix,
    )
    add_section("DONE", done, color_code="done")

    recap_lines = _recap_section_lines(color, current_fingerprint)
    if recap_lines:
        sections.append(recap_lines)

    for i, section_lines in enumerate(sections):
        if i > 0:
            print(file=out)
        for line in section_lines:
            print(line, file=out)

    if not _agent_quiet():
        map_str = ",".join(f"{n}={tag}" for n, tag in item_map.items())
        print(f"item-map: rev={rev} {map_str}", file=err)

    if dispatch:
        _maybe_dispatch_recap_regen(current_fingerprint)


# ── recap: event journal ────────────────────────────────────────────────────


def _journal_entry(
    cmd: str,
    kind: str,
    rev: int,
    *,
    slug: str | None = None,
    summary: str | None = None,
    from_status: str | None = None,
    to_status: str | None = None,
    fields: list[str] | None = None,
    feedback: str | None = None,
    count: int | None = None,
    wait_seconds: float | None = None,
    detail: str | None = None,
    diagnostic: bool | None = None,
    round: int | None = None,
) -> dict[str, object]:
    """Build one journal entry: a fixed envelope plus structured optionals."""
    return work_tracker_storage.journal_entry(
        cmd,
        kind,
        rev,
        slug=slug,
        summary=summary,
        from_status=from_status,
        to_status=to_status,
        fields=fields,
        feedback=feedback,
        count=count,
        wait_seconds=wait_seconds,
        detail=detail,
        diagnostic=diagnostic,
        round=round,
    )


journal_entry = _journal_entry


def append_journal_event(entry: dict[str, object], *, verbose: bool = False) -> None:
    """Append one event to the journal, best-effort."""
    work_tracker_storage.append_journal_event(entry, verbose=verbose)


def _parse_journal_ts(raw: object) -> datetime | None:
    """Parse a journal entry's ``ts`` field into an aware UTC ``datetime``."""
    return work_tracker_storage.parse_journal_ts(raw)


parse_journal_ts = _parse_journal_ts


# ── run evidence (runs.jsonl sidecar) ──────────────────────────────────────


def load_runs(item: str | None = None) -> list[RunRecord]:
    """Load run-evidence rows from :func:`work_tracker_storage.runs_file`, optionally for one item."""
    return work_tracker_storage.load_runs(item)


def write_runs_file(runs: Sequence[RunRecord]) -> None:
    """Atomically rewrite :func:`work_tracker_storage.runs_file` with ``runs`` (one JSON line each)."""
    work_tracker_storage.write_runs_file(runs)


def append_run_record(record: RunRecord) -> bool:
    """Append one run-evidence row to :func:`work_tracker_storage.runs_file` (best-effort)."""
    return work_tracker_storage.append_run_record(record)


def read_journal_entries(
    within_hours: float | None = None, *, verbose: bool = False
) -> list[dict[str, object]]:
    """Read journal entries, optionally filtered to the last ``within_hours``."""
    return work_tracker_storage.read_journal_entries(within_hours, verbose=verbose)


def _journal_last_entry_within(hours: float) -> bool:
    """Cheap pre-spawn check: does the journal's last entry fall within ``hours``?"""
    return work_tracker_storage.journal_last_entry_within(hours)


journal_last_entry_within = _journal_last_entry_within


def _journal_last_entry_age_seconds() -> float | None:
    """Age in seconds of the journal's last entry (None if empty/unreadable)."""
    return work_tracker_storage.journal_last_entry_age_seconds()


journal_last_entry_age_seconds = _journal_last_entry_age_seconds


# ── recap: cache + dispatch ─────────────────────────────────────────────────


def _recap_disabled() -> bool:
    """Kill-switch: checked both before dispatching a regen and at display time."""
    return _env("WORK_TRACKER_RECAP_DISABLE") == "1"


def _load_recap_cache() -> dict[str, object] | None:
    """Load ``recap-cache.json``, or ``None`` if missing/corrupt/malformed."""
    return work_tracker_storage.load_recap_cache()


load_recap_cache = _load_recap_cache


def _save_recap_cache(backend: str, text: str, board_fingerprint: str) -> None:
    """Atomically persist a recap result."""
    work_tracker_storage.save_recap_cache(backend, text, board_fingerprint)


save_recap_cache = _save_recap_cache


def _recap_cache_age_seconds(cache: dict[str, object]) -> float | None:
    """Seconds since ``cache`` was generated, or ``None`` if its timestamp is unusable."""
    ts = _parse_journal_ts(cache.get("generated_at"))
    if ts is None:
        return None
    return (datetime.now(UTC) - ts).total_seconds()


@contextmanager
def _regen_lock(*, blocking: bool) -> Iterator[bool]:
    """Hold :func:`work_tracker_storage.recap_regen_lock_file`, yielding whether it was acquired.

    Non-blocking mode (used by the detached regen child) yields ``False``
    immediately if another regen is already in flight instead of waiting —
    flock releases on process death, so a killed regen never leaves a stuck
    lock. Blocking mode (used by the synchronous ``recap`` subcommand) waits
    for that in-flight regen to finish and always yields ``True``.
    """
    with migration_lock.shared("recap"):
        regen_lock = work_tracker_storage.recap_regen_lock_file()
        regen_lock.parent.mkdir(parents=True, exist_ok=True)
        with open(regen_lock, "w") as f:
            try:
                fcntl.flock(
                    f, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
                )
            except OSError:
                # Only the non-blocking caller has a benign "skip this regen"
                # outcome: it is the detached child (or a mutation path that
                # must not fail over a recap), and skipping is safe. A blocking
                # caller must never proceed unlocked, and ``cmd_recap`` ignores
                # the yielded value, so the failure has to propagate there.
                if blocking:
                    raise
                yield False
                return
            migration_lock.note_store_lock_acquired()
            try:
                yield True
            finally:
                migration_lock.note_store_lock_released()
                fcntl.flock(f, fcntl.LOCK_UN)


def _maybe_dispatch_recap_regen(fingerprint: str | None = None) -> None:
    """Spawn a detached recap-regen child if it looks worth refreshing.

    ``fingerprint`` lets a caller pass a board fingerprint it already
    computed from the items it has loaded (``render`` has one from the
    board it just rendered) so this freshness check need not reload the
    whole store to recompute it. When omitted, the live fingerprint is
    computed here.

    Never blocks and never calls a backend itself — this only decides
    whether to spawn ``_internal-regen`` as a fully detached child process.
    Must be called *after* releasing :func:`backlog_lock`; a 60s backend
    call made while holding it would stall every concurrent mutation and
    the agent ``render``-before-``--if-rev`` flow.

    A cache within :data:`RECAP_TTL_SECONDS` is only skipped if its board
    fingerprint still matches the live board -- a mutation that lands
    mid-TTL (e.g. a ``start``/``done`` right after a regen) must not have
    to wait out the rest of the window before a refresh is even considered.

    The quiet-journal check runs first, before touching the fingerprint:
    it's a cheap last-line-of-the-journal read, versus the fingerprint's
    full load-items-and-hash, and a mismatch during a quiet journal window
    (e.g. a cross-machine sync landed a cache from elsewhere with no local
    journal activity) would otherwise pay that cost only to bail out anyway
    on the very next check.

    Each spawn is only a *potential* regen: the spawned ``_internal-regen``
    child sleeps :data:`RECAP_DEBOUNCE_SECONDS` and then skips its backend
    call if a newer mutation has since written a journal line (see
    :func:`cmd_internal_regen`) -- so a burst of mutations here yields one
    regen, not one per mutation.
    """
    if _recap_disabled():
        return
    if not _journal_last_entry_within(RECAP_DISPATCH_WINDOW_HOURS):
        return  # quiet journal -- a spawn now would just cache emptiness
    cache = _load_recap_cache()
    if cache is not None:
        age = _recap_cache_age_seconds(cache)
        live_fingerprint = (
            fingerprint if fingerprint is not None else _current_board_fingerprint()
        )
        fingerprint_matches = cache.get("board_fingerprint") == live_fingerprint
        if age is not None and age <= RECAP_TTL_SECONDS and fingerprint_matches:
            return  # fresh and still accurate -- nothing to refresh
    subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "_internal-regen"],
        start_new_session=True,
        close_fds=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _recap_section_lines(color: bool, current_fingerprint: str) -> list[str] | None:
    """Build the dim RECAP frame's lines for :func:`render`, or ``None`` to omit it.

    Display rules, checked in order: kill-switch -> no cache/empty text ->
    board has moved since generation (fingerprint mismatch -- omitted
    regardless of age; a pre-migration cache with no ``"board_fingerprint"``
    key compares unequal to any real fingerprint and is treated the same
    way) -> fresh (< :data:`RECAP_TTL_SECONDS`, shown plain) -> stale (<=
    :data:`RECAP_STALE_MAX_HOURS`, shown with an age marker) -> older still
    (omitted).
    """
    if _recap_disabled():
        return None
    cache = _load_recap_cache()
    if cache is None:
        return None
    text = cache.get("text")
    if not isinstance(text, str) or not text:
        return None
    if cache.get("board_fingerprint") != current_fingerprint:
        return None
    age = _recap_cache_age_seconds(cache)
    if age is None:
        return None
    if age <= RECAP_TTL_SECONDS:
        marker = ""
    elif age <= RECAP_STALE_MAX_HOURS * 3600:
        marker = f" (recap from {work_tracker_formatting.format_age(age)} ago)"
    else:
        return None

    frame_code = _COLORS.get("done")
    top = _colorize(_section_top("RECAP 👋"), frame_code, color)
    bottom = _colorize(_section_bottom(), frame_code, color)
    wrapped = textwrap.wrap(text, width=SECTION_WIDTH - 3) or [text]
    lines = [top]
    for i, wline in enumerate(wrapped):
        suffix = marker if i == len(wrapped) - 1 else ""
        lines.append(f"│  {wline}{suffix}")
    lines.append(bottom)
    return lines


# ── recap: prompt + normalization ───────────────────────────────────────────

RECAP_PROMPT = work_tracker_formatting.RECAP_PROMPT


def _render_changelog(entries: list[dict[str, object]]) -> str:
    """Pre-render journal entries into dense changelog lines for the prompt.

    Raw JSON envelopes waste tokens on structural syntax and degrade a
    fast/cheap model's comprehension -- this does the structuring in Python
    instead so the prompt only spends tokens on the facts. The slug is only
    included when there's no summary to fall back on -- when both are
    present the summary alone should describe the item, and the id-shaped
    slug token invites a model to echo it back as if it were a name.
    Audited against every ``_journal_entry`` call site: every one that
    passes ``slug=`` also passes a non-empty ``summary=`` (backed by
    ``cmd_add``'s/``pending add``'s own non-empty-summary/description
    validation, and `cmd_rename`'s summary now being sourced from the
    renamed item's own title) -- so the ``slug``-without-``summary``
    fallback is defensive, not a live path in current practice. Kept
    rather than removed, for legacy/hand-edited journal data (the same
    defensive posture :func:`effective_blockers` takes for a missing
    ``blocked_by`` referent).

    Known remaining slug-shaped-text vectors, not guarded against here:
    a `reject`'s freeform `feedback` string (may name another item by
    slug) and, more speculatively, the `fields` detail list (only ever
    fixed, non-slug-shaped Python identifiers like "summary"/"priority"
    today, but nothing stops a future field name from being slug-shaped).
    Both are lower-value to guard against than the two fixed here
    (unconditional slug-append, `rename`'s synthetic summary): freeform
    text can't be safely scrubbed without risking mangled prose, and field
    names are code-controlled, not user data.
    """
    return work_tracker_formatting.render_changelog(entries, _parse_journal_ts)


def _render_done_facts(items: list[BacklogItem]) -> str:
    """Render selected completed items as dated, slug-free prompt facts."""
    return work_tracker_formatting.render_done_facts(items, _done_selection_stamp)


def _bucket_summary(
    in_progress: int, ready: int, blocked: int, in_review: int, done: int, pending: int
) -> str:
    """Render bucket section counts as a compact summary string for the recap prompt.

    Purely descriptive -- this is what the backend reads as "the facts"; it
    is not used to detect staleness (see :func:`_board_fingerprint` for
    that). Two different real board states can share the same counts (an
    item moving ready->done while another moves blocked->ready leaves
    every count unchanged), so counts alone would be too weak a staleness
    signal even though they're the right level of detail for the prompt.
    """
    return work_tracker_formatting.bucket_summary(
        in_progress, ready, blocked, in_review, done, pending
    )


def _current_bucket_summary() -> str:
    """Summarize the current board's section counts for the recap prompt."""
    items = load_items()
    pending_items = load_pending()
    in_progress, ready, blocked, in_review, done = _render_order(items)
    return _bucket_summary(
        len(in_progress),
        len(ready),
        len(blocked),
        len(in_review),
        len(done),
        len(pending_items),
    )


def _board_fingerprint(
    items: list[BacklogItem], pending_items: list[PendingItem]
) -> str:
    """Hash every item's identity + prose-bearing inputs for staleness checks.

    Unlike :func:`_bucket_summary`'s counts, this changes on *any* status
    move, ``blocked_by`` change, ``summary``/``description`` edit, or
    membership change (an item added/removed, or moving between buckets
    while total counts happen to stay put) -- exactly the cases a cached
    recap's specific claims could be contradicted by, which a counts-only
    comparison would silently miss.

    ``blocked_by`` is included, not just ``status``: an open item's
    ready-vs-blocked bucket is a function of :func:`effective_blockers`
    (itself derived from every item's id/status/``blocked_by``), so two
    items swapping which one blocks the other changes bucket membership
    while leaving both items' own ``status`` untouched -- (id, status)
    alone would miss it. A phantom ``blocked_by`` entry (a slug that no
    longer resolves) is hashed as-is even though :func:`effective_blockers`
    filters it out of bucket membership -- a harmless, accepted
    over-invalidation (an extra regen dispatch, not a wrong display) rather
    than a correctness problem worth the extra lookup to avoid.

    ``summary``/``description`` is included because the recap prompt's
    changelog lines *are* each item's summary/description (see
    :func:`_render_changelog`) -- a title edit doesn't move an item between
    buckets, but it does change what "you completed X" should now say,
    which is exactly the class of contradiction this fingerprint exists to
    catch, not just count/membership drift.

    Deliberately excludes ``priority``/sort-order fields (they reorder a
    bucket's rows but never move an item between buckets or change what a
    "ready: N" claim means, nor do they appear in any recap prose). The DONE
    selection version and normalized selection inputs are included separately
    so a change to the fixed selection rule or to a legacy fallback stamp
    cannot leave cached recap facts looking current.
    """
    pairs = sorted(
        (
            item["id"],
            item["status"],
            item.get("summary", ""),
            tuple(sorted(item.get("blocked_by", []))),
        )
        for item in items
    )
    pending_pairs = sorted(
        (f"pending:{p['id']}", p["status"], p.get("description", ""), ())
        for p in pending_items
    )
    done_selection_pairs = sorted(
        (
            item["id"],
            (
                stamp.isoformat()
                if (stamp := _done_selection_stamp(item)) is not None
                else None
            ),
            item.get("summary", ""),
        )
        for item in items
        if item.get("status") == "done"
    )
    payload = {
        "selection_version": DONE_SELECTION_VERSION,
        "board": pairs + pending_pairs,
        "done_selection": done_selection_pairs,
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    return digest[:16]


def _current_board_fingerprint() -> str:
    """Fingerprint of the current on-disk board, for staleness checks.

    Inherits whatever :func:`load_items`/:func:`load_pending` do with a
    missing or corrupt data file (defaults/empty, per their own contract)
    -- no special-casing here, same as :func:`_current_bucket_summary`.
    """
    return _board_fingerprint(load_items(), load_pending())


def _build_recap_prompt(changelog: str, buckets: str, completed: str) -> str:
    """Build the recap prompt from activity, selected completions, and counts."""
    return work_tracker_formatting.build_recap_prompt(
        changelog, buckets, completed, RECAP_PROMPT
    )


# Tokens whose trailing '.' does not end a sentence: common abbreviations and
# initials. Heuristic by design -- when in doubt, we do not cut.
def _recap_is_abbrev_boundary(text: str, dot: int) -> bool:
    """True when the '.' at *dot* is abbreviation/initial, not a sentence end."""
    return work_tracker_formatting.recap_is_abbrev_boundary(text, dot)


def _recap_last_sentence_cut(text: str, budget: int, min_keep: int) -> int | None:
    """Index just past the last acceptable sentence boundary within *budget*.

    A boundary is one of ``.!?`` followed by whitespace. A ``.`` whose
    preceding token is an abbreviation or a single leading-uppercase initial
    (see :func:`_recap_is_abbrev_boundary`) is not a boundary; ``!`` and ``?``
    are never blocklist-guarded. A boundary that would keep fewer than
    *min_keep* characters is rejected as degenerate. Returns ``None`` when no
    acceptable boundary exists (CJK, run-on text, all-degenerate boundaries).
    """
    return work_tracker_formatting.recap_last_sentence_cut(
        text, budget, min_keep, _recap_is_abbrev_boundary
    )


def _normalize_recap_text(raw: str) -> str:
    """Defensively normalize a backend's raw recap output.

    No rejection path -- strips markdown markers and emoji, collapses
    whitespace, and truncates to :data:`RECAP_MAX_CHARS`. An over-budget text
    is cut at the last sentence boundary within the budget (see
    :func:`_recap_last_sentence_cut`); when no acceptable boundary exists it
    falls back to a hard cut plus an ellipsis. An empty result after
    normalization is a legitimate outcome, cached by the caller (see
    :func:`_save_recap_cache`), not an error.
    """
    return work_tracker_formatting.normalize_recap_text(
        raw, RECAP_MAX_CHARS, RECAP_MIN_KEEP, _recap_last_sentence_cut
    )


# ── recap: generation + subcommands ─────────────────────────────────────────


def _run_recap_regen(
    backend_override: str | None = None,
    *,
    verbose: bool = False,
    allow_copilot: bool = True,
) -> tuple[str, str]:
    """Generate fresh recap prose and cache it.

    ``allow_copilot=False`` removes Copilot from the discovered candidates so
    a detached background refresh cannot spend Copilot credits after the other
    installed (but possibly unauthenticated) backends fail. An explicit
    ``backend_override`` always wins.

    Returns ``(backend, text)`` on success -- including a successful call
    that normalizes to an empty string, which is still cached (see
    :func:`_save_recap_cache`). Returns ``("", "")`` without touching the
    cache if there's nothing to summarize, or every candidate backend
    fails/times out -- the prior cache (if any) is left exactly as it was.

    The board is loaded once for the prompt's counts (a board mutation
    landing mid-call only affects what the backend was *asked about*, not
    what gets cached as fresh -- that's correct, it's what the backend
    actually saw). The cache's fingerprint is captured separately, in a
    fresh read taken right before the write below rather than reused from
    that same pre-call snapshot: this narrows the "board moved during
    generation" race from the full backend call (up to
    :data:`RECAP_TIMEOUT_SECONDS` per attempt, ~2× that for opencode whose
    stall-retry re-runs the budget — see :func:`llm_backends.run_opencode`)
    down to the instant between that read and the write. Any
    mutation landing in that narrow window (or after) is still caught: the
    fingerprint is re-checked against the live board on every display (see
    :func:`_recap_section_lines`) and every dispatch decision (see
    :func:`_maybe_dispatch_recap_regen`) -- bounding a stale cache's
    lifetime to at most one more regen cycle, self-triggered by the very
    next command or render after a :data:`RECAP_DEBOUNCE_SECONDS`
    trailing-edge debounce delay (the only place that delay is paid; see
    :func:`cmd_internal_regen`).
    """
    entries = read_journal_entries(
        within_hours=RECAP_DISPATCH_WINDOW_HOURS, verbose=verbose
    )
    if not entries:
        return "", ""

    items = load_items()
    pending_items = load_pending()
    in_progress, ready, blocked, in_review, done = _render_order(items)
    buckets = _bucket_summary(
        len(in_progress),
        len(ready),
        len(blocked),
        len(in_review),
        len(done),
        len(pending_items),
    )
    prompt = _build_recap_prompt(
        _render_changelog(entries), buckets, _render_done_facts(done)
    )

    if backend_override:
        candidates = [backend_override]
    else:
        candidates = [
            b
            for b in llm_backends.available_backends()
            if allow_copilot or b != "copilot"
        ]
    for backend in candidates:
        if backend not in ("agy", "opencode", "pi", "copilot"):
            continue
        if llm_backends._quota_cooldown_remaining_seconds(backend) > 0:
            model = RECAP_AGY_MODEL if backend == "agy" else None
            llm_backends._log_backend_call(
                backend,
                model,
                "skipped",
                0.0,
                len(prompt.encode()),
                fallback_reason="quota_cooldown",
                mode="text-only",
                timeout_seconds=None,
                error_kind=None,
            )
            continue
        try:
            if backend == "agy":
                raw = llm_backends.run_agy(
                    prompt, model=RECAP_AGY_MODEL, timeout=RECAP_AGY_TIMEOUT_SECONDS
                )
            elif backend == "opencode":
                raw = llm_backends.run_opencode(
                    prompt, model=None, timeout=RECAP_TIMEOUT_SECONDS
                )
            elif backend == "pi":
                raw = llm_backends.run_pi(
                    prompt, model=None, timeout=RECAP_TIMEOUT_SECONDS
                )
            elif backend == "copilot":
                raw = llm_backends.run_copilot(
                    prompt, model=None, timeout=RECAP_TIMEOUT_SECONDS
                )
            else:
                continue
        except (llm_backends.BackendError, llm_backends.IsolationError):
            continue
        text = _normalize_recap_text(raw)
        # Re-read the fingerprint post-call rather than reusing the
        # pre-call snapshot: narrows the mid-call mutation race (see
        # docstring) from "anywhere during the full backend call (up to
        # RECAP_TIMEOUT_SECONDS per attempt, ~2× for opencode's stall-retry)"
        # down to "the instant between this read and the
        # write below" -- the prompt itself still reflects the pre-call
        # board, which is correct (that's what the backend was actually
        # asked about).
        _save_recap_cache(cast(str, backend), text, _current_board_fingerprint())
        return cast(str, backend), text
    return "", ""


# Injectable sleep for tests: the debounce sleeps before taking the regen
# lock, and tests patch this to a no-op to avoid real wall-clock waiting.
_sleep = time.sleep


def cmd_internal_regen() -> None:
    """Hidden re-exec entrypoint spawned by :func:`_maybe_dispatch_recap_regen`.

    Not registered as a normal subcommand (not in :data:`SUBCOMMANDS`) --
    ``main`` dispatches to this directly off a raw argv check, before
    argparse, so it never appears in ``--help``. Exits immediately without
    calling any backend if another regen is already in flight, or if a newer
    mutation has written a journal line within the trailing debounce window
    (it spawned its own child, which becomes the one that does the work --
    see :data:`RECAP_DEBOUNCE_SECONDS`), or if the recap cache is already
    fresh and accurate for the live board -- a render-triggered child that
    lands here after a quiet window would otherwise regenerate an identical
    recap.

    The sleep happens *before* taking :func:`_regen_lock`, not while holding
    it: a burst's last child must not find the lock held by an earlier
    sleeper and bail out (``acquired=False``), which would lose the final
    regen.
    """
    _sleep(RECAP_DEBOUNCE_SECONDS)
    # A journal entry younger than the window means a mutation landed after
    # this child was spawned, so a newer child owns the next regen. Skip the
    # backend call; that newer child will generate once the journal goes quiet.
    last_age = _journal_last_entry_age_seconds()
    if last_age is not None and last_age < RECAP_DEBOUNCE_SECONDS:
        return
    # A render-triggered child that lands here after one debounce window with
    # no newer mutation may still find the recap cache fresh and accurate:
    # its board fingerprint still matches the live board and it is within
    # TTL. Regenerating would only produce an identical recap, so skip the
    # backend call. (The reload is unavoidable in this detached child but is
    # paid at most once per quiet burst, not once per render.)
    cache = _load_recap_cache()
    if cache is not None:
        age = _recap_cache_age_seconds(cache)
        if (
            age is not None
            and age <= RECAP_TTL_SECONDS
            and cache.get("board_fingerprint") == _current_board_fingerprint()
        ):
            return
    with _regen_lock(blocking=False) as acquired:
        if acquired:
            _run_recap_regen(allow_copilot=False)


def _print_recap(cache: dict[str, object]) -> None:
    """Print a cached recap's text, or a "nothing available" note if empty."""
    text = cache.get("text")
    if text:
        print(cast(str, text))
    else:
        print("[recap] no recap available", file=sys.stderr)


def cmd_recap(args: argparse.Namespace) -> None:
    """Handle ``recap``: the only synchronous regen path (explicit user intent).

    Bare: prints the cache if fresh *and* its board fingerprint still
    matches the live board, otherwise blocks on the regen lock and
    regenerates (double-checking freshness after acquiring, in case an
    in-flight detached child just refreshed it). ``--refresh`` bypasses the
    freshness check entirely and always regenerates.
    """

    current_fingerprint = _current_board_fingerprint()

    def _fresh_enough(cache: dict[str, object] | None) -> bool:
        if cache is None:
            return False
        if cache.get("board_fingerprint") != current_fingerprint:
            return False
        age = _recap_cache_age_seconds(cache)
        return age is not None and age <= RECAP_TTL_SECONDS

    cache = _load_recap_cache()
    if not args.refresh and _fresh_enough(cache):
        _print_recap(cast(dict[str, object], cache))
        return

    text = ""
    with _regen_lock(blocking=True):
        # Double-checked: an in-flight detached child may have just
        # refreshed the cache while this call waited on the lock -- reuse
        # it instead of burning a redundant backend call.
        cache = _load_recap_cache()
        if not args.refresh and _fresh_enough(cache):
            _print_recap(cast(dict[str, object], cache))
            return
        _backend, text = _run_recap_regen(
            backend_override=args.backend, verbose=args.verbose
        )

    if text:
        print(text)
    else:
        print("[recap] no recap available", file=sys.stderr)


def cmd_worktree(args: argparse.Namespace) -> None:
    """Handle ``worktree``: create or reuse a git worktree and bootstrap dependencies."""

    if not args.item and not args.repo:
        _die_exit_2(
            "[work_tracker] error: either a backlog item slug/id or --repo must be provided",
            state=TrackerState.USAGE,
        )

    try:
        config = worktree.resolve_worktree_config(
            slug_or_id=args.item,
            repo=args.repo,
            branch=args.branch,
            dest=args.dest,
            base=args.base,
            skip_bootstrap=args.skip_bootstrap,
            force=args.force,
            quiet=getattr(args, "quiet", False),
        )
        result = worktree.create_and_bootstrap_worktree(config)

        if not getattr(args, "quiet", False):
            for diag in result.diagnostics:
                print(f"[worktree] {diag}", file=sys.stderr)
        for warning in result.warnings:
            print(f"[worktree] warning: {warning}", file=sys.stderr)

        if getattr(args, "json", False):
            print(json.dumps(worktree.result_payload(result), indent=2))
        else:
            print(str(result.worktree_path))
    except worktree.WorktreeError as err:
        _die(f"[worktree] error: {err}", state=err.state)


def cmd_integration_merge(args: argparse.Namespace) -> None:
    """Handle ``integration-merge``: merge an integration-branch backlog item
    through a temporary detached worktree without switching or touching the
    main checkout's HEAD."""
    import shutil
    import tempfile

    items = load_items()
    pending = load_pending()
    try:
        kind, slug = resolve_id(args.id, items, pending)
    except NotFoundError as err:
        _die(f"[integration-merge] error: {err}", state=TrackerState.INVALID)

    if kind != "backlog":
        _die(
            f"[integration-merge] error: '{args.id}' is a pending item; only backlog items can be merged",
            state=TrackerState.INVALID,
        )

    matched = next((it for it in items if it["id"] == slug), None)
    if matched is None:
        _die(
            f"[integration-merge] error: backlog item '{slug}' not found",
            state=TrackerState.INVALID,
        )

    target_branch = matched.get("integration_branch")
    if not target_branch:
        _die(
            f"[integration-merge] error: item '{slug}' does not declare an integration_branch; "
            "integration-merge only applies to integration-branch work.",
            state=TrackerState.INVALID,
        )

    # Resolve repo
    repo_root: Path | None = None
    if getattr(args, "repo", None):
        repo_root = worktree.find_repo_for_path(Path(args.repo))
        if repo_root is None:
            _die(
                f"[integration-merge] error: specified --repo is not inside a git repository: {args.repo}",
                state=TrackerState.INVALID,
            )
    else:
        repos: set[Path] = set()
        for rf in matched.get("related_files", []):
            if isinstance(rf, dict) and "path" in rf:
                r = worktree.find_repo_for_path(Path(str(rf["path"])))
                if r is not None:
                    repos.add(r)
        if len(repos) == 1:
            repo_root = next(iter(repos))
        elif not repos:
            cwd_repo = worktree.find_repo_for_path(Path.cwd())
            if cwd_repo is not None:
                repo_root = cwd_repo

    if repo_root is None:
        _die(
            f"[integration-merge] error: could not determine target repository for item '{slug}'; specify --repo <path>",
            state=TrackerState.INVALID,
        )

    source_branch = getattr(args, "branch", None) or slug

    # Verify source branch. A git that could not run reads as "not found":
    # both end this command without touching a ref.
    cp = cli_common.run_git(
        ["rev-parse", "--verify", f"refs/heads/{source_branch}"], cwd=repo_root
    )
    if cp is None or cp.returncode != 0:
        cp_rem = cli_common.run_git(
            ["rev-parse", "--verify", f"refs/remotes/origin/{source_branch}"],
            cwd=repo_root,
        )
        if cp_rem is not None and cp_rem.returncode == 0:
            cp_mk = cli_common.run_git(
                ["branch", source_branch, f"origin/{source_branch}"], cwd=repo_root
            )
            if cp_mk is None or cp_mk.returncode != 0:
                detail = (
                    cp_mk.stderr.strip()
                    if cp_mk is not None
                    else "git timed out or could not run"
                )
                _die(
                    f"[integration-merge] error creating local branch '{source_branch}' from 'origin/{source_branch}' "
                    f"(git branch {source_branch} origin/{source_branch}): {detail}",
                    state=TrackerState.GIT_FAILED,
                )
        else:
            _die(
                f"[integration-merge] error: source branch '{source_branch}' not found in {repo_root}",
                state=TrackerState.INVALID,
            )

    # Verify target integration branch
    cp = cli_common.run_git(
        ["rev-parse", "--verify", f"refs/heads/{target_branch}"], cwd=repo_root
    )
    if cp is None or cp.returncode != 0:
        cp_rem = cli_common.run_git(
            ["rev-parse", "--verify", f"refs/remotes/origin/{target_branch}"],
            cwd=repo_root,
        )
        if cp_rem is not None and cp_rem.returncode == 0:
            cp_mk = cli_common.run_git(
                ["branch", target_branch, f"origin/{target_branch}"], cwd=repo_root
            )
            if cp_mk is None or cp_mk.returncode != 0:
                detail = (
                    cp_mk.stderr.strip()
                    if cp_mk is not None
                    else "git timed out or could not run"
                )
                _die(
                    f"[integration-merge] error creating local branch '{target_branch}' from 'origin/{target_branch}' "
                    f"(git branch {target_branch} origin/{target_branch}): {detail}",
                    state=TrackerState.GIT_FAILED,
                )
        else:
            _die(
                f"[integration-merge] error: target integration branch '{target_branch}' not found in {repo_root}",
                state=TrackerState.INVALID,
            )

    # Refuse if target branch is checked out in any worktree. A git that could
    # not answer must not read as "checked out nowhere": skipping this precheck
    # would let update-ref desync a live checkout.
    wt_cp = cli_common.run_git(["worktree", "list", "--porcelain"], cwd=repo_root)
    if wt_cp is None or wt_cp.returncode != 0:
        detail = (
            wt_cp.stderr.strip()
            if wt_cp is not None
            else "git timed out or could not run"
        )
        _die(
            f"[integration-merge] error listing worktrees to check whether '{target_branch}' is checked out "
            f"(git worktree list --porcelain): {detail}",
            state=TrackerState.GIT_FAILED,
        )
    current_wt: str | None = None
    for line in wt_cp.stdout.splitlines():
        if line.startswith("worktree "):
            current_wt = line[len("worktree ") :].strip()
        elif line.startswith("branch "):
            b = line[len("branch ") :].strip()
            if b in (f"refs/heads/{target_branch}", target_branch):
                wt_desc = f" ({current_wt})" if current_wt else ""
                _die(
                    f"[integration-merge] error: target branch '{target_branch}' is currently checked out in a worktree{wt_desc}; "
                    "refusing to merge because updating its ref would desync that checkout's index and files.",
                    state=TrackerState.INVALID,
                )

    cp_target_sha = cli_common.run_git(
        ["rev-parse", f"refs/heads/{target_branch}"], cwd=repo_root
    )
    if cp_target_sha is None or cp_target_sha.returncode != 0:
        detail = (
            cp_target_sha.stderr.strip()
            if cp_target_sha is not None
            else "git timed out or could not run"
        )
        _die(
            f"[integration-merge] error resolving target branch sha: {detail}",
            state=TrackerState.GIT_FAILED,
        )
    target_old_sha = cp_target_sha.stdout.strip()

    # Check if already merged
    cp_ancestor = cli_common.run_git(
        ["merge-base", "--is-ancestor", source_branch, target_branch], cwd=repo_root
    )
    # `--is-ancestor` answers 1 for "not an ancestor" -- a real answer, and the
    # normal path for any un-merged branch -- so only 0 and 1 may be read as one.
    # Anything else (or a git that did not run) is a failed check, not "not
    # merged": carrying on would merge on the strength of a check that never
    # happened.
    if cp_ancestor is None or cp_ancestor.returncode not in (0, 1):
        detail = (
            cp_ancestor.stderr.strip()
            if cp_ancestor is not None
            else "git timed out or could not run"
        )
        _die(
            f"[integration-merge] error checking whether '{source_branch}' is already merged into '{target_branch}' "
            f"(git merge-base --is-ancestor): {detail}",
            state=TrackerState.GIT_FAILED,
        )
    if cp_ancestor.returncode == 0:
        pushed = False
        if getattr(args, "push", False):
            cp_push = cli_common.run_git(
                ["push", "origin", target_branch], cwd=repo_root
            )
            if cp_push is None or cp_push.returncode != 0:
                detail = (
                    cp_push.stderr.strip()
                    if cp_push is not None
                    else "git timed out or could not run"
                )
                _die(
                    f"[integration-merge] error pushing to origin: {detail}",
                    state=TrackerState.PUSH_FAILED,
                )
            pushed = True
        if not getattr(args, "quiet", False):
            print(
                f"[integration-merge] '{source_branch}' is already merged into '{target_branch}'."
            )
            if pushed:
                print(f"[integration-merge] Pushed '{target_branch}' to origin.")
        return

    tmp_dir = Path(tempfile.mkdtemp(prefix=f"merge-{target_branch}-"))
    new_head: str = ""
    try:
        res = cli_common.run_git(
            ["worktree", "add", "--detach", str(tmp_dir), target_branch], cwd=repo_root
        )
        if res is None or res.returncode != 0:
            detail = (
                res.stderr.strip()
                if res is not None
                else "git timed out or could not run"
            )
            _die(
                f"[integration-merge] error creating temporary worktree: {detail}",
                state=TrackerState.GIT_FAILED,
            )

        res_merge = cli_common.run_git(
            [
                "merge",
                "--no-ff",
                source_branch,
                "-m",
                f"Merge branch '{source_branch}' into {target_branch}",
            ],
            cwd=tmp_dir,
        )
        if res_merge is None or res_merge.returncode != 0:
            cli_common.run_git(["merge", "--abort"], cwd=tmp_dir)
            detail = (
                res_merge.stderr.strip() or res_merge.stdout.strip()
                if res_merge is not None
                else "git timed out or could not run"
            )
            _die(
                f"[integration-merge] error: merge conflict or failure merging '{source_branch}' into '{target_branch}':\n"
                f"{detail}",
                state=TrackerState.MERGE_CONFLICT,
            )

        res_head = cli_common.run_git(["rev-parse", "HEAD"], cwd=tmp_dir)
        if res_head is None or res_head.returncode != 0 or not res_head.stdout.strip():
            if res_head is None:
                detail = "git timed out or could not run"
            elif res_head.returncode != 0:
                detail = (
                    res_head.stderr.strip()
                    or f"git rev-parse HEAD exited {res_head.returncode}"
                )
            else:
                detail = res_head.stderr.strip() or "git rev-parse HEAD printed nothing"
            _die(
                f"[integration-merge] error resolving the merged commit in the temporary worktree "
                f"(git rev-parse HEAD): {detail}",
                state=TrackerState.GIT_FAILED,
            )
        new_head = res_head.stdout.strip()
        res_update = cli_common.run_git(
            ["update-ref", f"refs/heads/{target_branch}", new_head, target_old_sha],
            cwd=repo_root,
        )
        if res_update is None or res_update.returncode != 0:
            detail = (
                res_update.stderr.strip()
                if res_update is not None
                else "git timed out or could not run"
            )
            _die(
                f"[integration-merge] error updating branch '{target_branch}': {detail}",
                state=TrackerState.GIT_FAILED,
            )
    finally:
        cli_common.run_git(
            ["worktree", "remove", "--force", str(tmp_dir)], cwd=repo_root
        )
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)

    pushed = False
    if getattr(args, "push", False):
        remotes_cp = cli_common.run_git(["remote"], cwd=repo_root)
        if remotes_cp is not None and "origin" in remotes_cp.stdout.splitlines():
            res_push = cli_common.run_git(
                ["push", "origin", target_branch], cwd=repo_root
            )
            if res_push is None or res_push.returncode != 0:
                detail = (
                    res_push.stderr.strip()
                    if res_push is not None
                    else "git timed out or could not run"
                )
                _die(
                    f"[integration-merge] error pushing to origin: {detail}",
                    state=TrackerState.PUSH_FAILED,
                )
            pushed = True
        else:
            print(
                "[integration-merge] warning: no remote 'origin' found; skipped push",
                file=sys.stderr,
            )

    if _agent_quiet():
        print(
            f"[integration-merge] slug={slug} branch={source_branch} target={target_branch} "
            f"commit={new_head[:7]} pushed={'true' if pushed else 'false'}"
        )
    elif not getattr(args, "quiet", False):
        print(
            f"[integration-merge] Merged '{source_branch}' into '{target_branch}' ({new_head[:7]})"
        )
        if pushed:
            print(f"[integration-merge] Pushed '{target_branch}' to origin.")


# ── mutation infrastructure ───────────────────────────────────────────────────


def confirm_resolution(
    cmd: str,
    arg: str | int,
    item: BacklogItem | PendingItem,
    summary_key: str = "summary",
    *,
    quiet: bool = False,
) -> None:
    """Echo what a mutating command resolved to, so misresolution is visible."""
    ref = f"{arg} → " if str(arg) != item["id"] else ""
    summary = cast(dict[str, object], item).get(summary_key, "")
    cli_common.qprint(
        failure_contract.redact_markers(
            f"[{cmd}] {ref}{item['id']}: {summary}", "work_tracker"
        ),
        quiet=(quiet or _agent_quiet()),
        file=sys.stderr,
    )


def _die(msg: str, *, state: str = TrackerState.INVALID, code: int = 1) -> NoReturn:
    """Print ``msg`` (redacted) to stderr and raise a classified failure exit.

    The one helper the subcommand handlers use for a direct refusal: it keeps
    the message redacted (no forged marker) and lets :func:`failure_contract.run_command`
    print the single footer.
    """
    print(failure_contract.redact_markers(msg, "work_tracker"), file=sys.stderr)
    raise failure_contract.FailureExit(code, state)


def _die_exit_2(msg: str, *, state: TrackerState) -> NoReturn:
    """Like :func:`_die`, but the documented exit code 2 (usage/store errors).

    Kept separate so the literal ``2`` stays visible to ``gen_interfaces``'s
    exit-code inventory (a ``code=`` variable would hide it).
    """
    print(failure_contract.redact_markers(msg, "work_tracker"), file=sys.stderr)
    raise failure_contract.FailureExit(2, state)


def _handle_mutation_error(cmd: str, err: BacklogMutationError) -> NoReturn:
    print(failure_contract.redact_markers(err.message, "work_tracker"), file=sys.stderr)
    if (
        isinstance(err, RevisionConflictError)
        and err.items is not None
        and err.pending_items is not None
    ):
        render(list(err.items), list(err.pending_items), rev=err.rev)
    raise failure_contract.FailureExit(err.exit_code, err.state)


def _render_mutation_result(
    res: MutationResult,
    *,
    announce: bool = False,
    id_arg: str | None = None,
    quiet: bool = False,
    compact: bool | None = None,
) -> None:
    is_compact_run = True if compact is None else compact
    if not is_compact_run or not _agent_quiet():
        for notice in res.notices:
            print(notice, file=sys.stderr)
    for warning in res.warnings:
        # Emitted in compact/agent mode too (unlike ``notices``) and never
        # gated by --quiet: a warning is the one thing an agent session would
        # otherwise never learn about.
        print(f"[{res.cmd}] {res.slug}: warning — {warning}", file=sys.stderr)
    if is_compact_run:
        line = format_compact_confirmation(
            cmd=res.cmd,
            slug=res.slug,
            status=res.status,
            rev=res.rev,
            ref=res.ref,
            detail=res.detail,
        )
        print(line)
    else:
        if announce:
            confirm_resolution(
                res.cmd,
                id_arg or str(res.ref or res.slug),
                dict(res.item),
                quiet=quiet,
            )
        render(list(res.items), list(res.pending_items), rev=res.rev)
    _maybe_dispatch_recap_regen()


# ── subcommand handlers ───────────────────────────────────────────────────────


def _sweep_dead_claims(items: list[BacklogItem]) -> list[str]:
    """Revert in-progress claims whose owning process is confirmed dead.

    The claim-liveness check in :func:`_check_claim_collision` runs only
    when a *new* ``start`` is attempted on the exact claimed item, so a dead
    session's claim otherwise sits dashboard-visible as IN PROGRESS until a
    fresh start attempt or the full claim TTL elapses. The read paths
    (``render``/``list``/``show``) call this sweep so the reversion that a
    live claim must otherwise take via ``reopen <slug>`` (which refuses a
    foreign *live* claim without ``--force``) happens proactively for dead
    ones.

    Scope, mirroring :func:`_check_claim_collision`'s own ordering:

    - Only ``status == "in-progress"`` items with a dict ``claimed_by``.
    - Only same-machine claims (``machine_id`` matches); cross-machine
      claims cannot be PID-checked and stay TTL-governed.
    - Durable owner anchors and legacy ``pid``-only claims are PID-checked
      only in the same PID namespace. An equal positive ``owner_pid`` and
      ``pid``, a namespace mismatch, or unavailable namespace identity uses
      the claim activity TTL instead.

    Mutates ``items`` in place for every reverted claim and returns one
    human-readable notice string per reversion (empty list = nothing
    changed); the caller persists and bumps the rev only when notices came
    back. Notices carry the claim's forensics (harness, dead PID,
    ``claimed_at``) since dropping ``claimed_by`` loses that context.
    """
    current_machine = machine_id()
    notices: list[str] = []
    for item in items:
        if item.get("status") != "in-progress":
            continue
        claim = item.get("claimed_by")
        if not isinstance(claim, dict):
            continue
        if str(claim.get("machine_id", "")) != current_machine:
            continue
        claim_harness = str(claim.get("harness", "unknown"))
        claim_pid = (
            int(claim.get("pid") or 0) if str(claim.get("pid", "")).isdigit() else 0
        )
        claim_owner_pid = (
            int(claim.get("owner_pid"))
            if str(claim.get("owner_pid", "")).isdigit()
            else 0
        )
        claim_last_active = str(
            claim.get("last_active") or claim.get("claimed_at") or ""
        )
        ttl_only = _claim_uses_ttl(claim)
        owner_pid = claim_owner_pid if claim_owner_pid > 0 else claim_pid
        if ttl_only:
            if _claim_within_ttl(claim_last_active):
                continue
        elif owner_pid <= 0 or _is_pid_alive(owner_pid):
            continue
        claimed_at = str(claim.get("claimed_at") or "")
        notice = (
            f"[sweep] {item.get('id', '?')} claim by {claim_harness} "
            f"(PID {owner_pid}, claimed {claimed_at}) is dead; reverted to open."
        )
        notices.append(notice)
        item["status"] = "open"
        item.pop("claimed_by", None)
        # Journal write happens here, inside the same ``fcntl.flock`` critical
        # section as the claim mutation — callers all hold :func:`backlog_lock`
        # — so two racing processes can never both sweep and both journal the
        # same stale claim.
        append_journal_event(
            _journal_entry(
                "stale-pid-sweep",
                "backlog",
                load_rev(),
                slug=str(item.get("id", "?")),
                detail=(
                    f"dead-claim sweep reverted {claim_harness} claim "
                    f"(PID {owner_pid}, claimed {claimed_at}) to open"
                ),
                diagnostic=True,
            )
        )
    return notices


def cmd_render(args: argparse.Namespace) -> None:
    """Handle ``render``: print the dashboard with no other side effects.

    Reads items + pending + rev atomically under :func:`backlog_lock` so the
    printed (items, rev) pair is self-consistent — a writer committing between
    the item read and the rev read would otherwise pair a stale item-map with a
    fresh rev, defeating a downstream numeric ``--if-rev`` guard. The actual
    ``render`` call (and its recap dispatch check) happens after the lock is
    released — agents run a bare ``render`` before every numeric mutation to
    fetch the rev for ``--if-rev``, so this path must stay instant and never
    hold the lock across a possible recap-regen spawn.

    One exception to "no other side effects": the claim-liveness sweep
    (:func:`_sweep_dead_claims`) runs under the lock and, when a claim is
    actually reverted, persists the items and bumps the rev before it is
    read — so the printed rev stays self-consistent with the mutated store.
    Nothing is written when every claim is alive.
    """
    problem = _sweep_identity_problem()
    with backlog_lock(require_identity=problem is None):
        items = load_items()
        pending_items = load_pending()
        notices = _sweep_dead_claims(items) if problem is None else []
        if notices:
            bump_rev()
            save_items(items)
        rev = load_rev()
    for notice in notices:
        print(notice, file=sys.stderr)
    if problem is not None:
        # stdout on purpose: Pi and Copilot show render's stdout and ignore
        # its stderr on success, so a stderr-only warning would be invisible.
        print(problem)
    render(items, pending_items, rev=rev, dispatch=True)


def cmd_ready(args: argparse.Namespace) -> None:
    """Handle ``ready``: print the READY bucket as a JSON array of full records.

    READY is *computed*, never stored — an item is ready when it is open and
    :func:`effective_blockers` returns nothing for it, which walks the blocker
    graph transitively on every call. A caller that wants that set has to
    either ask this script or reimplement the walk, and a second
    implementation would drift the moment the graph rules changed. So this
    exposes the bucket :func:`_render_order` already builds for the dashboard,
    rather than leaving each consumer to derive it.

    Full records, not ids: a scheduler (the foreman) needs ``related_files`` to
    tell whether two items would edit the same file, and a second round-trip
    per item to fetch that would be both slower and racier.

    Bare ``--repo`` values filter by repository directory name. Absolute,
    tilde, dot, dot-relative, and slash-containing values normalize and resolve
    to a main checkout root before the backlog is read. Blank or unresolved
    path-like values exit 1 without a READY JSON or revision banner.

    Pure — same contract as :func:`cmd_render`, no writes, safe to call on a
    loop while workers are running. A snapshot read: it needs no machine id.
    """
    repo_root: Path | None = None
    repo_name: str | None = None
    if args.repo is not None:
        repo_arg = args.repo
        if not repo_arg.strip():
            _root, reason = resolve_cli_repo_path(repo_arg)
            _die(f"[ready] error: {reason}", state=TrackerState.INVALID)
        path_like = (
            "/" in repo_arg
            or repo_arg in (".", "..")
            or repo_arg.startswith(("./", "../", "~"))
        )
        if path_like:
            repo_root, reason = resolve_cli_repo_path(repo_arg)
            if repo_root is None:
                _die(f"[ready] error: {reason}", state=TrackerState.INVALID)
        else:
            repo_name = repo_arg

    rev, ready = ready_records()
    print(f"# rev={rev}", file=sys.stderr)
    if args.prefix:
        ready = [item for item in ready if str(item["id"]).startswith(args.prefix)]
    if repo_name is not None:
        ready = [item for item in ready if item_target_repo(item)[0] == repo_name]
    elif repo_root is not None:
        ready = [item for item in ready if item_target_root(item)[0] == repo_root]
    print(json.dumps(ready, indent=2))


def ready_records() -> tuple[int, list[dict[str, object]]]:
    """The store's rev and its READY bucket, each record stamped with its
    worker safety.

    The computation behind ``ready``, shared in-process with the foreman's
    ``next`` so neither re-derives the READY walk or the safety rule. Pure:
    no writes and no dead-claim sweep.
    """
    with backlog_lock(require_identity=False):
        items = load_items()
        rev = load_rev()

    _in_progress, ready, _blocked, _in_review, _done = _render_order(items)
    # Stamped here rather than derived by each consumer: a second copy of the
    # safety rule elsewhere would drift. Every item carries it, because the
    # consumer fails closed on a missing field.
    config = load_backlog_config()
    stamped: list[dict[str, object]] = []
    for item in ready:
        safe, reason = worker_safety(item, config=config)
        record: dict[str, object] = {
            **item,
            "worker_safe": safe,
            # Deprecated: the serial runner is gone and its rule merged into
            # worker_safe. Kept equal for one release, then removed.
            "serial_safe": safe,
        }
        if reason is not None:
            record["worker_safety_reason"] = reason
            record["serial_safety_reason"] = reason
        stamped.append(record)
    return rev, stamped


def cmd_list(args: argparse.Namespace) -> None:
    """Handle ``list``: print grouped, aligned backlog sections by default.

    Default output mirrors ``render``'s mental model: non-empty status
    sections (IN PROGRESS / READY / BLOCKED / IN REVIEW / DONE), with each
    row numbered to match ``render``'s display numbering so a number copied
    from ``list`` resolves identically in every mutation command via
    :func:`resolve_id`. The DONE section uses the same capped selection as
    ``render`` (:func:`_done_selection`) precisely because only those items
    appear in :func:`_unified_order` — an uncapped row would have no
    display number that any numeric-id command could resolve; older done
    items remain reachable by slug. OBE items are on no dashboard bucket, so
    like the dashboard an unfiltered list omits them; ``--status obe`` lists
    them in an OBE section whose rows show ``-`` instead of a number (they
    are reachable by slug only). ``--raw`` preserves the historical
    machine-readable TSV byte-for-byte.

    Reads items + pending + rev under :func:`backlog_lock` (same rationale
    as :func:`cmd_render`; pending is needed only for stable numbering).
    The claim-liveness sweep runs under the same lock, before the rev is
    read — see :func:`_sweep_dead_claims`.
    """
    problem = _sweep_identity_problem()
    with backlog_lock(require_identity=problem is None):
        items = load_items()
        pending_items = load_pending()
        notices = _sweep_dead_claims(items) if problem is None else []
        if notices:
            bump_rev()
            save_items(items)
        rev = load_rev()
    for notice in notices:
        print(notice, file=sys.stderr)
    if problem is not None:
        # stderr: `list --raw` stdout is parsed by the Pi compaction extension.
        print(problem, file=sys.stderr)
    print(f"# rev={rev}", file=sys.stderr)

    if args.raw:
        for item in items:
            if args.status is None or item.get("status") == args.status:
                print(
                    f"{item['id']}\t{item.get('status', '')}\t{item.get('summary', '')}"
                )
        return

    matched_slugs = {
        item["id"]
        for item in items
        if args.status is None or item.get("status") == args.status
    }
    if not matched_slugs:
        print("(backlog is empty)" if args.status is None else "(no matching items)")
        return

    ordered = _unified_order(items, pending_items)
    backlog_ids = {item["id"] for item in items}
    slug_to_num = {
        item["id"]: n + 1 for n, item in enumerate(ordered) if item["id"] in backlog_ids
    }

    in_progress, ready, blocked, in_review, _done_capped = _render_order(items)
    obe = [i for i in items if i["status"] == "obe"] if args.status == "obe" else []
    sections: list[tuple[str, Sequence[BacklogItem]]] = [
        ("IN PROGRESS", in_progress),
        ("READY", ready),
        ("BLOCKED", blocked),
        ("IN REVIEW", in_review),
        ("DONE", _done_selection(items)),
        ("OBE", obe),
    ]

    built: list[tuple[str, list[tuple[str, str, str, str]]]] = []
    for title, bucket in sections:
        rows = []
        for item in bucket:
            if item["id"] not in matched_slugs:
                continue
            num = slug_to_num.get(item["id"])
            rows.append(
                (
                    "-" if num is None else str(num),
                    _category_tag(cast(str, item.get("category", ""))),
                    cast(str, item.get("summary", "")),
                    item["id"],
                )
            )
        if rows:
            built.append((title, rows))
    if not built:
        print("(no matching items)")
        return

    num_w = max(len(n) for _, rws in built for n, *_ in rws)
    tag_w = max(len(tag) for _, rws in built for _, tag, _, _ in rws)
    sum_w = max(
        len(_ellipsize(summary, _LIST_SUMMARY_MAX))
        for _, rws in built
        for _, _, summary, _ in rws
    )

    out_lines: list[str] = []
    for i, (title, rows) in enumerate(built):
        if i > 0:
            out_lines.append("")
        out_lines.append(_section_top(title))
        for n, tag, summary, slug in rows:
            out_lines.append(
                f"│ {n:>{num_w}} {tag:<{tag_w}}"
                f"{_ellipsize(summary, _LIST_SUMMARY_MAX):<{sum_w}}  {slug}"
            )
        out_lines.append(_section_bottom())
    print("\n".join(out_lines))


def cmd_show(args: argparse.Namespace) -> None:
    """Handle ``show``: print the full JSON record for one item.

    Reads items + pending + rev under :func:`backlog_lock` (same rationale
    as :func:`cmd_render`). The claim-liveness sweep runs under the same
    lock, before the rev is read — see :func:`_sweep_dead_claims`.
    """
    problem = _sweep_identity_problem()
    if problem is not None:
        # stderr: `show` stdout is parsed as JSON by Pi and Copilot tooling.
        print(problem, file=sys.stderr)
    with backlog_lock(require_identity=problem is None):
        items = load_items()
        notices = _sweep_dead_claims(items) if problem is None else []
        if notices:
            bump_rev()
            save_items(items)
        pending_items = load_pending()
        archived = False
        try:
            kind, slug = resolve_id(args.id, items, pending_items)
            index: dict[str, object] = (
                cast(dict[str, object], {p["id"]: p for p in pending_items})
                if kind == "pending"
                else cast(dict[str, object], build_index(items))
            )
            item = index.get(slug)
        except BacklogMutationError as exc:
            archive_items = load_archive()
            archive_dict = {i["id"]: i for i in archive_items}
            if args.id in archive_dict:
                kind = "backlog"
                slug = args.id
                item = archive_dict[slug]
                archived = True
            else:
                _handle_mutation_error("show", exc)
        if item is None:
            _die(f"[show] not found: {slug}", state=TrackerState.INVALID)
        print(f"# rev={load_rev()}", file=sys.stderr)
        if archived:
            print("# [archived]", file=sys.stderr)
        for notice in notices:
            print(notice, file=sys.stderr)
        if kind == "backlog":
            runs = load_runs(slug)
            if runs:
                last = runs[-1]
                print(
                    f"# runs: {len(runs)} recorded; most recent "
                    f"{last.get('run_id', '?')} {_run_state(last)} "
                    f"at {last.get('started_at', '?')}",
                    file=sys.stderr,
                )
        print(json.dumps(item, indent=2))


def _load_store_readonly(
    label: str, loader: Callable[[], object], problems: list[str]
) -> object | None:
    """Load one store via its read helper, recording a problem on failure.

    ``load_items``/``load_pending`` raise :class:`work_tracker_storage.StoreLoadError`
    on a corrupt or wrong-schema store, so a validator must catch that and
    report it as a problem instead of aborting the whole check set.
    A missing store is not an error: both helpers return ``[]`` for it, and
    an empty store is a valid (if unusual) post-migration state.
    """
    try:
        return loader()
    except work_tracker_storage.StoreLoadError as exc:
        problems.append(f"{label}: {exc}")
        return None


def _validate_out_of_scope_store() -> list[str]:
    """Schema-check the out-of-scope concept index as a pure read."""
    problems: list[str] = []
    index_file = work_tracker_storage.out_of_scope_index_file()
    if not index_file.exists():
        return problems
    try:
        work_tracker_storage.load_out_of_scope_index()
    except work_tracker_storage.StoreLoadError as e:
        problems.append(str(e))
    return problems


def _validate_grill_sessions() -> list[str]:
    """List and schema-check every grill decision session as a pure read.

    Classification goes through :func:`grill.scan_sessions`, so an entry in
    the store is reported only when that shared rule classifies it as
    damaged.
    """
    import grill as _grill

    base = Path(agent_toolkit_paths.path_for("decisions"))
    scan = _grill.scan_sessions(data_dir=base)
    return [f"grill session {path.stem}: {reason}" for path, reason in scan["damaged"]]


def _validate_ticket_batches() -> list[str]:
    """Validate every ticket batch file as a pure read."""
    import to_tickets_runner as _to_tickets

    problems: list[str] = []
    base = Path(agent_toolkit_paths.path_for("ticket-batches"))
    if not base.exists():
        return problems
    for path in sorted(base.glob("*.json")):
        if path.name.endswith(".state.json"):
            continue
        try:
            _to_tickets.validate_batch(path)
        except _to_tickets.BatchError as e:
            problems.append(f"ticket batch {path.name}: {e}")
    return problems


def _validate_item_lifecycle(items: list[BacklogItem]) -> list[str]:
    """Report items whose status or OBE record breaks the lifecycle invariants.

    Every status must be one of :data:`work_tracker_types.STATUSES`, and the
    ``obe`` record must be present exactly while ``status == "obe"``, with
    non-empty string ``reason``/``at``/``by``, an optional non-empty string
    ``superseded_by``, and no ``completed_at`` beside it.
    """
    problems: list[str] = []
    for item in items:
        slug = item.get("id", "?")
        status = item.get("status")
        if status not in work_tracker_types.STATUSES:
            problems.append(f"item {slug}: unknown status {status!r}")
        obe = item.get("obe")
        if (obe is not None) != (status == "obe"):
            problems.append(
                f"item {slug}: 'obe' record must exist exactly when status is obe"
            )
        if obe is None:
            continue
        if not isinstance(obe, dict):
            problems.append(f"item {slug}: 'obe' record is not an object")
            continue
        for key in ("reason", "at", "by"):
            value = obe.get(key)
            if not isinstance(value, str) or not value.strip():
                problems.append(f"item {slug}: obe.{key} must be a non-empty string")
        if "superseded_by" in obe:
            value = obe["superseded_by"]
            if not isinstance(value, str) or not value.strip():
                problems.append(
                    f"item {slug}: obe.superseded_by must be a non-empty string"
                )
        if "completed_at" in item:
            problems.append(f"item {slug}: an OBE item must not carry completed_at")
    return problems


def _resolve_related_files(items: list[BacklogItem]) -> list[str]:
    """Resolve each item's ``related_files`` paths; report any that don't exist.

    A dangling reference is reported as a warning, not a hard failure: a
    backlog item may legitimately point at a plan or artifact that has not
    been created yet, so an unresolved path is not by itself a store
    defect. The migration's own completion criteria check these references
    separately.
    """
    warnings: list[str] = []
    for item in items:
        for rf in item.get("related_files") or []:
            if not isinstance(rf, dict):
                continue
            path = rf.get("path")
            if not isinstance(path, str) or not path:
                continue
            p = Path(path)
            if not p.is_absolute():
                continue
            if not p.exists():
                warnings.append(
                    f"item {item.get('id')}: related file not found: {path}"
                )
    return warnings


def cmd_validate(args: argparse.Namespace) -> None:
    """Read-only store validation used as the release-1 migration's post-commit check.

    Loads, parses, and schema-checks every toolkit store, renders the work
    dashboard WITHOUT the dead-claim sweep, checks each item's lifecycle
    invariants (status, OBE record), lists every grill decision
    session, validates every ticket batch, and resolves each item's
    ``related_files`` paths -- all as pure reads. It performs no write and
    takes no migration scope: it reads the stores directly (the ``load_*``
    helpers take no lock) rather than through :func:`backlog_lock` (which
    would enter ``migration_lock.shared`` and be refused while the migrator
    holds the lock exclusively). See the Release-1 cutover plan's
    "Validation must not mutate the data it validates" section.

    Args:
        args: Parsed ``validate`` arguments (currently none).
    """
    problems: list[str] = []
    warnings: list[str] = []

    items = cast(
        "list[BacklogItem]",
        _load_store_readonly("backlog items", load_items, problems) or [],
    )
    pending_items = cast(
        "list[PendingItem]",
        _load_store_readonly("pending items", load_pending, problems) or [],
    )
    rev = load_rev()

    # Render the dashboard without the sweep. dispatch=False so no detached
    # recap-regen child is spawned and no recap-cache write occurs.
    render(items, pending_items, rev=rev, dispatch=False)

    problems.extend(_validate_item_lifecycle(items))
    problems.extend(_validate_out_of_scope_store())
    problems.extend(_validate_grill_sessions())
    problems.extend(_validate_ticket_batches())
    warnings.extend(_resolve_related_files(items))

    for warning in warnings:
        print(failure_contract.redact_markers(warning, "work_tracker"), file=sys.stderr)
    if problems:
        for problem in problems:
            print(
                failure_contract.redact_markers(problem, "work_tracker"),
                file=sys.stderr,
            )
        print(f"validate: FAILED ({len(problems)} problem(s))", file=sys.stderr)
        raise failure_contract.DeclaredResult(1)
    print(
        "validate: passed -- every store parsed and schema-checked; "
        "dashboard rendered; sessions listed; batches validated",
        file=sys.stderr,
    )


def worker_target_warning(item: Mapping[str, object]) -> str | None:
    """The no-target-repository warning for ``item``, or None.

    None when ``no_worker`` is set, the item is closed, or
    :func:`item_target_repo` finds a single target; otherwise it carries that
    resolver's reason (e.g. only planning artifacts). Callers run this after
    the write released the backlog lock (so git lookups never hold it).
    """
    if item.get("no_worker") or (
        item.get("status") in work_tracker_types.TERMINAL_STATUSES
    ):
        return None
    _repo, reason = item_target_repo(item)
    if reason is None:
        return None
    return (
        f"{reason} — the item is not worker-eligible and 'ready --repo <repo>' "
        "omits it; make related_files resolve to exactly one target repository, "
        "or set no_worker if that is intended"
    )


def cmd_add(args: argparse.Namespace) -> None:
    """Handle ``add``: append a new backlog item.

    ``args.json`` must decode to an object with at least ``id`` and
    ``summary``; see :data:`BacklogItem` for the full field set.
    """
    patch = _parse_json_arg(args.json, "add")

    slug = _str_field(patch, "id").strip()
    if not slug:
        summary = _str_field(patch, "summary")
        suggestion = re.sub(r"[^a-z0-9]+", "-", summary.lower()).strip("-")[:38]
        if not suggestion:
            suggestion = "my-item"
        if "-" not in suggestion:
            suggestion = f"item-{suggestion}"
        _die(
            f"[add] 'id' is required — suggested slug: {suggestion}",
            state=TrackerState.INVALID,
        )

    req = NewItemRequest(
        id=slug,
        summary=_str_field(patch, "summary").strip(),
        category=_str_field(patch, "category", "feature"),
        context=_str_field(patch, "context"),
        next_steps=_normalize_next_steps(patch.get("next_steps")),
        related_files=tuple(
            cast(dict[str, object], rf)
            for rf in _list_field(patch, "related_files")
            if isinstance(rf, dict)
        ),
        blocked_by=tuple(str(dep) for dep in _list_field(patch, "blocked_by")),
        priority=cast(str, patch["priority"]) if "priority" in patch else None,
        no_worker=cast(bool, patch["no_worker"]) if "no_worker" in patch else None,
        no_worker_reason=(
            cast(str, patch["no_worker_reason"])
            if "no_worker_reason" in patch
            else None
        ),
        resource_tags=tuple(_list_field(patch, "resource_tags")),
        acceptance=(
            cast(dict[str, object], patch["acceptance"])
            if "acceptance" in patch
            else None
        ),
    )
    try:
        res = add_item(req, verbose=getattr(args, "verbose", False))
    except BacklogMutationError as exc:
        _handle_mutation_error("add", exc)

    if warning := worker_target_warning(res.item):
        res = replace(res, warnings=(*res.warnings, warning))
    _render_mutation_result(res, compact=_is_compact(args))
    _blocker_check_reminder(
        list(res.items), res.slug, cmd="add", quiet=getattr(args, "quiet", False)
    )
    _out_of_scope_check_reminder("add", quiet=getattr(args, "quiet", False))


def cmd_update(args: argparse.Namespace) -> None:
    """Handle ``update``: merge a JSON patch into a backlog item."""
    patch = _parse_json_arg(args.patch, "update")

    bad = set(patch) & IMMUTABLE_FIELDS
    if bad:
        _die(
            f"[update] cannot modify immutable field(s): {', '.join(sorted(bad))}",
            state=TrackerState.INVALID,
        )

    review_only_fields = {"review_feedback", "review_content_hash"} & set(patch)
    if review_only_fields:
        _die(
            f"[update] cannot modify {', '.join(sorted(review_only_fields))} "
            "directly -- use 'review <id>' to submit for review, "
            "'approve <id>' to accept, or 'reject <id> <feedback>' to send "
            "back with feedback.",
            state=TrackerState.WRONG_COMMAND,
        )

    if "gate" in patch:
        _die(
            "[update] cannot modify 'gate' directly -- use 'gate-set <id> "
            '\'{"required": true, "criteria": [...]}\'\' to classify or '
            "'gate-pass <id>' to record a pass.",
            state=TrackerState.WRONG_COMMAND,
        )

    if "status" in patch:
        _die(
            "[update] cannot modify 'status' directly — lifecycle moves go "
            "through the command for the edge: 'start' (-> in-progress), "
            "'review' (-> in-review), 'approve'/'reject' (from in-review), "
            "'done' (-> done), 'obe' (-> obe), or 'reopen' (-> open). "
            "update's raw merge bypasses the claim-collision, worktree, review-cycle, and gate "
            "checks those commands enforce.",
            state=TrackerState.WRONG_COMMAND,
        )

    if "claimed_by" in patch:
        _die(
            "[update] cannot modify 'claimed_by' directly — there is no "
            "manual patch equivalent: claims are minted by 'start' and "
            "released by 'reopen'/'done' (and the automatic dead-claim "
            "sweep on read paths).",
            state=TrackerState.INVALID,
        )

    if "acceptance" in patch:
        _die(
            "[update] cannot modify 'acceptance' directly — use "
            "'acceptance-set <id>' to set or replace it (frozen once work "
            "starts).",
            state=TrackerState.WRONG_COMMAND,
        )

    if "obe" in patch:
        _die(
            "[update] cannot modify 'obe' directly — it is the record 'obe <id>' "
            "writes when it closes an item and 'reopen' clears.",
            state=TrackerState.WRONG_COMMAND,
        )

    if "worked_by" in patch:
        _die(
            "[update] cannot modify 'worked_by' directly — it is the item's "
            "informational work log, appended by 'start' and 'reject'.",
            state=TrackerState.INVALID,
        )

    unknown = set(patch) - BACKLOG_MUTABLE_FIELDS - IMMUTABLE_FIELDS
    if unknown:
        _die(
            f"[update] unrecognized field(s): {', '.join(sorted(unknown))}",
            state=TrackerState.INVALID,
        )

    if "blocked_by" in patch:
        _die(
            "[update] cannot modify 'blocked_by' directly — use "
            "'block <id> <blocker>' to add or 'unblock <id> <blocker>' to "
            "remove. update's raw merge bypasses block/unblock's existence, "
            "self-block, and cycle checks.",
            state=TrackerState.WRONG_COMMAND,
        )

    _reject_null_fields(
        "update",
        patch,
        (
            "summary",
            "category",
            "related_files",
            "context",
            "next_steps",
            "resource_tags",
        ),
    )

    unset_priority = "priority" in patch and patch["priority"] is None

    req = ItemUpdateRequest(
        summary=cast(str, patch["summary"]) if "summary" in patch else UNSET,
        category=cast(str, patch["category"]) if "category" in patch else UNSET,
        context=cast(str, patch["context"]) if "context" in patch else UNSET,
        next_steps=(
            _normalize_next_steps(patch["next_steps"])
            if "next_steps" in patch
            else UNSET
        ),
        related_files=(
            tuple(
                cast(dict[str, object], rf)
                for rf in _list_field(patch, "related_files")
            )
            if "related_files" in patch
            else UNSET
        ),
        priority=(
            None
            if unset_priority
            else (cast(str, patch["priority"]) if "priority" in patch else UNSET)
        ),
        # Passed through raw (null clears): update_item validates the value,
        # including its type, so non-CLI callers get the same check.
        integration_branch=(
            cast(str | None, patch["integration_branch"])
            if "integration_branch" in patch
            else UNSET
        ),
        no_worker=(
            cast(bool | None, patch["no_worker"]) if "no_worker" in patch else UNSET
        ),
        no_worker_reason=(
            cast(str | None, patch["no_worker_reason"])
            if "no_worker_reason" in patch
            else UNSET
        ),
        resource_tags=(
            tuple(_list_field(patch, "resource_tags"))
            if "resource_tags" in patch
            else UNSET
        ),
    )
    try:
        res = update_item(
            args.id,
            req,
            if_rev=args.if_rev,
            verbose=getattr(args, "verbose", False),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("update", exc)

    if warning := worker_target_warning(res.item):
        res = replace(res, warnings=(*res.warnings, warning))
    _render_mutation_result(
        res,
        announce=True,
        id_arg=args.id,
        quiet=getattr(args, "quiet", False),
        compact=_is_compact(args),
    )


def cmd_start(args: argparse.Namespace) -> None:
    """Handle ``start``: mark a backlog item in-progress, warning on stderr when an open item has no acceptance criteria (starting freezes acceptance)."""
    _check_worktree_guard(
        allow_main=bool(
            getattr(args, "allow_main", False)
            or getattr(args, "no_worktree_check", False)
        ),
        quiet=getattr(args, "quiet", False),
    )
    try:
        res = start_item(
            args.id,
            if_rev=args.if_rev,
            claimed_by=getattr(args, "claimed_by", None),
            force=bool(getattr(args, "force", False)),
            verbose=getattr(args, "verbose", False),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("start", exc)

    _render_mutation_result(
        res,
        announce=True,
        id_arg=args.id,
        quiet=getattr(args, "quiet", False),
        compact=_is_compact(args),
    )


def cmd_done(args: argparse.Namespace) -> None:
    """Handle ``done``: mark a backlog item done."""
    try:
        res = done_item(
            args.id,
            if_rev=args.if_rev,
            verbose=getattr(args, "verbose", False),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("done", exc)

    _render_mutation_result(
        res,
        announce=True,
        id_arg=args.id,
        quiet=getattr(args, "quiet", False),
        compact=_is_compact(args),
    )


def cmd_obe(args: argparse.Namespace) -> None:
    """Handle ``obe``: close an open item as overtaken by events.

    The item's need went away without this item doing the work -- something
    else delivered it (``--superseded-by``), or the premise is gone. Unlike
    ``done`` it is not counted as shipped work; unlike ``remove`` the record
    and its reason are kept. Refuses non-open items and items that other
    open work still depends on; see ``obe_item``.
    """
    reason = (
        args.reason
        if args.reason_file is None
        else _read_reason_file("obe", args.reason_file)
    )
    try:
        res = obe_item(
            args.id,
            reason=reason,
            superseded_by=args.superseded_by,
            if_rev=args.if_rev,
            force=args.force,
            verbose=getattr(args, "verbose", False),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("obe", exc)

    _render_mutation_result(
        res,
        announce=True,
        id_arg=args.id,
        quiet=getattr(args, "quiet", False),
        compact=_is_compact(args),
    )


def cmd_reopen(args: argparse.Namespace) -> None:
    """Handle ``reopen``: return an in-progress, done, or obe item to open.

    Deliberately no worktree guard: reopen moves items *out* of work, so it
    must stay usable to clean up after a session that died before creating a
    worktree. Claim release still guards foreign live claims (--force to
    override), and a passed gate is invalidated as part of the transition.
    """
    try:
        res = reopen_item(
            args.id,
            if_rev=args.if_rev,
            force=bool(getattr(args, "force", False)),
            verbose=getattr(args, "verbose", False),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("reopen", exc)

    _render_mutation_result(
        res,
        announce=True,
        id_arg=args.id,
        quiet=getattr(args, "quiet", False),
        compact=_is_compact(args),
    )


def cmd_review(args: argparse.Namespace) -> None:
    """Handle ``review``: submit (or re-submit) an item for review.

    Valid from ``in-progress`` (normal submission) or from ``in-review``
    itself (re-pins the content hash after a drift refusal, clearing any
    stale feedback, without changing status).
    """
    try:
        res = review_item(
            args.id,
            if_rev=args.if_rev,
            verbose=getattr(args, "verbose", False),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("review", exc)

    _render_mutation_result(
        res,
        announce=True,
        id_arg=args.id,
        quiet=getattr(args, "quiet", False),
        compact=_is_compact(args),
    )


def cmd_approve(args: argparse.Namespace) -> None:
    """Handle ``approve``: accept an in-review item, marking it done."""
    try:
        res = approve_item(
            args.id,
            if_rev=args.if_rev,
            verbose=getattr(args, "verbose", False),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("approve", exc)

    _render_mutation_result(
        res,
        announce=True,
        id_arg=args.id,
        quiet=getattr(args, "quiet", False),
        compact=_is_compact(args),
    )


def cmd_reject(args: argparse.Namespace) -> None:
    """Handle ``reject``: send an in-review item back to in-progress with feedback."""
    feedback = args.feedback.strip()
    if not feedback:
        _die(
            "[reject] feedback is required and cannot be empty",
            state=TrackerState.INVALID,
        )
    try:
        res = reject_item(
            args.id,
            feedback=feedback,
            if_rev=args.if_rev,
            verbose=getattr(args, "verbose", False),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("reject", exc)

    _render_mutation_result(
        res,
        announce=True,
        id_arg=args.id,
        quiet=getattr(args, "quiet", False),
        compact=_is_compact(args),
    )


def cmd_sendback(args: argparse.Namespace) -> None:
    """Handle ``sendback``: append a durable rework event without changing state.

    Records one ``sendback`` journal entry for an in-progress or in-review
    item -- the feedback file path and text, the round number, the reason and
    whose fault it was -- so ``worker_run_metrics.py`` can count rework per
    model/harness by cause instead of reporting it as unmeasured. The item's
    status, claim, and gate are untouched (no ``items.json`` write, no rev
    bump). A failed journal append is an error (non-zero exit), never a silent
    "recorded".
    """
    try:
        res = sendback_item(
            args.id,
            args.feedback,
            args.round,
            args.reason,
            args.fault,
            if_rev=args.if_rev,
            verbose=getattr(args, "verbose", False),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("sendback", exc)

    cli_common.qprint(
        f"[sendback] recorded {res.slug}: {res.feedback} "
        f"(round {res.round_num}, {res.reason}, {res.fault} fault)",
        quiet=getattr(args, "quiet", False),
    )


def cmd_gate_set(args: argparse.Namespace) -> None:
    """Handle ``gate-set``: classify an item's judgment-step verification gate.

    Always resets ``passed_at`` to ``None`` — re-classifying a
    gate invalidates any prior pass (see :class:`Gate`'s docstring).
    """
    patch = _parse_json_arg(args.json, "gate-set")

    if "required" not in patch or not isinstance(patch["required"], bool):
        _die("[gate-set] 'required' (bool) is required", state=TrackerState.INVALID)
    required = cast(bool, patch["required"])

    criteria_raw = _list_field(patch, "criteria")
    if not all(isinstance(c, str) and c.strip() for c in criteria_raw):
        _die(
            "[gate-set] 'criteria' must be a list of non-empty strings",
            state=TrackerState.INVALID,
        )
    criteria = tuple(cast(list[str], criteria_raw))

    if required and not criteria:
        _die(
            "[gate-set] 'criteria' cannot be empty when required=true",
            state=TrackerState.INVALID,
        )

    req = GateSetRequest(required=required, criteria=criteria)
    try:
        res = set_gate(
            args.id,
            req,
            if_rev=args.if_rev,
            verbose=getattr(args, "verbose", False),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("gate-set", exc)

    _render_mutation_result(
        res,
        announce=True,
        id_arg=args.id,
        quiet=getattr(args, "quiet", False),
        compact=_is_compact(args),
    )


def cmd_gate_pass(args: argparse.Namespace) -> None:
    """Handle ``gate-pass``: record that an item's gate criteria are satisfied.

    Requires an explicit per-criterion coverage payload — every numbered
    criterion (as ``show`` displays them) must cite either a recorded run
    (``run:<run_id>``: exit 0, not timed out, ``started_at`` at/after the
    gate's ``set_at``; one run may cover several criteria) or a non-empty
    manual note (``manual:<note>``) for genuinely-manual criteria such as
    visual checks. On success stores ``passed_at``, ``passed_via``
    (``run-evidence``/``manual``/``mixed``), and the normalized coverage
    map on the gate, so ``show`` displays which run/note satisfied what.
    """
    patch = (
        _parse_json_arg(args.json, "gate-pass") if getattr(args, "json", None) else {}
    )
    coverage_raw = patch.get("coverage") if isinstance(patch, dict) else None
    coverage = (
        {
            str(k): str(v) if isinstance(v, str) else cast(str, v)
            for k, v in coverage_raw.items()
        }
        if isinstance(coverage_raw, dict)
        else None
    )
    req = GatePassRequest(coverage=coverage)
    try:
        res = pass_gate(
            args.id,
            req,
            if_rev=args.if_rev,
            verbose=getattr(args, "verbose", False),
            verifier_token_file=getattr(args, "verifier_token_file", None),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("gate-pass", exc)

    _render_mutation_result(
        res,
        announce=True,
        id_arg=args.id,
        quiet=getattr(args, "quiet", False),
        compact=_is_compact(args),
    )


def cmd_acceptance_set(args: argparse.Namespace) -> None:
    """Handle ``acceptance-set``: set or replace an item's contract acceptance.

    The payload must be a JSON object (``criteria`` + ``independent_verifier``).
    Setting acceptance implies a required gate covering it; when
    ``independent_verifier`` is true, a verifier token is generated, its sha256
    stored on the item, and its 0600 plaintext written to
    ``<data dir>/verifier/<slug>.token`` — only that path is printed, never the
    token. Requires ``--if-rev`` even for slug ids.
    """
    patch = _parse_json_arg(args.json, "acceptance-set")
    req = AcceptanceSetRequest(
        acceptance=patch,
        operator_override=bool(getattr(args, "operator_override", False)),
        rotate_token=bool(getattr(args, "rotate_token", False)),
    )
    try:
        res = set_acceptance(
            args.id,
            req,
            if_rev=args.if_rev,
            verbose=getattr(args, "verbose", False),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("acceptance-set", exc)

    _render_mutation_result(
        res,
        announce=True,
        id_arg=args.id,
        quiet=getattr(args, "quiet", False),
        compact=_is_compact(args),
    )
    acc = res.item.get("acceptance")
    if isinstance(acc, dict) and acc.get("verifier_token_sha256"):
        print(
            f"[acceptance-set] verifier token: "
            f"{work_tracker_storage.verifier_token_path(res.slug)}",
            file=sys.stderr,
        )


def cmd_verifier_check(args: argparse.Namespace) -> None:
    """Handle ``verifier-check``: exit 0 iff the token file holds this item's token.

    Prints only ``valid`` or ``invalid`` — never the token content.
    """
    try:
        result = verifier_check(args.id, args.verifier_token_file)
    except BacklogMutationError as exc:
        _handle_mutation_error("verifier-check", exc)
    print(result)
    if result != "valid":
        raise failure_contract.DeclaredResult(1)


def cmd_contract_touch(args: argparse.Namespace) -> None:
    """Handle ``contract-touch``: list acceptance refs a diff touches, as JSON.

    Inspects the staged diff by default, ``--commit <rev>`` for one commit,
    or ``--range <base>..<head>`` for every commit on the branch.
    """
    try:
        matches = contract_touch(
            args.id,
            repo=getattr(args, "repo", None),
            commit=getattr(args, "commit", None),
            range_spec=getattr(args, "range", None),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("contract-touch", exc)
    print(json.dumps(matches, indent=2))


def cmd_slug_check(args: argparse.Namespace) -> None:
    """Handle ``slug-check``: refuse a staged diff that adds a backlog slug.

    The commit gate's mechanical guard. Scans the staged diff's added lines
    for the item's resolved slug and every other backlog-store id, printing
    ``<file>:<line>: <id>: <text>`` per finding. ``--allow
    <path>:<line>:<id> <reason>`` overrides exactly one finding present in
    this run's scan (recorded to the ``slug_overrides.jsonl`` sidecar
    fail-closed); there is no blanket bypass and no persistent allowlist.
    A later run honours a recorded row only for the same staged diff
    (``diff_sha256``) and the same repo/path/line/id/text; re-staging means
    recording the override again.
    Exit codes are the gate contract: ``0`` clean or all findings
    overridden, ``1`` un-overridden findings remain (the commit is refused),
    ``2`` any error (store, git, parse, or record failure — never readable
    as clean). The staged snapshot's sha256 is printed last so the gate can
    tie its verdict to the exact staged state the scan examined.
    """
    overrides = [(spec, reason) for spec, reason in (args.allow or [])]
    try:
        res = slug_check(
            args.slug,
            repo=args.repo,
            overrides=overrides,
        )
    except BacklogMutationError as exc:
        _die_exit_2(f"[slug-check] {exc.message}", state=exc.state)
    for finding, reason in zip(res.overridden, res.override_reasons):
        print(
            f"overridden: {finding.path}:{finding.line}:{finding.item_id} "
            f'reason="{reason}"'
        )
    for finding in res.remaining:
        print(f"{finding.path}:{finding.line}: {finding.item_id}: {finding.text}")
    if res.remaining:
        print(
            f"slug-check: {len(res.remaining)} finding(s) remain; "
            f"staged-diff sha256={res.diff_sha256}"
        )
        raise failure_contract.DeclaredResult(1)
    if res.overridden:
        print(
            f"slug-check: {len(res.overridden)} finding(s) overridden; "
            f"staged-diff sha256={res.diff_sha256}"
        )
        return
    print(f"slug-check: clean; staged-diff sha256={res.diff_sha256}")


def _lex_path(path: str) -> str:
    """Normalize lexically: absolute, ``~`` expanded, ``.``/``..`` resolved.

    Symlinks are NOT resolved, so a citation reached *through* a symlink
    inside a candidate directory still names a location beneath it.
    """
    return os.path.normpath(os.path.abspath(os.path.expanduser(path)))


def _path_cites(candidate: str, cited: str) -> bool:
    """True when deleting ``candidate`` would break the ``cited`` path.

    Matches lexically (symlinks preserved, so a citation reached through a
    symlink inside the candidate still counts) or canonically (symlinks
    resolved, so a candidate that is itself a symlink still matches), each
    under a component-wise ancestor-or-equal comparison.
    """
    for cand, ctd in (
        (_lex_path(candidate), _lex_path(cited)),
        (
            os.path.realpath(os.path.expanduser(candidate)),
            os.path.realpath(os.path.expanduser(cited)),
        ),
    ):
        if ctd == cand or os.path.commonpath([ctd, cand]) == cand:
            return True
    return False


def cmd_cited_by(args: argparse.Namespace) -> None:
    """Handle ``cited-by``: report items whose related_files cites each path.

    Pure read: prints, for each candidate path in order, every backlog item
    whose ``related_files`` cites that path (or a file beneath it, for a
    directory candidate), one ``<slug> <status>`` line per citation under the
    candidate's header, with a ``-> <path>`` suffix when a directory candidate
    is cited via a descendant. Closed (done/obe) items are reported too,
    archived ones included, because a caller decides retention by *which*
    citations are still open work.

    Exit codes: ``0`` no non-terminal item cites any candidate (safe to
    delete all); ``1`` at least one non-terminal item does (stdout names the
    candidates to keep); ``2`` the store cannot be loaded -- delete nothing;
    ``75`` the migration lock refused the write. No machine id is required and
    nothing is written.
    """
    candidates = [str(p) for p in getattr(args, "paths", None) or []]
    if not candidates:
        _die_exit_2(
            "[cited-by] no paths given -- usage: work_tracker cited-by <path>...",
            state=TrackerState.USAGE,
        )
    try:
        with backlog_lock(require_identity=False):
            items = load_all_items()
    except migration_lock.MigrationLockBusy:
        raise
    except work_tracker_storage.StoreLoadError as exc:
        _die_exit_2(
            f"[cited-by] {exc}; delete nothing.", state=TrackerState.STORE_UNREADABLE
        )
    except Exception as exc:
        _die_exit_2(
            f"[cited-by] {exc}; delete nothing.", state=TrackerState.STORE_UNREADABLE
        )

    open_cited = False
    for candidate in candidates:
        rows: list[tuple[str, str, str]] = []
        for item in items:
            slug = str(item.get("id", "?"))
            status = item.get("status", "")
            for rf in item.get("related_files") or []:
                cited = rf.get("path")
                if isinstance(cited, str) and cited and _path_cites(candidate, cited):
                    rows.append((slug, status, cited))
                    if status not in work_tracker_types.TERMINAL_STATUSES:
                        open_cited = True
        if rows:
            print(candidate)
            for slug, status, cited in rows:
                if _lex_path(cited) == _lex_path(candidate):
                    print(f"  {slug} {status}")
                else:
                    print(f"  {slug} {status} -> {cited}")
    if open_cited:
        raise failure_contract.DeclaredResult(1)


def cmd_run(args: argparse.Namespace) -> None:
    """Handle ``run``: execute a command and record it as run evidence.

    Executes ``args.command`` via :func:`subprocess.run` — no shell, output
    inherited (visible live; a 30-minute suite must not look like a hung
    prompt) — then appends one truthful row (exit code, duration, timeout
    flag) to the ``runs.jsonl`` sidecar for ``gate-pass`` to cite.

    Lock scope: the item-existence check and the append each take
    :func:`backlog_lock` briefly; the subprocess itself runs **outside** the
    lock — holding it across a long test run would freeze every other
    harness session sharing the store. A numeric ``id`` is resolved against
    the full pending+backlog pool (matching ``render``'s own numbering) and
    then checked with :func:`require_kind` — resolving against the backlog
    pool alone would silently misnumber every position once any pending item
    exists, since pending items always come first in the dashboard's
    numbering. Like every other numeric-id command, a stale position is caught
    by :func:`enforce_rev_guard` rather than silently attributing this run's
    evidence to the wrong item.
    """
    command = list(args.command or [])
    if not command:
        _die(
            "[run] no command given -- usage: work_tracker run <id> -- <command...>",
            state=TrackerState.USAGE,
        )

    try:
        res = run_item(
            args.id,
            command,
            if_rev=args.if_rev,
            timeout=args.timeout,
            cwd=getattr(args, "cwd", None),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("run", exc)

    if res.timed_out:
        print(
            f"[run] command timed out after {args.timeout}s",
            file=sys.stderr,
        )
    state = "timed out" if res.timed_out else f"exit {res.exit_code}"
    if res.appended:
        cli_common.qprint(
            f"[run] recorded {res.run_id} for {res.item}: {state} after {res.duration_s}s",
            quiet=args.quiet,
        )
    else:
        print(
            f"[run] ran {res.item}: {state} after {res.duration_s}s -- NOT recorded, "
            "see the error above",
            file=sys.stderr,
        )
    result_file = getattr(args, "result_file", None)
    if result_file:
        cli_common.atomic_write_text(
            Path(result_file),
            json.dumps(
                {
                    "run_id": res.run_id,
                    "item": res.item,
                    "command": res.command,
                    "exit_code": res.exit_code,
                    "timed_out": res.timed_out,
                    "started_at": res.started_at,
                    "duration_s": res.duration_s,
                    "cwd": res.cwd,
                    "appended": res.appended,
                    "head": res.head,
                },
                sort_keys=True,
            )
            + "\n",
            mode=0o600,
        )


def cmd_machine_id(args: argparse.Namespace) -> None:
    """Handle ``machine-id``: print the id, or repair a missing/invalid id file.

    Errors (unreadable, invalid without --repair, unwritable) propagate as
    MachineIdError and exit 3 through :func:`main`.
    """
    if not args.repair:
        current = machine_id()
        print(f"{current}  {work_tracker_storage.machine_id_file()}")
        return
    result = work_tracker_storage.repair_machine_id()
    mid_file = work_tracker_storage.machine_id_file()
    if result.action == "unchanged":
        print(
            f"[machine-id] {result.machine_id} is valid; nothing changed ({mid_file})"
        )
        return
    if result.action == "created":
        print(f"[machine-id] created {result.machine_id} ({mid_file})")
        return
    old = result.old_content if result.old_content is not None else b""
    print(
        f"[machine-id] replaced invalid id {old[:32]!r} with {result.machine_id}; "
        f"backup: {result.backup}"
    )
    items = load_items()
    foreign = [
        str(item["id"])
        for item in items
        if item.get("status") == "in-progress"
        and isinstance(item.get("claimed_by"), dict)
        and item["claimed_by"].get("machine_id") != result.machine_id
    ]
    if foreign:
        print(
            "[machine-id] warning: these in-progress claims were made under the old "
            "id and now look foreign: " + ", ".join(foreign),
            file=sys.stderr,
        )


def cmd_runs(args: argparse.Namespace) -> None:
    """Handle ``runs``: list an item's recorded run evidence (a snapshot read)."""
    with backlog_lock(require_identity=False):
        items = load_items()
        pending_items = load_pending()
        try:
            kind, slug = resolve_id(args.id, items, pending_items)
            require_kind("runs", args.id, kind, "backlog")
        except BacklogMutationError as exc:
            _handle_mutation_error("runs", exc)
        runs = load_runs(slug)
    if not runs:
        cli_common.qprint(f"[runs] {slug}: no runs recorded", quiet=args.quiet)
        return
    cli_common.qprint(f"[runs] {slug}: {len(runs)} recorded run(s)", quiet=args.quiet)
    for line in format_run_rows(runs):
        cli_common.qprint(line, quiet=args.quiet)


def format_run_rows(runs: list[RunRecord]) -> list[str]:
    """One ``runs`` listing line per record, naming the commit and checkout.

    Rows recorded before ``head`` existed show ``-`` in its place.
    """
    lines: list[str] = []
    for run in runs:
        head = run.get("head") or "-"
        lines.append(
            f"  {run.get('run_id', '?')}  {_run_state(run)}  "
            f"{run.get('started_at', '?')}  {run.get('duration_s', '?')}s  "
            f"{head[:12]} {run.get('cwd', '?')}  {run.get('command', '?')}"
        )
    return lines


def cmd_backfill_gate(args: argparse.Namespace) -> None:
    """Handle ``backfill-gate``: stamp an explicit inert gate on legacy items.

    Items created before ``gate`` existed have no ``gate`` key at all —
    code already treats that as inert (see :func:`_gate_blocks`). Leaving
    it implicit means only ``show <id>``'s raw JSON can distinguish "not
    yet classified" from "classified, not required" — the dashboard
    intentionally renders both the same way (see ``_gate_suffix``, and
    ``test_41p``). This makes the distinction explicit in storage, for
    tooling/audits that read the JSON directly. There's no reliable
    signal in the existing schema (no per-item verdict data) to infer a
    *required* gate from, so this never sets ``required: true`` -- that
    only ever happens via a deliberate ``gate-set`` call. Dry run by
    default; ``--apply`` writes (only then is a machine id required).
    """
    with backlog_lock(require_identity=bool(args.apply)):
        items = load_items()
        missing = [i for i in items if "gate" not in i]
        if not missing:
            print("[backfill-gate] nothing to do -- every item already has a gate")
            return
        is_compact_run = bool(args.apply) and _is_compact(args)
        # The listing is payload in dry-run mode (nothing else follows) but
        # pre-mutation chatter in --apply mode (compact confirmation or
        # render() follows below) -- gate it only in the latter case, never
        # in the former.
        listing_quiet = (args.quiet or is_compact_run) if args.apply else False
        if not listing_quiet:
            print(f"[backfill-gate] {len(missing)} item(s) missing 'gate':")
            for i in missing:
                print(f"  {i['id']}: {i.get('summary', '')}")
        if not args.apply:
            print(
                f"[backfill-gate] dry run -- re-run with --apply to stamp "
                f"{len(missing)} item(s) with an inert gate"
            )
            return
        for i in missing:
            i["gate"] = {
                "required": False,
                "criteria": [],
                "passed_at": None,
            }
        new_rev = bump_rev()
        save_items(items)
        append_journal_event(
            _journal_entry("backfill-gate", "backlog", new_rev, count=len(missing)),
            verbose=args.verbose,
        )
        if is_compact_run:
            print(
                format_compact_confirmation(
                    cmd="backfill-gate",
                    slug=f"{len(missing)}-items",
                    status="stamped",
                    rev=new_rev,
                    detail=f"stamped {len(missing)} item(s) with an inert gate",
                )
            )
        else:
            cli_common.qprint(
                f"[backfill-gate] stamped {len(missing)} item(s)", quiet=args.quiet
            )
            render(items, load_pending(), rev=new_rev)
    _maybe_dispatch_recap_regen()


def cmd_rename(args: argparse.Namespace) -> None:
    """Handle ``rename``: rename a slug and rewrite every reference to it.

    Rewrites references across both backlog and pending items: backlog
    ``blocked_by`` lists and prose fields (``summary``/``context``/
    ``next_steps``), pending ``blocking`` lists and ``related_files[].note``
    prose. Prose substitution uses a boundary anchored on the slug alphabet
    ``[a-z0-9-]`` (negative lookbehind/lookahead) — ``\\b`` would over-match
    because ``-`` is a non-word char, so ``\\bfoo-bar\\b`` matches the
    ``foo-bar`` prefix of the unrelated sibling slug ``foo-bar-baz``.
    """
    try:
        res = rename_item(
            args.old_slug,
            args.new_slug,
            if_rev=args.if_rev,
            verbose=getattr(args, "verbose", False),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("rename", exc)

    is_compact_run = _is_compact(args)
    if is_compact_run:
        line = format_compact_confirmation(
            cmd="rename",
            slug=res.slug,
            status=res.status,
            rev=res.rev,
            ref=res.ref,
            detail=res.detail,
        )
        print(line)
    else:
        cli_common.qprint(
            f"[rename] {res.ref} → {res.slug}",
            quiet=(getattr(args, "quiet", False) or _agent_quiet()),
            file=sys.stderr,
        )
        render(list(res.items), list(res.pending_items), rev=res.rev)
    _maybe_dispatch_recap_regen()


def cmd_block(args: argparse.Namespace) -> None:
    """Handle ``block``: add a blocker to a backlog item.

    ``blocker`` may be a backlog slug or a pending item's slug — a backlog
    item can be genuinely blocked on an external wait, not just on another
    backlog item. ``effective_blockers`` already treats any slug missing
    from the backlog index as unresolved, so a pending blocker correctly
    keeps the item out of READY with no further change there; this
    function only needed to stop rejecting it at the door. Cycle detection
    stays backlog-index-only deliberately: a pending item carries no
    ``blocked_by`` of its own, so it can never participate in a cycle.

    Refuses duplicates and cycle-creating blockers.
    """
    try:
        res = block_item(
            args.id,
            args.blocker,
            if_rev=args.if_rev,
            verbose=getattr(args, "verbose", False),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("block", exc)

    _render_mutation_result(
        res,
        announce=False,
        id_arg=args.id,
        quiet=getattr(args, "quiet", False),
        compact=_is_compact(args),
    )


def cmd_unblock(args: argparse.Namespace) -> None:
    """Handle ``unblock``: remove a blocker from a backlog item."""
    try:
        res = unblock_item(
            args.id,
            args.blocker,
            if_rev=args.if_rev,
            verbose=getattr(args, "verbose", False),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("unblock", exc)

    _render_mutation_result(
        res,
        announce=False,
        id_arg=args.id,
        quiet=getattr(args, "quiet", False),
        compact=_is_compact(args),
    )


def _read_reason_file(cmd: str, path_str: str) -> str:
    """Read and validate a ``--reason-file`` argument's content.

    Exits with status 1 after a distinct ``[<cmd>]``-prefixed stderr message
    for each of: missing path, a directory, an unreadable file, or
    empty/whitespace-only content.
    """
    path = Path(path_str).expanduser()
    if not path.exists():
        _die(f"[{cmd}] reason file not found: {path}", state=TrackerState.INVALID)
    if not path.is_file():
        _die(
            f"[{cmd}] reason file is not a regular file: {path}",
            state=TrackerState.INVALID,
        )
    try:
        text = path.read_text()
    except OSError as e:
        _die(
            f"[{cmd}] reason file unreadable: {path} ({e})", state=TrackerState.INVALID
        )
    if not text.strip():
        _die(f"[{cmd}] reason file is empty: {path}", state=TrackerState.INVALID)
    return text


def cmd_out_of_scope_add(args: argparse.Namespace) -> None:
    """Handle ``out-of-scope add``: record a rejected concept."""
    slug = args.concept_slug
    err = validate_slug(slug, "out-of-scope add")
    if err:
        _die(err, state=TrackerState.INVALID)

    reason = _read_reason_file("out-of-scope", args.reason_file)
    related_items = list(args.related_item or [])

    with out_of_scope_lock():
        index = _load_out_of_scope_index()
        md_path = _out_of_scope_md_path(slug)
        if slug in index or md_path.exists():
            _die(
                f"[out-of-scope add] '{slug}' already exists — use "
                "'out-of-scope link' to add a referencing item, or "
                "'out-of-scope remove' first to start over",
                state=TrackerState.INVALID,
            )

        if related_items:
            item_index = build_index(load_items())
            for related in related_items:
                if related not in item_index:
                    _die(
                        f"[out-of-scope add] related-item not found: {related}",
                        state=TrackerState.INVALID,
                    )

        rejected = today()
        content = f"# {slug}\n\nRejected: {rejected}\n\n{reason}"
        cli_common.atomic_write_text(md_path, content, mode=0o600)
        index[slug] = {"rejected": rejected, "related_items": related_items}
        _save_out_of_scope_index(index)


def cmd_out_of_scope_link(args: argparse.Namespace) -> None:
    """Handle ``out-of-scope link``: reference a backlog item from a rejected concept."""
    slug = args.concept_slug
    backlog_slug = args.backlog_slug
    with out_of_scope_lock():
        index = _load_out_of_scope_index()
        if slug not in index:
            _die(f"[out-of-scope link] not found: {slug}", state=TrackerState.INVALID)
        if backlog_slug not in build_index(load_items()):
            _die(
                f"[out-of-scope link] not a current backlog slug: {backlog_slug}",
                state=TrackerState.INVALID,
            )

        related = cast(list[str], index[slug].setdefault("related_items", []))
        if backlog_slug not in related:
            related.append(backlog_slug)
            _save_out_of_scope_index(index)


def cmd_out_of_scope_unlink(args: argparse.Namespace) -> None:
    """Handle ``out-of-scope unlink``: remove a backlog-item reference."""
    slug = args.concept_slug
    backlog_slug = args.backlog_slug
    with out_of_scope_lock():
        index = _load_out_of_scope_index()
        if slug not in index:
            _die(f"[out-of-scope unlink] not found: {slug}", state=TrackerState.INVALID)

        related = cast(list[str], index[slug].setdefault("related_items", []))
        if backlog_slug in related:
            related.remove(backlog_slug)
            _save_out_of_scope_index(index)


def cmd_out_of_scope_remove(args: argparse.Namespace) -> None:
    """Handle ``out-of-scope remove``: delete a rejected concept's record."""
    slug = args.concept_slug
    with out_of_scope_lock():
        index = _load_out_of_scope_index()
        md_path = _out_of_scope_md_path(slug)
        had_entry = slug in index
        had_md = md_path.exists()
        if not had_entry and not had_md:
            _die(f"[out-of-scope remove] not found: {slug}", state=TrackerState.INVALID)

        if had_md:
            md_path.unlink(missing_ok=True)
        if had_entry:
            index.pop(slug, None)
            _save_out_of_scope_index(index)


def cmd_out_of_scope_list(args: argparse.Namespace) -> None:
    """Handle ``out-of-scope list``: list rejected concepts, newest-first."""
    index = _load_out_of_scope_index()
    if not index:
        print("[out-of-scope] no rejected concepts on file", file=sys.stderr)
        return
    entries = sorted(
        index.items(), key=lambda kv: kv[1].get("rejected", ""), reverse=True
    )
    for slug, entry in entries:
        rejected = entry.get("rejected", "?")
        count = len(cast(list[str], entry.get("related_items", [])))
        print(f"{slug}  rejected {rejected}  related_items={count}")


def cmd_out_of_scope_show(args: argparse.Namespace) -> None:
    """Handle ``out-of-scope show``: print a rejected concept's full record."""
    slug = args.concept_slug
    index = _load_out_of_scope_index()
    md_path = _out_of_scope_md_path(slug)
    entry = index.get(slug)
    if entry is None and not md_path.exists():
        _die(f"[out-of-scope show] not found: {slug}", state=TrackerState.INVALID)

    if md_path.exists():
        print(md_path.read_text())
    else:
        print(f"[out-of-scope show] warning: '{slug}.md' is missing", file=sys.stderr)

    if entry is not None:
        related = cast(list[str], entry.get("related_items", []))
        print(f"related_items: {', '.join(related) if related else '(none)'}")
    else:
        print(
            f"[out-of-scope show] warning: '{slug}' has no index.json entry",
            file=sys.stderr,
        )


def cmd_pending_add(args: argparse.Namespace) -> None:
    """Handle ``pending add``: track a new waiting-on-someone-else item.

    ``args.json`` must decode to an object with at least ``id``,
    ``description``, and ``kind``; see :data:`PendingItem` for the full
    field set.
    """
    patch = _parse_json_arg(args.json, "pending add")

    slug = _str_field(patch, "id").strip()
    if not slug:
        _die("[pending add] 'id' is required", state=TrackerState.INVALID)
    err = validate_slug(slug, "pending add")
    if err:
        _die(err, state=TrackerState.INVALID)

    description = _str_field(patch, "description").strip()
    if not description:
        _die("[pending add] 'description' is required", state=TrackerState.INVALID)

    kind = _str_field(patch, "kind")
    if kind not in VALID_PENDING_KINDS:
        _die(
            f"[pending add] invalid kind '{kind}' — one of: "
            f"{', '.join(sorted(VALID_PENDING_KINDS))}",
            state=TrackerState.INVALID,
        )

    req = PendingAddRequest(
        id=slug,
        description=description,
        kind=kind,
        source_ref=_dict_field(patch, "source_ref"),
        context=_str_field(patch, "context"),
        next_steps=tuple(str(s) for s in _list_field(patch, "next_steps")),
        blocking=tuple(str(dep) for dep in _list_field(patch, "blocking")),
        # Raw, not _str_field: the library refuses a non-string date rather
        # than storing its coerced text.
        sent_at=cast(str | None, patch.get("sent_at")),
        due=cast(str | None, patch.get("due")),
    )
    try:
        res = add_pending_item(req, verbose=getattr(args, "verbose", False))
    except BacklogMutationError as exc:
        _handle_mutation_error("pending add", exc)

    if _is_compact(args):
        line = format_compact_confirmation(
            cmd="pending add",
            slug=res.slug,
            status=res.status,
            rev=res.rev,
            ref=None,
            detail=res.detail,
        )
        print(line)
    else:
        cli_common.qprint(
            f"[pending add] {res.slug} — {res.detail[:60]}",
            quiet=(getattr(args, "quiet", False) or _agent_quiet()),
            file=sys.stderr,
        )
        render(list(res.items), list(res.pending_items), rev=res.rev)
    _maybe_dispatch_recap_regen()
    _blocker_check_reminder(
        list(res.items), None, cmd="pending add", quiet=getattr(args, "quiet", False)
    )
    _out_of_scope_check_reminder("pending add", quiet=getattr(args, "quiet", False))


def cmd_pending_update(args: argparse.Namespace) -> None:
    """Handle ``pending update``: merge a JSON patch into a pending item."""
    patch = _parse_json_arg(args.patch, "pending update")

    bad = set(patch) - PENDING_MUTABLE_FIELDS
    if bad:
        _die(
            f"[pending update] cannot update field(s): {', '.join(sorted(bad))}",
            state=TrackerState.INVALID,
        )
    if "status" in patch and patch["status"] not in VALID_PENDING_STATUSES:
        _die(
            f"[pending update] invalid status '{patch['status']}' — one of: "
            f"{', '.join(sorted(VALID_PENDING_STATUSES))}",
            state=TrackerState.INVALID,
        )

    _reject_null_fields(
        "pending update",
        patch,
        ("description", "context", "next_steps", "blocking", "source_ref"),
    )

    req = PendingUpdateRequest(
        description=(
            cast(str, patch["description"]) if "description" in patch else UNSET
        ),
        context=cast(str, patch["context"]) if "context" in patch else UNSET,
        outcome=cast(str | None, patch["outcome"]) if "outcome" in patch else UNSET,
        status=cast(str, patch["status"]) if "status" in patch else UNSET,
        source_ref=(
            cast(dict[str, object], patch["source_ref"])
            if "source_ref" in patch
            else UNSET
        ),
        next_steps=(
            tuple(str(s) for s in _list_field(patch, "next_steps"))
            if "next_steps" in patch
            else UNSET
        ),
        blocking=(
            tuple(str(dep) for dep in _list_field(patch, "blocking"))
            if "blocking" in patch
            else UNSET
        ),
        sent_at=cast(str | _Unset | None, patch.get("sent_at", UNSET)),
        due=cast(str | _Unset | None, patch.get("due", UNSET)),
    )
    try:
        res = update_pending_item(
            args.id,
            req,
            if_rev=args.if_rev,
            verbose=getattr(args, "verbose", False),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("pending update", exc)

    if _is_compact(args):
        line = format_compact_confirmation(
            cmd="pending update",
            slug=res.slug,
            status=res.status,
            rev=res.rev,
            ref=args.id,
            detail=res.detail,
        )
        print(line)
    else:
        confirm_resolution(
            "pending update",
            args.id,
            dict(res.item),
            summary_key="description",
            quiet=getattr(args, "quiet", False),
        )
        render(list(res.items), list(res.pending_items), rev=res.rev)
    _maybe_dispatch_recap_regen()


def cmd_pending_list(args: argparse.Namespace) -> None:
    """Handle ``pending list``: print each pending item as one JSON line."""
    for item in load_pending():
        print(json.dumps(item))


def cmd_remove(args: argparse.Namespace) -> None:
    """Handle ``remove``: permanently delete one backlog item.

    Purges the removed slug from every surviving item's ``blocked_by`` list
    and every pending item's ``blocking`` list, so deleting a completed
    blocker doesn't retroactively flip its dependents from READY into
    BLOCKED via :func:`effective_blockers`'s missing-slug-is-unresolved
    fallback. The pending-side purge is saved explicitly here —
    :func:`_backlog_mutation`'s cleanup only persists ``items``, so a
    ``blocking``-list edit made only in memory would otherwise vanish the
    moment this process exits, leaving the stale slug on disk for the next
    command to reload.
    """
    try:
        res = remove_item(
            args.id,
            if_rev=args.if_rev,
            verbose=getattr(args, "verbose", False),
        )
    except BacklogMutationError as exc:
        _handle_mutation_error("remove", exc)

    if _is_compact(args):
        line = format_compact_confirmation(
            cmd="remove",
            slug=res.slug,
            status=res.status,
            rev=res.rev,
            ref=res.ref,
            detail=res.detail,
        )
        print(line)
    else:
        confirm_resolution(
            "remove", args.id, dict(res.item), quiet=getattr(args, "quiet", False)
        )
        render(list(res.items), list(res.pending_items), rev=res.rev)
    _maybe_dispatch_recap_regen()


def cmd_prune(args: argparse.Namespace) -> None:
    """Handle ``prune``: permanently remove closed and resolved items past 14 days.

    Closed means done or obe; see :func:`_closed_stamp` for the close date.

    Backs up each data file before any deletion occurs (see
    :func:`_backup_before_bulk_delete`), purges inbound ``blocked_by``/
    ``blocking`` references to the pruned slugs (same rationale as
    :func:`cmd_remove`), and only bumps the revision if something was
    actually removed.

    Computes both keep-sets and purges inbound refs entirely in memory
    before any file is touched, then bumps the rev and writes each
    changed file exactly once — previously ``items``/``pending_items``
    could each be written twice in one call (once with the raw filtered
    set, again after ref-purging), and the rev was bumped only after all
    of that, so a crash anywhere in the sequence could leave any subset of
    the writes applied under a stale rev. Bumping first means a crash now
    only ever burns a rev number (see :func:`_backlog_mutation`'s
    docstring for the same reasoning applied there).
    """
    cutoff_days = 14

    with backlog_lock():
        items = load_items()
        keep: list[BacklogItem] = []
        pruned_slugs: set[str] = set()
        for item in items:
            if item.get("status") in work_tracker_types.TERMINAL_STATUSES:
                age = _age_days(_closed_stamp(item))
                if age is None:
                    print(
                        f"[prune] skipping {item.get('id', '?')}: "
                        "no valid close date (completed_at/obe.at/updated)",
                        file=sys.stderr,
                    )
                elif age >= cutoff_days:
                    pruned_slugs.add(item["id"])
                    continue
            keep.append(item)

        pending_items = load_pending()
        pending_keep: list[PendingItem] = []
        pending_pruned_slugs: set[str] = set()
        for pending_item in pending_items:
            if pending_item.get("status") == "resolved":
                age = _age_days(
                    pending_item.get("resolved_at") or pending_item.get("updated", "")
                )
                if age is None:
                    print(
                        f"[prune] skipping {pending_item.get('id', '?')}: "
                        "no valid resolved_at/updated date",
                        file=sys.stderr,
                    )
                elif age >= cutoff_days:
                    pending_pruned_slugs.add(pending_item["id"])
                    continue
            pending_keep.append(pending_item)

        total_removed = len(pruned_slugs) + len(pending_pruned_slugs)
        if total_removed:
            if pruned_slugs:
                _backup_before_bulk_delete(work_tracker_storage.items_file())
            if pending_pruned_slugs:
                _backup_before_bulk_delete(work_tracker_storage.pending_file())

            # Purge inbound refs from the surviving records before either
            # write. `blocked_by` values can be backlog slugs *or* pending
            # slugs (cmd_block/cmd_add accept both), so pruning a pending
            # item alone can still leave a stale reference in a surviving
            # backlog item's `blocked_by` — `keep` must be written whenever
            # either set is non-empty, not just when a backlog item itself
            # was pruned. Symmetrically, pending `blocking` lists reference
            # backlog slugs, so pruning a *backlog* item alone can leave a
            # stale reference in a surviving pending item — pending_keep
            # must be written whenever either set is non-empty too (an
            # earlier version's asymmetric check silently dropped this
            # case: `_purge_inbound_refs` would strip the reference in
            # memory but the file on disk kept the stale slug since
            # save_pending was never called for a backlog-only prune).
            _purge_inbound_refs(pruned_slugs | pending_pruned_slugs, keep, pending_keep)

            new_rev = bump_rev()
            if pruned_slugs or pending_pruned_slugs:
                save_items(keep)
                save_pending(pending_keep)
            for pruned_slug in pruned_slugs:
                for token_path in (
                    work_tracker_storage.verifier_token_path(pruned_slug),
                    work_tracker_storage.verifier_token_new_path(pruned_slug),
                ):
                    with suppress(OSError):
                        token_path.unlink()
            append_journal_event(
                _journal_entry("prune", "backlog", new_rev, count=total_removed),
                verbose=args.verbose,
            )
            if _is_compact(args):
                print(
                    format_compact_confirmation(
                        cmd="prune",
                        slug=f"{total_removed}-items",
                        status="pruned",
                        rev=new_rev,
                        detail=(
                            f"removed {len(pruned_slugs)} backlog item(s), "
                            f"{len(pending_pruned_slugs)} pending item(s)"
                        ),
                    )
                )
            else:
                cli_common.qprint(
                    f"[prune] removed {len(pruned_slugs)} backlog item(s), "
                    f"{len(pending_pruned_slugs)} pending item(s) — "
                    f"backup written to {work_tracker_storage.data_dir()}",
                    quiet=args.quiet,
                )
                # Match every other mutator: render prints the dashboard and
                # the item-map line so a caller's rev stays fresh.
                render(keep, pending_keep, rev=new_rev)
        else:
            print("[prune] nothing to prune")
    _maybe_dispatch_recap_regen()


def _older_than_days(raw: str) -> int:
    """argparse type for ``archive --older-than``: whole days, ``N`` or ``Nd``, N >= 1."""
    match = re.fullmatch(r"(\d+)d?", raw)
    if match is None or int(match.group(1)) < 1:
        raise argparse.ArgumentTypeError(
            f"expected whole days >= 1, e.g. 14 or 14d (got {raw!r})"
        )
    return int(match.group(1))


def _archive_selection(items: list[BacklogItem], cutoff_days: int) -> list[BacklogItem]:
    """Closed items whose close date is at least ``cutoff_days`` old.

    The same rule and boundary ``prune`` uses: terminal status, aged by
    :func:`_closed_stamp`.
    """
    selected: list[BacklogItem] = []
    for item in items:
        if item["status"] in work_tracker_types.TERMINAL_STATUSES:
            age = _age_days(_closed_stamp(item))
            if age is not None and age >= cutoff_days:
                selected.append(item)
    return selected


def cmd_archive(args: argparse.Namespace) -> None:
    """Handle ``archive``: move long-closed items from items.json to items-archive.json.

    Closed means done or obe, aged by its close date (see
    :func:`_archive_selection`). The archive is kept forever; live items
    always shadow it, and an archive copy of a live (reopened) item is
    dropped on every run, even one with nothing new to move.

    ``--dry-run`` is a pure read: no lock, no machine id, no journal. A real
    run writes, under :func:`backlog_lock`, rev -> archive -> pending (only
    when a ``blocking`` entry was purged) -> items, then one journal event.
    The live store is written last, so a crash at any point leaves each
    moved item still live and a retry redoes the move and the purge; an
    item is never in neither store. Inbound ``blocked_by``/``blocking`` refs
    to moved items are purged, as :func:`cmd_prune` does, because a missing
    blocker never resolves.
    """
    cutoff_days = args.older_than
    if args.dry_run:
        selected = _archive_selection(load_items(), cutoff_days)
        print(
            f"[archive] dry-run: {len(selected)} item(s) meet the {cutoff_days}d cutoff"
        )
        for item in selected:
            print(f"  - {item['id']}: {item.get('summary', '')}")
        return

    with backlog_lock():
        items = load_items()
        archive_items = load_archive()
        pending_items = load_pending()

        selected = _archive_selection(items, cutoff_days)
        moved = {item["id"] for item in selected}
        keep = [item for item in items if item["id"] not in moved]
        live_ids = {item["id"] for item in keep}
        merged = {item["id"]: item for item in archive_items}
        merged.update((item["id"], item) for item in selected)
        new_archive = [item for item in merged.values() if item["id"] not in live_ids]
        pending_changed = any(
            slug in moved for p in pending_items for slug in p.get("blocking", [])
        )
        if not moved and len(new_archive) == len(archive_items):
            cli_common.qprint(
                f"[archive] nothing to do: 0 items meet the {cutoff_days}d cutoff",
                quiet=getattr(args, "quiet", False),
            )
            return

        _purge_inbound_refs(moved, keep, pending_items)
        new_rev = work_tracker_storage.bump_rev()
        save_archive(new_archive)
        if pending_changed:
            save_pending(pending_items)
        if moved:
            save_items(keep)
        append_journal_event(
            _journal_entry(
                "archive",
                "backlog",
                new_rev,
                count=len(moved),
                detail=f"cutoff={cutoff_days}d",
            ),
            verbose=getattr(args, "verbose", False),
        )

    if _is_compact(args):
        print(
            format_compact_confirmation(
                cmd="archive",
                slug=f"{len(moved)}-items",
                status="archived",
                rev=new_rev,
                detail=f"archived {len(moved)} items older than {cutoff_days}d",
            )
        )
    else:
        cli_common.qprint(
            f"[archive] moved {len(moved)} item(s) to items-archive.json (rev {new_rev})",
            quiet=getattr(args, "quiet", False),
        )
    _maybe_dispatch_recap_regen()


# ── main ──────────────────────────────────────────────────────────────────────


def _add_id_arg(parser: argparse.ArgumentParser, name: str = "id") -> None:
    """Add the shared ``<slug|N>`` positional id argument to a subcommand parser."""
    parser.add_argument(name, metavar="<slug|N>")


def _add_if_rev_arg(parser: argparse.ArgumentParser, id_name: str = "id") -> None:
    """Add the shared ``--if-rev`` staleness guard to a mutating subparser."""
    parser.add_argument(
        "--if-rev",
        type=int,
        default=None,
        metavar="<N>",
        help=f"required when <{id_name}> is numeric; get the current value from "
        "render/list/show immediately before this call",
    )


def _add_if_rev_arg_any_id(parser: argparse.ArgumentParser) -> None:
    """Add ``--if-rev`` for a command that requires it for slug ids as well.

    ``acceptance-set`` refuses a slug call without it, so its help must not
    repeat the numeric-only wording of :func:`_add_if_rev_arg`.
    """
    parser.add_argument(
        "--if-rev",
        type=int,
        default=None,
        metavar="<N>",
        help="required even for a slug id; get the current value from "
        "render/list/show immediately before this call",
    )


dispatch: dict[str, Callable[[argparse.Namespace], None]] = {
    "render": cmd_render,
    "list": cmd_list,
    "ready": cmd_ready,
    "show": cmd_show,
    "add": cmd_add,
    "update": cmd_update,
    "start": cmd_start,
    "done": cmd_done,
    "obe": cmd_obe,
    "reopen": cmd_reopen,
    "review": cmd_review,
    "approve": cmd_approve,
    "reject": cmd_reject,
    "sendback": cmd_sendback,
    "gate-set": cmd_gate_set,
    "gate-pass": cmd_gate_pass,
    "acceptance-set": cmd_acceptance_set,
    "verifier-check": cmd_verifier_check,
    "contract-touch": cmd_contract_touch,
    "slug-check": cmd_slug_check,
    "cited-by": cmd_cited_by,
    "run": cmd_run,
    "runs": cmd_runs,
    "backfill-gate": cmd_backfill_gate,
    "rename": cmd_rename,
    "remove": cmd_remove,
    "block": cmd_block,
    "unblock": cmd_unblock,
    "validate": cmd_validate,
    "prune": cmd_prune,
    "archive": cmd_archive,
    "recap": cmd_recap,
    "worktree": cmd_worktree,
    "machine-id": cmd_machine_id,
    "integration-merge": cmd_integration_merge,
}

if __name__ == "__main__" and set(dispatch) != set(SUBCOMMANDS):
    print(
        f"[work_tracker] dispatch/SUBCOMMANDS drift: {set(dispatch) ^ set(SUBCOMMANDS)}",
        file=sys.stderr,
    )
    sys.exit(1)


class _CommandSeparatorParser(failure_contract.ContractArgumentParser):
    """Subparser class that treats the first bare ``--`` as a hard split.

    Tokens after the first ``--`` belong to the subparser's ``command``
    positional verbatim -- a second literal ``--`` included -- while tokens
    before it parse normally, so flags like ``--timeout``/``-q``/``--if-rev``
    work on either side of the id. Neither stock behavior fits ``run``:
    ``nargs=REMAINDER`` swallows every token the instant it starts matching
    (so ``run <id> --timeout N -- <cmd>`` -- the documented order, and what
    ``pi/extensions/work-tracker-tool.ts`` generates -- folded ``--timeout``
    into the command and left it at its default), and ``nargs="*"`` cannot
    re-attach positionals once an optional has matched (the tokens after
    ``--`` came back as extras) while argparse's native ``--`` handling
    strips *every* separator, not just the first. Splitting argv here gives
    both behaviors at once.

    Installed as the subparsers' ``parser_class`` so every leaf parser gets
    it, but it only deviates from stock parsing when the leaf actually
    defines a ``command`` positional -- every other subcommand parses
    exactly as before.
    """

    def parse_known_args(
        self,
        args: list[str] | str | None = None,
        namespace: argparse.Namespace | None = None,
    ) -> tuple[argparse.Namespace, list[str]]:
        if args is None:
            args = sys.argv[1:]
        args = list(args)  # type: ignore[arg-type]
        command = None
        if any(a.dest == "command" for a in self._actions) and "--" in args:
            sep = args.index("--")
            command = args[sep + 1 :]
            args = args[:sep]
        namespace, extras = super().parse_known_args(args, namespace)
        if command is not None:
            namespace.command = command
        return namespace, extras


def build_parser() -> argparse.ArgumentParser:
    """Build the full argument parser for every subcommand.

    Extracted from :func:`main` so tests can exercise parsing (flag
    placement, mutual exclusion) without going through ``sys.argv``.
    """
    parser = failure_contract.ContractArgumentParser(
        script="work_tracker",
        description="deterministic backlog dashboard v2",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # --quiet/-v are defined once, on every leaf subcommand parser only
    # (via this shared `parents=` parser) -- never on `parser` itself, and
    # never on the intermediate `pending` subparser below. Argparse's
    # subparser dispatch parses the remaining argv into a fresh
    # sub-namespace and unconditionally copies every attribute (including
    # an unset flag's default) back onto the outer namespace, so defining
    # the flags in more than one place along a single dispatch path lets an
    # outer-set value get silently reset by the inner parse.
    verbosity_parent = argparse.ArgumentParser(add_help=False)
    cli_common.add_verbosity_args(verbosity_parent)
    compact_parent = argparse.ArgumentParser(add_help=False)
    compact_group = compact_parent.add_mutually_exclusive_group()
    compact_group.add_argument(
        "--compact",
        action="store_true",
        default=False,
        help="single-line structured confirmation on stdout (the default)",
    )
    compact_group.add_argument(
        "--full",
        "--no-compact",
        dest="full",
        action="store_true",
        default=False,
        help="force full output instead of the compact confirmation",
    )
    sub = parser.add_subparsers(
        dest="cmd",
        metavar="{" + ",".join(SUBCOMMANDS) + "}",
        parser_class=partial(_CommandSeparatorParser, script="work_tracker"),
    )

    sub.add_parser(
        "render",
        help="render dashboard (pure — no side effects)",
        parents=[verbosity_parent],
    )
    p = sub.add_parser(
        "list",
        help="grouped backlog table (--raw for tab-separated output)",
        parents=[verbosity_parent],
    )
    p.add_argument(
        "--status",
        choices=sorted(VALID_STATUSES),
        default=None,
        help="only show items with this status",
    )
    p.add_argument(
        "--raw",
        action="store_true",
        help="machine-readable TSV (id\\tstatus\\tsummary) instead of the table",
    )

    p = sub.add_parser(
        "ready",
        help="print the READY bucket as JSON (open, unblocked, full records)",
        parents=[verbosity_parent],
    )
    p.add_argument(
        "--prefix",
        default=None,
        help="only items whose slug starts with this; a naming filter only, "
        "with no bearing on worker safety",
    )
    p.add_argument(
        "--repo",
        default=None,
        help="only items targeting this repository name or repository path "
        "(bare names match directory names; paths resolve to the main checkout)",
    )

    p = sub.add_parser(
        "show", help="print full JSON for an item", parents=[verbosity_parent]
    )
    _add_id_arg(p)

    p = sub.add_parser(
        "validate",
        help="read-only store validation: load, parse, schema-check every store, "
        "render the dashboard without the claim sweep, list grill sessions, "
        "validate ticket batches, and resolve related_files paths -- no writes, "
        "no migration scope",
        parents=[verbosity_parent],
    )

    p = sub.add_parser(
        "add",
        help="append a new item (id required in JSON)",
        description=(
            "Append a new item. id: lowercase words joined by hyphens, "
            f"{SLUG_MIN}-{SLUG_MAX} characters. summary: required. priority: "
            f"{', '.join(sorted(VALID_PRIORITIES))}, or left out. acceptance: an "
            "object with a criteria list, or left out. Every field is described "
            "in ~/.agent-toolkit/docs/backlog-items.md."
        ),
        parents=[verbosity_parent, compact_parent],
    )
    p.add_argument(
        "json",
        metavar='\'{"id": "my-slug", "summary": "...", "priority": "high"}\'',
    )

    p = sub.add_parser(
        "update",
        help="merge JSON patch into an item",
        parents=[verbosity_parent, compact_parent],
    )
    _add_id_arg(p)
    p.add_argument("patch", metavar='\'{"field": "value", "priority": "high"}\'')
    _add_if_rev_arg(p)

    p = sub.add_parser(
        "start",
        help="mark item in-progress",
        parents=[verbosity_parent, compact_parent],
    )
    _add_id_arg(p)
    _add_if_rev_arg(p)
    p.add_argument(
        "--force",
        "-f",
        action="store_true",
        help="force start even if item is actively claimed by another session",
    )
    p.add_argument(
        "--allow-main",
        "--no-worktree-check",
        dest="allow_main",
        action="store_true",
        help="allow starting item from the main/master repository checkout",
    )
    p.add_argument(
        "--claimed-by",
        metavar="HARNESS",
        default=None,
        help="override claimed harness/session identifier",
    )

    p = sub.add_parser(
        "done",
        help="mark item done",
        parents=[verbosity_parent, compact_parent],
    )
    _add_id_arg(p)
    _add_if_rev_arg(p)

    p = sub.add_parser(
        "obe",
        help=(
            "close an open item as overtaken by events (its need went away "
            "without this item doing the work)"
        ),
        parents=[verbosity_parent, compact_parent],
    )
    _add_id_arg(p)
    reason = p.add_mutually_exclusive_group(required=True)
    reason.add_argument("--reason", metavar="TEXT", help="why the need went away")
    reason.add_argument(
        "--reason-file",
        dest="reason_file",
        metavar="<path>",
        help="read the reason from a file (use from shells: no quoting hazards)",
    )
    p.add_argument(
        "--superseded-by",
        dest="superseded_by",
        metavar="REF",
        default=None,
        help="what delivered the need instead: an item slug, commit, PR, or release",
    )
    _add_if_rev_arg(p)
    p.add_argument(
        "--force",
        "-f",
        action="store_true",
        help="take over a live foreign claim on the item (audited, as reopen does)",
    )

    p = sub.add_parser(
        "reopen",
        help="return an in-progress, done, or obe item to open (releases claim)",
        parents=[verbosity_parent, compact_parent],
    )
    _add_id_arg(p)
    _add_if_rev_arg(p)
    p.add_argument(
        "--force",
        "-f",
        action="store_true",
        help="release the claim even while another session actively holds it",
    )

    p = sub.add_parser(
        "review",
        help="submit (or re-submit) an item for review",
        parents=[verbosity_parent, compact_parent],
    )
    _add_id_arg(p)
    _add_if_rev_arg(p)

    p = sub.add_parser(
        "approve",
        help="approve an in-review item, marking it done",
        parents=[verbosity_parent, compact_parent],
    )
    _add_id_arg(p)
    _add_if_rev_arg(p)

    p = sub.add_parser(
        "reject",
        help="reject an in-review item, sending it back to in-progress",
        parents=[verbosity_parent, compact_parent],
    )
    _add_id_arg(p)
    p.add_argument("feedback", metavar="<feedback>")
    _add_if_rev_arg(p)

    p = sub.add_parser(
        "sendback",
        help="record a durable send-back event (feedback file text, round, "
        "reason and fault) without changing the item's status/claim/gate",
        parents=[verbosity_parent],
    )
    _add_id_arg(p)
    p.add_argument(
        "--feedback",
        required=True,
        metavar="<path>",
        help="the feedback file path; its text is stored in the journal event",
    )
    p.add_argument(
        "--round",
        required=True,
        type=int,
        metavar="<n>",
        help="the send-back round number (an integer >= 1)",
    )
    p.add_argument(
        "--reason",
        required=True,
        choices=work_tracker_types.SENDBACK_REASONS,
        metavar="<code>",
        help="what was wrong: " + ", ".join(work_tracker_types.SENDBACK_REASONS),
    )
    p.add_argument(
        "--fault",
        required=True,
        choices=work_tracker_types.SENDBACK_FAULTS,
        metavar="<who>",
        help="whose miss it was: the worker, a changed brief, or the foreman "
        "(" + ", ".join(work_tracker_types.SENDBACK_FAULTS) + ")",
    )
    _add_if_rev_arg(p)

    p = sub.add_parser(
        "gate-set",
        help="classify an item's judgment-verification gate",
        parents=[verbosity_parent, compact_parent],
    )
    _add_id_arg(p)
    p.add_argument("json", metavar='\'{"required": true, "criteria": ["..."]}\'')
    _add_if_rev_arg(p)

    p = sub.add_parser(
        "gate-pass",
        help="record that an item's gate criteria are satisfied",
        parents=[verbosity_parent, compact_parent],
    )
    _add_id_arg(p)
    p.add_argument(
        "json",
        metavar='\'{"coverage": {"1": "run:<run_id>" | "manual:<note>"}}\'',
        nargs="?",
        default=None,
        help="per-criterion coverage: run evidence or a manual note per criterion",
    )
    p.add_argument(
        "--verifier-token-file",
        default=None,
        metavar="PATH",
        help="path to the verifier token file (required when the item's "
        "acceptance sets independent_verifier: true; falls back to "
        "WORK_TRACKER_VERIFIER_TOKEN_FILE)",
    )
    _add_if_rev_arg(p)

    p = sub.add_parser(
        "acceptance-set",
        help="set or replace an item's contract-derived acceptance criteria",
        parents=[verbosity_parent, compact_parent],
    )
    _add_id_arg(p)
    p.add_argument(
        "json",
        metavar='\'{"criteria": [{"text": "...", "refs": [{"repo": "...", '
        '"path": "...", "clause": "..."}]}], "independent_verifier": false}\'',
    )
    _add_if_rev_arg_any_id(p)
    p.add_argument(
        "--operator-override",
        action="store_true",
        help="lift the freeze on a worked item (records an override history entry "
        "and invalidates the gate); operator only",
    )
    p.add_argument(
        "--rotate-token",
        action="store_true",
        help="regenerate the verifier token for unchanged acceptance (recovers a "
        "lost token file); records a rotate history entry",
    )

    p = sub.add_parser(
        "verifier-check",
        help="exit 0 iff the token file holds this item's verifier token",
        parents=[verbosity_parent],
    )
    _add_id_arg(p)
    p.add_argument(
        "--verifier-token-file",
        dest="verifier_token_file",
        required=True,
        metavar="PATH",
        help="path to the verifier token file (never the token value)",
    )

    p = sub.add_parser(
        "contract-touch",
        help="list acceptance contract refs touched by a diff, as JSON",
        parents=[verbosity_parent],
    )
    _add_id_arg(p)
    p.add_argument(
        "--repo",
        default=None,
        metavar="PATH",
        help="git repository to inspect (may name a subdirectory, worktree, or symlink)",
    )
    p.add_argument(
        "--commit",
        default=None,
        metavar="<rev>",
        help="inspect one commit's diff instead of the staged diff",
    )
    p.add_argument(
        "--range",
        default=None,
        metavar="<base>..<head>",
        help="inspect every commit on the branch instead of the staged diff",
    )

    p = sub.add_parser(
        "slug-check",
        help="refuse a staged diff that adds a backlog slug (commit-gate guard)",
        parents=[verbosity_parent],
    )
    p.add_argument(
        "--slug",
        default=None,
        metavar="<slug|N>",
        help="the landing item; its resolved slug joins the scan universe",
    )
    p.add_argument(
        "--repo",
        required=True,
        metavar="PATH",
        help="git repository to scan (normalized to the worktree root)",
    )
    p.add_argument(
        "--allow",
        nargs=2,
        action="append",
        default=[],
        metavar=("<path>:<line>:<id>", "<reason>"),
        help=(
            "override exactly one finding with a recorded reason "
            "(repeatable; no blanket bypass)"
        ),
    )

    p = sub.add_parser(
        "cited-by",
        help="report items whose related_files cites each path (read-only; exit 0/1/2, or 75 on a migration-lock refusal)",
        parents=[verbosity_parent],
    )
    p.add_argument(
        "paths",
        nargs="+",
        metavar="<path>",
        help="candidate path(s) to check for citations (files or directories)",
    )

    p = sub.add_parser(
        "run",
        help="execute a command and record it as run evidence for an item",
        parents=[verbosity_parent],
    )
    _add_id_arg(p)
    _add_if_rev_arg(p)
    p.add_argument(
        "--timeout",
        type=float,
        default=1800.0,
        metavar="SECONDS",
        help="kill the command after this many seconds (default: 1800)",
    )
    p.add_argument(
        "--cwd",
        type=str,
        default=None,
        metavar="PATH",
        help=(
            "working directory for the command (default: the item's own "
            "worktree; else a related repo's main checkout only when it is on "
            "the item's merge target with the work merged; else refuse. With no "
            "related repo, the session cwd)"
        ),
    )
    p.add_argument(
        "--result-file",
        type=str,
        default=None,
        metavar="PATH",
        help=(
            "write the run result as JSON to PATH (run_id, item, command, "
            "exit_code, timed_out, started_at, duration_s, cwd, appended, head); "
            "written on every path a result exists, including appended=false and "
            "a timed-out command"
        ),
    )
    p.add_argument(
        "command",
        # nargs="*" plus the _CommandSeparatorParser dispatch (see its
        # docstring): REMAINDER grabs every remaining token the instant it
        # starts matching -- folding a documented-order `run <id>
        # --timeout N -- <cmd>` into the command itself -- while "*" alone
        # cannot re-attach tokens after an optional and strips every "--"
        # in the stream, not just the first. The parser class owns the
        # split: everything after the first bare "--" lands here verbatim.
        nargs="*",
        metavar="-- <command...>",
        help="command to execute and record (everything after --; no shell)",
    )

    p = sub.add_parser(
        "runs",
        help="list recorded run evidence for an item",
        parents=[verbosity_parent],
    )
    _add_id_arg(p)

    p = sub.add_parser(
        "machine-id",
        help="print this machine's id; --repair fixes a missing or invalid id file",
        parents=[verbosity_parent],
    )
    p.add_argument(
        "--repair",
        action="store_true",
        help=(
            "create a missing id, or back up and replace an invalid one; "
            "never changes a valid id or an unreadable file"
        ),
    )

    p = sub.add_parser(
        "backfill-gate",
        help="stamp an explicit inert gate on legacy items",
        parents=[verbosity_parent, compact_parent],
    )
    p.add_argument(
        "--apply", action="store_true", help="write changes (default: dry run)"
    )

    p = sub.add_parser(
        "rename",
        help="rename slug (rewrites all references)",
        parents=[verbosity_parent, compact_parent],
    )
    _add_id_arg(p, "old_slug")
    p.add_argument("new_slug")
    _add_if_rev_arg(p, "old_slug")

    p = sub.add_parser(
        "remove",
        help="permanently remove one item by slug or number",
        parents=[verbosity_parent, compact_parent],
    )
    _add_id_arg(p)
    _add_if_rev_arg(p)

    p = sub.add_parser(
        "block",
        help="add a blocker to an item",
        parents=[verbosity_parent, compact_parent],
    )
    _add_id_arg(p)
    p.add_argument("blocker", metavar="<blocker-slug>")
    _add_if_rev_arg(p)

    p = sub.add_parser(
        "unblock",
        help="remove a blocker from an item",
        parents=[verbosity_parent, compact_parent],
    )
    _add_id_arg(p)
    p.add_argument("blocker", metavar="<blocker-slug>")
    _add_if_rev_arg(p)

    p = sub.add_parser(
        "prune",
        help="permanently remove closed (done/obe) and resolved items past 14 days",
        parents=[verbosity_parent, compact_parent],
    )
    p.add_argument(
        "--force",
        action="store_true",
        required=True,
        help="required to prevent accidental prune",
    )

    p = sub.add_parser(
        "archive",
        help="move closed (done/obe) items past the cutoff to items-archive.json",
        parents=[verbosity_parent, compact_parent],
    )
    p.add_argument(
        "--older-than",
        type=_older_than_days,
        default="14d",
        metavar="<days>",
        help="close-date age threshold in whole days, N or Nd, at least 1 (default: 14d)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="preview items to archive without moving them",
    )

    p = sub.add_parser(
        "recap",
        help="print a friendly prose recap of recent activity",
        parents=[verbosity_parent],
    )
    p.add_argument(
        "--refresh",
        action="store_true",
        help="bypass the freshness cache and regenerate the recap now",
    )
    p.add_argument(
        "--backend",
        choices=llm_backends.BACKEND_PRIORITY,
        default=None,
        help="force this backend instead of priority-order fallback",
    )

    p = sub.add_parser(
        "worktree",
        help="create or reuse a git worktree and bootstrap dependencies",
        parents=[verbosity_parent],
    )
    p.add_argument(
        "item",
        nargs="?",
        default=None,
        help="Backlog item slug, numeric position, or branch name",
    )
    p.add_argument(
        "--repo",
        default=None,
        help="Path to git repository",
    )
    p.add_argument(
        "--branch",
        default=None,
        help="Branch name for worktree",
    )
    p.add_argument(
        "--dest",
        default=None,
        help="Explicit destination path for the worktree",
    )
    p.add_argument(
        "--base",
        default=None,
        help=(
            "Start point for a newly created branch "
            "(default: the item's integration_branch, else HEAD)"
        ),
    )
    p.add_argument(
        "--skip-bootstrap",
        action="store_true",
        default=False,
        help="Skip dependency bootstrapping",
    )
    p.add_argument(
        "--force",
        "-f",
        action="store_true",
        default=False,
        help="Pass --force to git worktree add",
    )
    p.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit structured result as JSON",
    )

    p = sub.add_parser(
        "integration-merge",
        help="merge an integration-branch item through a temporary worktree without touching main checkout HEAD",
        parents=[verbosity_parent],
    )
    _add_id_arg(p)
    p.add_argument(
        "--push",
        action="store_true",
        default=False,
        help="push to remote after merging",
    )
    p.add_argument(
        "--repo",
        default=None,
        help="Path to git repository",
    )
    p.add_argument(
        "--branch",
        default=None,
        help="Source branch to merge (default: item slug)",
    )

    # No `parents=[verbosity_parent]` here: `pending` has its own nested
    # subparsers below, and attaching the flags at this intermediate level
    # too would reintroduce the same namespace-merge bug one level down.
    pending = sub.add_parser("pending", help="manage pending (waiting-on-reply) items")
    pending_sub = pending.add_subparsers(dest="pending_cmd")

    p = pending_sub.add_parser(
        "add",
        help="track a new pending item",
        parents=[verbosity_parent, compact_parent],
    )
    p.add_argument(
        "json",
        metavar='\'{"id", "description", "kind", ["source_ref"], ["context"], '
        '["next_steps"], ["blocking"], ["sent_at"], ["due"]}\'',
    )

    p = pending_sub.add_parser(
        "update",
        help="merge a JSON patch into an existing pending item",
        parents=[verbosity_parent, compact_parent],
    )
    _add_id_arg(p)
    p.add_argument("patch", metavar='\'{"status": "reply_received", ...}\'')
    _add_if_rev_arg(p)

    pending_sub.add_parser(
        "list", help="list pending items as JSON lines", parents=[verbosity_parent]
    )

    # Stashed for `main`'s no-pending-subcommand help path -- argparse has
    # no public lookup from a parser back to one of its own subparsers by
    # name.
    parser.pending_parser = pending  # type: ignore[attr-defined]

    # Same nested-subparser shape as `pending` above, and the same reason
    # for omitting `parents=[verbosity_parent]` at this intermediate level.
    out_of_scope = sub.add_parser(
        "out-of-scope",
        help=(
            "record/browse rejected feature concepts (distinct from "
            "'reject', which sends an in-review item back for rework)"
        ),
    )
    oos_sub = out_of_scope.add_subparsers(dest="oos_cmd")

    oos_add = oos_sub.add_parser(
        "add", help="record a rejected concept", parents=[verbosity_parent]
    )
    oos_add.add_argument("concept_slug", metavar="<concept-slug>")
    oos_add.add_argument(
        "--reason-file", dest="reason_file", required=True, metavar="<path>"
    )
    oos_add.add_argument(
        "--related-item",
        dest="related_item",
        action="append",
        metavar="<backlog-slug>",
    )

    oos_link = oos_sub.add_parser(
        "link",
        help="reference a backlog item from a rejected concept",
        parents=[verbosity_parent],
    )
    oos_link.add_argument("concept_slug", metavar="<concept-slug>")
    oos_link.add_argument("backlog_slug", metavar="<backlog-slug>")

    oos_unlink = oos_sub.add_parser(
        "unlink",
        help="remove a backlog-item reference from a rejected concept",
        parents=[verbosity_parent],
    )
    oos_unlink.add_argument("concept_slug", metavar="<concept-slug>")
    oos_unlink.add_argument("backlog_slug", metavar="<backlog-slug>")

    oos_remove = oos_sub.add_parser(
        "remove", help="delete a rejected concept's record", parents=[verbosity_parent]
    )
    oos_remove.add_argument("concept_slug", metavar="<concept-slug>")

    oos_sub.add_parser(
        "list", help="list rejected concepts, newest-first", parents=[verbosity_parent]
    )

    oos_show = oos_sub.add_parser(
        "show",
        help="print a rejected concept's full record",
        parents=[verbosity_parent],
    )
    oos_show.add_argument("concept_slug", metavar="<concept-slug>")

    parser.out_of_scope_parser = out_of_scope  # type: ignore[attr-defined]

    return parser


@cli_common.timing_span("script", script="work_tracker")
def main() -> None:
    """Parse argv and dispatch to the matching subcommand handler.

    ``_internal-regen`` is handled off a raw argv check before argparse ever
    runs — it's the hidden re-exec target :func:`_maybe_dispatch_recap_regen`
    spawns for itself, deliberately not a real subcommand (not in
    :data:`SUBCOMMANDS`/``dispatch``, never shown in ``--help``).
    """
    if len(sys.argv) > 1 and sys.argv[1] == "_internal-regen":
        # Attributed to the recap re-exec target, not to whatever command
        # spawned it: this child is the call's actual caller.
        with (
            llm_backends.call_attribution("work_tracker:_internal-regen"),
            cli_common.timing_span(
                "command", script="work_tracker", command="_internal-regen"
            ),
        ):
            cmd_internal_regen()
        return

    parsed: list[argparse.Namespace] = []

    def _parse_and_dispatch() -> None:
        parser = build_parser()
        args = parser.parse_args()
        parsed.append(args)
        # Every backend call this invocation makes is attributed to its subcommand
        # at the single write site; a detached recap child sets its own (above).
        with llm_backends.call_attribution(f"work_tracker:{args.cmd}"):
            _dispatch_main(parser, args)

    try:
        failure_contract.run_command(
            "work_tracker",
            _parse_and_dispatch,
            advice=_ADVICE,
            passthrough=(migration_lock.MigrationLockBusy,),
        )
    except migration_lock.MigrationLockBusy as exc:
        failure_contract.print_migration_lock_refusal(
            "work_tracker",
            str(exc),
            state=exc.state,
            prefix=parsed[0].cmd if parsed else None,
        )


def _dispatch_main(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Run the parsed subcommand, translating the three non-mutation refusals.

    Lives inside :func:`failure_contract.run_command`'s callable (the
    ``adversarial_review`` ``_run`` pattern) so ``MachineIdError``,
    ``BacklogConfigError`` and ``StoreLoadError`` become classified footers with
    their real exit codes rather than falling through to ``unclassified``.
    The migration-lock refusal is passthrough, handled by ``main`` outside the
    wrapper, so it keeps its own single footer.
    """
    try:
        _dispatch_command(parser, args)
    except work_tracker_storage.MachineIdError as exc:
        # The plain message (no ``--repair`` hint) is stored on the error; the
        # footer's ``next:`` carries the repair step, and a failing repair must
        # not point back at ``--repair``.
        _die(
            f"[{args.cmd}] {exc.plain_message}",
            state=(
                TrackerState.MACHINE_ID_UNREPAIRABLE
                if args.cmd == "machine-id" and getattr(args, "repair", False)
                else TrackerState.MACHINE_ID
            ),
            code=MACHINE_ID_EXIT_CODE,
        )
    except BacklogConfigError as exc:
        _die(f"[{args.cmd}] {exc}", state=TrackerState.CONFIG)
    except work_tracker_storage.StoreLoadError as exc:
        _die(f"[{args.cmd}] {exc}", state=TrackerState.STORE_UNREADABLE)


def _dispatch_command(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    """Run the parsed subcommand (every branch, including pending/out-of-scope)."""
    if args.cmd == "pending":
        pending_dispatch: dict[str, Callable[[argparse.Namespace], None]] = {
            "add": cmd_pending_add,
            "update": cmd_pending_update,
            "list": cmd_pending_list,
        }
        if args.pending_cmd in pending_dispatch:
            with cli_common.timing_span(
                "command",
                script="work_tracker",
                command=args.cmd,
                subcommand=args.pending_cmd,
            ):
                pending_dispatch[args.pending_cmd](args)
        else:
            parser.pending_parser.print_help()  # type: ignore[attr-defined]
            raise failure_contract.FailureExit(1, TrackerState.USAGE)
    elif args.cmd == "out-of-scope":
        oos_dispatch: dict[str, Callable[[argparse.Namespace], None]] = {
            "add": cmd_out_of_scope_add,
            "link": cmd_out_of_scope_link,
            "unlink": cmd_out_of_scope_unlink,
            "remove": cmd_out_of_scope_remove,
            "list": cmd_out_of_scope_list,
            "show": cmd_out_of_scope_show,
        }
        if args.oos_cmd in oos_dispatch:
            with cli_common.timing_span(
                "command",
                script="work_tracker",
                command=args.cmd,
                subcommand=args.oos_cmd,
            ):
                oos_dispatch[args.oos_cmd](args)
        else:
            parser.out_of_scope_parser.print_help()  # type: ignore[attr-defined]
            raise failure_contract.FailureExit(1, TrackerState.USAGE)
    elif args.cmd in dispatch:
        with cli_common.timing_span("command", script="work_tracker", command=args.cmd):
            dispatch[args.cmd](args)
    else:
        parser.print_help()
        raise failure_contract.FailureExit(1, TrackerState.USAGE)


if __name__ == "__main__":
    main()
