#!/usr/bin/env python3
"""Typed mutation service and transaction manager for work_tracker (Candidate 12).

This module extracts the business logic of all sixteen per-item mutating
operations from ``work_tracker_impl.py`` into a typed service interface.
Service functions accept typed request dataclasses, enforce invariants,
perform synchronized mutations via ``work_tracker_storage`` primitives, and
return structured ``MutationResult`` or ``RunResult`` snapshots.

Errors are communicated exclusively via typed subclasses of
``BacklogMutationError``; the module contains zero ``print`` or ``sys.exit``
calls.

Lifecycle completion policy (review, approve, direct done, obe): all four
refuse with ``InvalidItemStateError`` when the item's attributable local
work is uncommitted or has not reached its merge target — the
repository's local default branch, or the item's declared
``integration_branch`` instead when one is set (work that lands on an
integration branch such as ``release-1`` before main). Merge ancestry is
the contract, not patch equivalence. The
read-only git inspection runs BEFORE the storage lock (worktree_provenance
owns it); the locked section only consumes the verdict, after every other
validation, before the first lifecycle mutation; it refuses if the item's
``integration_branch`` changed between the pre-pass and the lock. Planning-only items (no
related_files) and merged-and-cleaned-up work pass; unattributed local
work — a main checkout's dirt — is deliberately invisible here
(guard-rails R2 owns that path), and there is no bypass flag.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Final, Protocol, cast

import cli_common
import failure_contract
import harness_spec
import migration_lock
import rename_transition  # rename-transition: remove after the clean-break renames
import work_tracker_commands
import work_tracker_formatting
import work_tracker_storage
import work_tracker_types
import worktree_provenance

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "writer"
TOOLKIT_DATA_VIA = ("work_tracker_storage",)


# rename-transition: remove after the clean-break renames
def _env(var: str, default: str | None = None) -> str | None:
    """Read ``var`` through the env fallback: new names win, old ones warn once."""
    return rename_transition.env(var, default)


# Re-exported storage types
BacklogItem = work_tracker_storage.BacklogItem
PendingItem = work_tracker_storage.PendingItem
Gate = work_tracker_storage.Gate
RunRecord = work_tracker_storage.RunRecord
BacklogIndex = work_tracker_storage.BacklogIndex
Acceptance = work_tracker_storage.Acceptance
AcceptanceCriterion = work_tracker_storage.AcceptanceCriterion
ContractRef = work_tracker_storage.ContractRef

RenderOrder = tuple[
    list[BacklogItem],
    list[BacklogItem],
    list[BacklogItem],
    list[BacklogItem],
    list[BacklogItem],
]

# ── Constants ─────────────────────────────────────────────────────────────────

VALID_STATUSES: frozenset[str] = work_tracker_types.STATUSES
VALID_PRIORITIES: frozenset[str] = frozenset({"high", "normal", "low"})
VALID_PENDING_STATUSES: frozenset[str] = frozenset(
    {"waiting_for_reply", "reply_received", "resolved"}
)
VALID_PENDING_KINDS: frozenset[str] = frozenset({"email", "chat", "approval"})

IMMUTABLE_FIELDS: frozenset[str] = frozenset({"id", "created", "completed_at"})
BACKLOG_MUTABLE_FIELDS: frozenset[str] = frozenset(
    {
        "summary",
        "category",
        "blocked_by",
        "related_files",
        "context",
        "next_steps",
        "priority",
        "integration_branch",
        "no_worker",
        "no_worker_reason",
        "resource_tags",
    }
)
"""Fields a generic ``update`` patch may merge, and nothing else.

Lifecycle-bearing fields are deliberately absent: ``status``/``claimed_by``
move through the validating commands (``start``/``review``/``approve``/
``reject``/``done``/``reopen``), never a raw merge that would skip their
claim-collision, worktree, review-cycle, and gate enforcement -- the same
reason ``gate`` and ``blocked_by`` were excluded before them.
"""
PENDING_MUTABLE_FIELDS: frozenset[str] = frozenset(
    {
        "description",
        "status",
        "context",
        "next_steps",
        "blocking",
        "source_ref",
        "outcome",
        "sent_at",
        "due",
    }
)
"""Fields a ``pending update`` patch may merge; the CLI imports this set."""

_ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

# Reserved item slugs are the canonical subcommand surface plus a few
# dashboard/future-use names; the single source lives in work_tracker_commands
# so this list cannot drift from the CLI's SUBCOMMANDS (2026-11-06).
RESERVED_SLUGS = work_tracker_commands.RESERVED_SLUGS
SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)+$")
SLUG_MIN = 3
SLUG_MAX = 40

DEFAULT_CLAIM_TTL_SECONDS = 7200
DONE_MAX_ITEMS = 5
_PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}
_HASHED_CONTENT_FIELDS = ("summary", "context", "next_steps", "related_files")
_SHELL_BASENAMES = {"sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh"}
_HARNESS_BASENAMES = set(harness_spec.HARNESS_BASENAMES)
_DAEMON_BASENAMES = {
    "tmux",
    "screen",
    "herdr",
    "sshd",
    "systemd",
    "login",
    "ssh-agent",
    "containerd",
    "dockerd",
}
_OWNER_HOP_CAP = 10
_ANCESTOR_CMD_MAX = 120

# ── Sentinels & Result Types ──────────────────────────────────────────────────


class _Unset:
    def __repr__(self) -> str:
        return "UNSET"


UNSET: Final = _Unset()


@dataclass(frozen=True)
class MutationResult:
    """Carries post-mutation snapshot and metadata for the adapter to render."""

    cmd: str
    slug: str
    status: str
    rev: int
    ref: str | int | None
    detail: str
    item: Mapping[str, object]
    items: Sequence[BacklogItem]
    pending_items: Sequence[PendingItem]
    notices: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class RunResult:
    """Distinct result shape for cmd_run execution and evidence recording."""

    run_id: str
    item: str
    command: str
    exit_code: int | None
    timed_out: bool
    started_at: str
    duration_s: float
    cwd: str
    appended: bool
    head: str | None = None


@dataclass(frozen=True)
class SendbackResult:
    """Result shape for cmd_sendback: a journaled event with no item mutation."""

    slug: str
    status: str
    feedback: str
    round_num: int
    rev: int
    reason: str
    fault: str


# ── Typed Requests ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class NewItemRequest:
    id: str
    summary: str
    category: str = "feature"
    context: str = ""
    next_steps: str | list[str] = ""
    related_files: tuple[Mapping[str, object], ...] = ()
    blocked_by: tuple[str, ...] = ()
    priority: str | None = None
    no_worker: bool | None = None
    no_worker_reason: str | None = None
    # `tuple[object, ...]` deliberately, not `tuple[str, ...]`: the CLI layer
    # passes `_list_field` elements uncoerced so a non-string entry reaches
    # `_normalize_resource_tags` and is refused, rather than being silently
    # stringified the way `blocked_by`'s `str(...)` wrapper would.
    resource_tags: tuple[object, ...] = ()
    acceptance: Mapping[str, object] | None = None


@dataclass(frozen=True)
class ItemUpdateRequest:
    """Content-field update; lifecycle fields are not requestable here.

    ``status`` and ``claimed_by`` are deliberately absent -- passing them is a
    construction-time ``TypeError`` (a programmer error), and transitions go
    through ``start_item``/``review_item``/``approve_item``/``reject_item``/
    ``done_item``/``reopen_item``, each of which enforces its own invariants.
    """

    summary: str | _Unset | None = UNSET
    category: str | _Unset | None = UNSET
    context: str | _Unset | None = UNSET
    next_steps: str | list[str] | _Unset | None = UNSET
    related_files: tuple[Mapping[str, object], ...] | _Unset = UNSET
    priority: str | _Unset | None = UNSET
    integration_branch: str | _Unset | None = UNSET
    no_worker: bool | _Unset | None = UNSET
    no_worker_reason: str | _Unset | None = UNSET
    resource_tags: tuple[object, ...] | _Unset = UNSET


@dataclass(frozen=True)
class GateSetRequest:
    required: bool
    criteria: tuple[str, ...]


@dataclass(frozen=True)
class GatePassRequest:
    coverage: Mapping[str, str] | None = None


@dataclass(frozen=True)
class AcceptanceSetRequest:
    acceptance: Mapping[str, object]
    operator_override: bool = False
    rotate_token: bool = False


@dataclass(frozen=True)
class PendingAddRequest:
    id: str
    description: str
    kind: str
    source_ref: Mapping[str, object] = field(default_factory=dict)
    context: str = ""
    next_steps: tuple[str, ...] = ()
    blocking: tuple[str, ...] = ()
    sent_at: str | None = None
    due: str | None = None


@dataclass(frozen=True)
class PendingUpdateRequest:
    description: str | _Unset | None = UNSET
    context: str | _Unset | None = UNSET
    outcome: str | _Unset | None = UNSET
    status: str | _Unset | None = UNSET
    source_ref: Mapping[str, object] | _Unset | None = UNSET
    next_steps: tuple[str, ...] | _Unset = UNSET
    blocking: tuple[str, ...] | _Unset = UNSET
    sent_at: str | _Unset | None = UNSET
    due: str | _Unset | None = UNSET


# ── Error Hierarchy ───────────────────────────────────────────────────────────


class BacklogMutationError(Exception):
    """Base class for all typed mutation refusals.

    ``state`` names the failure state the CLI footer prints; the class default
    is the generic "correct the input named above and rerun" case, and a
    subclass or an individual raise overrides it where the recovery differs.
    """

    state: str = "invalid"
    message: str
    exit_code: int = 1
    items: Sequence[BacklogItem] | None = None
    pending_items: Sequence[PendingItem] | None = None
    rev: int | None = None

    def __init__(
        self,
        message: str,
        *,
        exit_code: int = 1,
        state: str | None = None,
        items: Sequence[BacklogItem] | None = None,
        pending_items: Sequence[PendingItem] | None = None,
        rev: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code
        self.state = state if state is not None else type(self).state
        self.items = items
        self.pending_items = pending_items
        self.rev = rev


class RevisionConflictError(BacklogMutationError):
    """Refusal when --if-rev is missing or stale on numeric position mutations."""

    state = "revision-conflict"


class GateUnmetError(BacklogMutationError):
    """Refusal when completing an item whose verification gate is unmet."""

    state = "gate-unmet"


class NotFoundError(BacklogMutationError):
    """Refusal when a slug or numeric position cannot be found."""


class ClaimCollisionError(BacklogMutationError):
    """Refusal when start is attempted on an item actively claimed elsewhere."""

    state = "claim-collision"


class DuplicateSlugError(BacklogMutationError):
    """Refusal when a proposed slug collides with an existing item or pool."""


class InvalidItemStateError(BacklogMutationError):
    """Refusal when an item's current state forbids the requested transition."""

    state = "item-state"


class ValidationError(BacklogMutationError):
    """Refusal when request payload fails semantic validation rules."""


class CycleError(ValidationError):
    """Refusal when adding a dependency would create a cycle."""

    state = "cycle"


# ── Pure Helpers ──────────────────────────────────────────────────────────────


def _resolve_impl_hook(name: str) -> object:
    impl = sys.modules.get("work_tracker_impl") or sys.modules.get("work_tracker")
    if impl is not None and hasattr(impl, name):
        target = getattr(impl, name)
        if target is not globals().get(name) and target is not getattr(
            work_tracker_storage, name, None
        ):
            return target
    return None


def _bump_rev(meta_path: Path | None = None) -> int:
    if meta_path is None:
        hook = _resolve_impl_hook("bump_rev")
        if hook is not None:
            return hook()
    return work_tracker_storage.bump_rev(meta_path)


def _save_items(items: list[BacklogItem], items_path: Path | None = None) -> None:
    if items_path is None:
        hook = _resolve_impl_hook("save_items")
        if hook is not None:
            return hook(items)
    return work_tracker_storage.save_items(items, items_path)


def _save_pending(pending: list[PendingItem], pending_path: Path | None = None) -> None:
    if pending_path is None:
        hook = _resolve_impl_hook("save_pending")
        if hook is not None:
            return hook(pending)
    return work_tracker_storage.save_pending(pending, pending_path)


def _append_journal_event(
    entry: dict[str, object],
    *,
    journal_file: Path | None = None,
    data_dir: Path | None = None,
    verbose: bool = False,
) -> None:
    with contextlib.suppress(OSError):
        work_tracker_storage.append_journal_event(
            entry,
            journal_file=journal_file,
            data_dir=data_dir,
            verbose=verbose,
        )


def today() -> str:
    """Return today's date as an ISO-8601 string (``YYYY-MM-DD``)."""
    return date.today().isoformat()


def _validate_pending_dates(
    cmd: str, values: Mapping[str, object], *, allow_unset: bool
) -> None:
    """Refuse any set ``sent_at``/``due`` that isn't an exact ``YYYY-MM-DD``.

    ``None`` (unset on add, clear on update) always passes; ``UNSET`` ("leave
    unchanged") passes only on update, where there is something to leave. The
    regex runs before ``date.fromisoformat`` because the latter also accepts
    ``20261120`` and ISO week dates, which the store must never hold.
    """
    for name, value in values.items():
        if value is None or (allow_unset and value is UNSET):
            continue
        ok = isinstance(value, str) and _ISO_DAY.fullmatch(value) is not None
        if ok:
            try:
                date.fromisoformat(cast(str, value))
            except ValueError:
                ok = False
        if not ok:
            raise ValidationError(
                f"[{cmd}] invalid {name} {value!r} — expected a YYYY-MM-DD date"
            )


def validate_slug(slug: str, context: str = "") -> str | None:
    """Validate a candidate item slug."""
    prefix = f"[{context}] " if context else ""
    if slug in RESERVED_SLUGS:
        return f"{prefix}slug '{slug}' is a reserved word"
    if not SLUG_RE.match(slug):
        return (
            f"{prefix}invalid slug '{slug}' — must match "
            r"^[a-z0-9]+(-[a-z0-9]+)+$ (lowercase, hyphen-separated segments)"
        )
    if not (SLUG_MIN <= len(slug) <= SLUG_MAX):
        return (
            f"{prefix}slug '{slug}' length {len(slug)} out of range "
            f"[{SLUG_MIN},{SLUG_MAX}]"
        )
    return None


def build_index(items: list[BacklogItem]) -> BacklogIndex:
    """Build a slug -> item lookup for ``items``."""
    return {i["id"]: i for i in items}


def effective_blockers(item: BacklogItem, index: BacklogIndex) -> list[str]:
    """Return ``item``'s ``blocked_by`` slugs whose referent isn't terminal."""
    bb = item.get("blocked_by", [])
    if not isinstance(bb, list):
        sys.stderr.write(
            f"[effective_blockers] {item.get('id', '?')}.blocked_by is "
            f"{type(bb).__name__}, not list — coercing to []\n"
        )
        return []
    result: list[str] = []
    for s in bb:
        if not work_tracker_types.blocker_resolved(index.get(s)):
            result.append(s)
    return result


def _refuse_obe_blockers(
    cmd: str, blockers: Sequence[str], index: BacklogIndex
) -> None:
    """Refuse making work wait on an item closed as overtaken by events.

    An OBE item asserts its need is gone, so nothing new may depend on it;
    ``reopen`` it first if that was wrong. Shared by every path that writes
    ``blocked_by`` entries (``add``, the batch transaction's add, ``block``).
    """
    obe = [b for b in blockers if (dep := index.get(b)) and dep["status"] == "obe"]
    if obe:
        raise ValidationError(
            f"[{cmd}] blocked_by names an OBE item: {', '.join(obe)} -- "
            "'reopen' it first if it is still needed",
            state="obe-blocker",
        )


def detect_cycle(start: str, new_dep: str, index: BacklogIndex) -> bool:
    """Check whether adding ``new_dep`` as a blocker of ``start`` would cycle."""
    visited: set[str] = set()
    stack = [new_dep]
    while stack:
        node = stack.pop()
        if node == start:
            return True
        if node in visited:
            continue
        visited.add(node)
        dep = index.get(node)
        if dep:
            stack.extend(dep.get("blocked_by", []))
    return False


def _normalize_done_stamp(raw: object) -> datetime | None:
    """Normalize a non-empty ISO completion stamp to an aware UTC datetime."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _done_selection_stamp(item: BacklogItem) -> datetime | None:
    """Return the normalized completion key for a done item."""
    completed_at = item.get("completed_at")
    if completed_at is None or (
        isinstance(completed_at, str) and not completed_at.strip()
    ):
        completed_at = item.get("updated")
    return _normalize_done_stamp(completed_at)


def _done_selection(items: list[BacklogItem]) -> list[BacklogItem]:
    """Return the five newest eligible done items with deterministic ties."""
    candidates = [
        (item, stamp)
        for item in items
        if item.get("status") == "done"
        and (stamp := _done_selection_stamp(item)) is not None
    ]
    candidates.sort(key=lambda pair: pair[0]["id"])
    candidates.sort(key=lambda pair: pair[1], reverse=True)
    return [item for item, _stamp in candidates[:DONE_MAX_ITEMS]]


def _priority_rank(item: BacklogItem) -> int:
    """Sort rank for ``item``'s priority; lower sorts first."""
    return _PRIORITY_RANK.get(item.get("priority", "normal"), 1)


def _render_order(items: list[BacklogItem]) -> RenderOrder:
    """Bucket and sort backlog items into dashboard render order."""
    index = build_index(items)
    in_progress = sorted(
        [i for i in items if i.get("status") == "in-progress"],
        key=lambda i: i.get("updated", ""),
        reverse=True,
    )
    in_progress = sorted(in_progress, key=_priority_rank)
    open_items = [i for i in items if i.get("status") == "open"]
    ready = sorted(
        [i for i in open_items if not effective_blockers(i, index)],
        key=lambda i: i.get("created", ""),
    )
    ready = sorted(ready, key=_priority_rank)
    ready = sorted(
        ready, key=lambda i: work_tracker_formatting.slug_group(i.get("id", ""))
    )
    blocked = sorted(
        [i for i in open_items if effective_blockers(i, index)],
        key=lambda i: (len(effective_blockers(i, index)), i.get("updated", "")),
    )
    blocked = sorted(blocked, key=_priority_rank)
    blocked = sorted(
        blocked, key=lambda i: work_tracker_formatting.slug_group(i.get("id", ""))
    )
    in_review = sorted(
        [i for i in items if i.get("status") == "in-review"],
        key=lambda i: i.get("updated", ""),
    )
    in_review = sorted(in_review, key=_priority_rank)
    done = _done_selection(items)
    return in_progress, ready, blocked, in_review, done


def _pending_render_order(
    pending_items: list[PendingItem],
) -> list[PendingItem]:
    """Order unresolved pending items: reply_received group first, each newest-first."""
    unresolved = [p for p in pending_items if p.get("status") != "resolved"]
    by_recency = sorted(unresolved, key=lambda p: p.get("updated", ""), reverse=True)
    return sorted(
        by_recency,
        key=lambda p: 0 if p.get("status") == "reply_received" else 1,
    )


def _concat_order(
    pending_ordered: list[PendingItem], buckets: RenderOrder
) -> list[BacklogItem | PendingItem]:
    """Concatenate pending + all five backlog buckets into one flat render order."""
    in_progress, ready, blocked, in_review, done = buckets
    return [*pending_ordered, *in_progress, *ready, *blocked, *in_review, *done]


def _unified_order(
    items: list[BacklogItem], pending_items: list[PendingItem]
) -> list[BacklogItem | PendingItem]:
    """Return the full cross-section render order: pending first, then backlog."""
    return _concat_order(_pending_render_order(pending_items), _render_order(items))


def resolve_id(
    arg: str, items: list[BacklogItem], pending_items: list[PendingItem]
) -> tuple[str, str]:
    """Resolve a display number or slug to a ``(kind, slug)`` pair."""
    try:
        n = int(arg)
    except ValueError:
        pending_ids = {p["id"] for p in pending_items}
        if arg in pending_ids:
            return "pending", arg
        backlog_ids = {i["id"] for i in items}
        if arg in backlog_ids:
            return "backlog", arg
        raise NotFoundError(f"[resolve] not found: {arg}") from None

    ordered = _unified_order(items, pending_items)
    if not (1 <= n <= len(ordered)):
        raise NotFoundError(f"[resolve] no item at position {n}")
    resolved = ordered[n - 1]
    pending_ids = {p["id"] for p in pending_items}
    kind = "pending" if resolved["id"] in pending_ids else "backlog"
    return kind, resolved["id"]


def require_kind(cmd: str, arg: str, kind: str, expected: str) -> None:
    """Raise ValidationError if ``kind`` doesn't match ``expected``."""
    if kind != expected:
        other = (
            "pending update/list"
            if expected == "backlog"
            else "update/start/done/block/unblock"
        )
        raise ValidationError(
            f"[{cmd}] position {arg} is a {kind} item — use '{other}' instead",
            state="wrong-command",
        )


def _apply_status_transition(
    item: dict[str, object], new_status: str, stamp_field: str, done_value: str
) -> None:
    """Stamp or clear a completion timestamp as an item's status changes."""
    old_status = item.get("status")
    if new_status == done_value and old_status != done_value:
        item[stamp_field] = today()
    elif old_status == done_value and new_status != done_value:
        item.pop(stamp_field, None)
    if new_status != "in-progress":
        item.pop("claimed_by", None)


def _content_hash(item: BacklogItem) -> str:
    """SHA-256 over the reviewer-visible content fields, stable serialization."""
    payload = json.dumps(
        {k: cast(dict[str, object], item).get(k) for k in _HASHED_CONTENT_FIELDS},
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _gate_blocks(gate: Mapping[str, object] | None) -> bool:
    """Return True if `gate` blocks a done-transition (required, unpassed)."""
    return bool(gate) and bool(gate.get("required")) and gate.get("passed_at") is None


def _gate_block_message(cmd: str, item: BacklogItem) -> str | None:
    """Return a refusal message if ``item``'s gate blocks a done-transition."""
    gate = item.get("gate")
    if not _gate_blocks(gate):
        return None
    n = len(gate.get("criteria", []))
    return (
        f"[{cmd}] {item.get('id', '?')} has an unmet gate ({n} criterion/criteria "
        "unconfirmed) -- record evidence with 'run <id> -- <command>' then pass "
        "'gate-pass <id>' with a coverage payload; 'show <id>' to "
        "review the criteria."
    )


def _run_state(run: RunRecord) -> str:
    """Render a run's outcome as one short token (``exit=N``/``timeout``)."""
    if run.get("timed_out"):
        return "timeout"
    return f"exit={run.get('exit_code')}"


def _gate_pass_refusal(slug: str, problems: list[str], runs: list[RunRecord]) -> str:
    """Build a copy-pasteable refusal listing every coverage problem."""
    lines = [f"[gate-pass] coverage invalid for {slug}:"]
    lines.extend(f"  {problem}" for problem in problems)
    if runs:
        lines.append(f"recent runs for {slug} (cite as run:<run_id>):")
        for run in runs[-5:]:
            lines.append(
                f"  {run.get('run_id', '?')}  {_run_state(run)}  "
                f"{run.get('started_at', '?')}  {run.get('command', '?')}"
            )
    else:
        lines.append(
            f"no runs recorded for {slug} -- record one with: "
            "work_tracker run <id> -- <command...>"
        )
    return "\n".join(lines)


def _validate_run_citation(
    criterion: str,
    run_id: str,
    runs: list[RunRecord],
    gate: Mapping[str, object],
) -> tuple[str | None, dict[str, str] | None]:
    """Validate one ``run:<run_id>`` citation against recorded evidence."""
    run = next((r for r in runs if r.get("run_id") == run_id), None)
    if run is None:
        return (
            (
                f"criterion {criterion}: unknown run id '{run_id}' "
                "(no such run recorded for this item)"
            ),
            None,
        )
    if run.get("timed_out") or run.get("exit_code") != 0:
        return (
            (
                f"criterion {criterion}: cited run {run_id} is failed or "
                f"timed out (exit={run.get('exit_code')}, "
                f"timed_out={run.get('timed_out')})"
            ),
            None,
        )
    started_at = work_tracker_storage.parse_journal_ts(run.get("started_at"))
    set_at = work_tracker_storage.parse_journal_ts(gate.get("set_at"))
    if started_at is None:
        return (
            f"criterion {criterion}: cited run {run_id} has no parseable started_at",
            None,
        )
    if set_at is not None and started_at < set_at:
        return (
            (
                f"criterion {criterion}: cited run {run_id} is stale "
                f"(started_at {run.get('started_at')} pre-dates gate set_at "
                f"{gate.get('set_at')})"
            ),
            None,
        )
    return None, {"kind": "run", "run_id": run_id}


def _purge_inbound_refs(
    removed_slugs: set[str],
    items: list[BacklogItem],
    pending_items: list[PendingItem],
) -> None:
    """Strip every reference to ``removed_slugs`` from surviving records."""
    if not removed_slugs:
        return
    for item in items:
        if item.get("id") in removed_slugs:
            continue
        bb = item.get("blocked_by") or []
        if any(s in removed_slugs for s in bb):
            item["blocked_by"] = [s for s in bb if s not in removed_slugs]
    for p in pending_items:
        if p.get("id") in removed_slugs:
            continue
        blocking = p.get("blocking") or []
        if any(s in removed_slugs for s in blocking):
            p["blocking"] = [s for s in blocking if s not in removed_slugs]


# ── Claim Machinery ───────────────────────────────────────────────────────────


def _claim_ttl_seconds() -> float:
    """Return configured claim TTL in seconds."""
    try:
        return float(
            _env("WORK_TRACKER_CLAIM_TTL_SECONDS", str(DEFAULT_CLAIM_TTL_SECONDS))
        )
    except (ValueError, TypeError):
        return float(DEFAULT_CLAIM_TTL_SECONDS)


def _claim_within_ttl(claim_last_active: str) -> bool:
    """True if a claim's activity stamp is parseable and inside the claim TTL."""
    if not claim_last_active:
        return False
    try:
        ts_str = claim_last_active.replace("Z", "+00:00")
        dt = datetime.fromisoformat(ts_str)
    except (ValueError, TypeError):
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    elapsed = (datetime.now(UTC) - dt).total_seconds()
    return elapsed < _claim_ttl_seconds()


def _is_unanchored_claim(claim: dict[str, object]) -> bool:
    """Return whether owner discovery fell back to the invoking child PID."""
    pid = int(claim.get("pid") or 0) if str(claim.get("pid", "")).isdigit() else 0
    owner_pid = (
        int(claim.get("owner_pid")) if str(claim.get("owner_pid", "")).isdigit() else 0
    )
    return pid > 0 and owner_pid == pid


def _pid_namespace_identity() -> str | None:
    """Return the current Linux PID-namespace identity, if observable."""
    hook = _resolve_impl_hook("_pid_namespace_identity")
    if hook is not None:
        return hook()
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return None


def _claim_uses_ttl(claim: dict[str, object]) -> bool:
    """Return whether a claim's PIDs cannot safely be checked by this process."""
    if _is_unanchored_claim(claim):
        return True
    if "pid_namespace" not in claim:
        return False
    claim_namespace = claim.get("pid_namespace")
    current_namespace = _pid_namespace_identity()
    return (
        not isinstance(claim_namespace, str)
        or not claim_namespace
        or current_namespace is None
        or claim_namespace != current_namespace
    )


def _is_pid_alive(pid: int) -> bool:
    """Check whether a process with `pid` is currently alive on the local machine."""
    hook = _resolve_impl_hook("_is_pid_alive")
    if hook is not None:
        return hook(pid)
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except OSError as e:
        import errno

        return e.errno == errno.EPERM
    else:
        return True


def _proc_info(pid: int) -> tuple[int, str] | None:
    """Return (ppid, space-joined cmdline) for pid, or None if unreadable."""
    hook = _resolve_impl_hook("_proc_info")
    if hook is not None:
        return hook(pid)
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        fields = stat[stat.rfind(")") + 2 :].split()
        ppid = int(fields[1])
        cmdline = (
            Path(f"/proc/{pid}/cmdline")
            .read_bytes()
            .replace(b"\x00", b" ")
            .decode("utf-8", "replace")
            .strip()
        )
    except (OSError, ValueError, IndexError):
        pass
    else:
        return (ppid, cmdline)
    try:
        res = subprocess.run(
            ["ps", "-o", "ppid=", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if res.returncode != 0:
            return None
        parts = res.stdout.strip().split(None, 1)
        if len(parts) != 2:
            return None
        return (int(parts[0]), parts[1].strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _argv0_basename(cmd: str) -> str:
    """Basename of a cmdline's first token, stripping a leading login dash."""
    argv0 = cmd.split(" ", 1)[0].strip()
    argv0 = argv0.removeprefix("-")
    return os.path.basename(argv0)


def _is_ephemeral_shell(cmd: str) -> bool:
    """Check whether a shell command invocation is an ephemeral subshell/script."""
    tokens = cmd.split()
    if len(tokens) <= 1:
        return False
    for arg in tokens[1:]:
        if arg == "--":
            continue
        if arg.startswith("-") and not arg.startswith("--"):
            if "c" in arg:
                return True
        elif arg.startswith("--command") or not arg.startswith("-"):
            return True
    return False


def _find_owner_pid(
    start_pid: int | None = None,
) -> tuple[int, list[dict[str, object]]]:
    """Find the session-owner PID for a claim, walking the ancestor chain."""
    pid = start_pid if start_pid is not None else os.getpid()
    seen: list[tuple[int, str]] = []
    candidates: list[int] = []
    owner: int | None = None
    cur = pid
    for _ in range(_OWNER_HOP_CAP):
        info = _proc_info(cur)
        if info is None:
            break
        ppid, cmd = info
        seen.append((cur, cmd))
        at_boundary = ppid <= 1
        if cmd:
            base = _argv0_basename(cmd)
            if base in _DAEMON_BASENAMES:
                break
            if base in _HARNESS_BASENAMES and cur != pid:
                owner = cur
                break
            if base in _SHELL_BASENAMES:
                if _is_ephemeral_shell(cmd):
                    if at_boundary:
                        break
                    cur = ppid
                    continue
                if not candidates:
                    owner = cur
                break
            if cur != pid:
                candidates.append(cur)
        if at_boundary:
            break
        cur = ppid
    if owner is None:
        owner = candidates[0] if candidates else pid
    owner_cmd = next((c for p, c in seen if p == owner), "")
    kept = seen[:4]
    ancestors = [{"pid": p, "cmd": c[:_ANCESTOR_CMD_MAX]} for p, c in kept]
    if owner != pid and all(a["pid"] != owner for a in ancestors):
        ancestors.append({"pid": owner, "cmd": owner_cmd[:_ANCESTOR_CMD_MAX]})
    return owner, ancestors


def _detect_harness(explicit: str | None = None) -> str:
    """Detect current agent/environment harness name."""
    if explicit:
        return explicit.strip()
    if env := _env("WORK_TRACKER_HARNESS"):
        return env.strip()
    if os.environ.get("PI_SESSION") or os.environ.get("PI_CODING_AGENT"):
        return "pi"
    if os.environ.get("CLAUDE_CODE") or os.environ.get("ANTHROPIC_CLI"):
        return "claude"
    if (
        os.environ.get("ANTIGRAVITY")
        or os.environ.get("AGY_SESSION")
        or os.environ.get("ANTIGRAVITY_AGENT")
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        or os.environ.get("AI_AGENT") == "antigravity"
    ):
        return "agy"
    if os.environ.get("OPENCODE_GATEWAY") or os.environ.get("OPENCODE"):
        return "opencode"
    if (
        os.environ.get("GITHUB_COPILOT")
        or os.environ.get("COPILOT")
        or os.environ.get("COPILOT_CLI")
    ):
        return "copilot"
    return "cli"


def _make_claim(
    harness: str | None = None,
    *,
    data_dir: Path | None = None,
    machine_id_file: Path | None = None,
) -> dict[str, object]:
    """Create a fresh claim dictionary for the current session."""
    h = _detect_harness(harness)
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    owner_pid, ancestors = _find_owner_pid()
    return {
        "harness": h,
        "machine_id": work_tracker_storage.machine_id(machine_id_file, data_dir),
        "pid": os.getpid(),
        "owner_pid": owner_pid,
        "pid_namespace": _pid_namespace_identity(),
        "ancestors": ancestors,
        "claimed_at": now_iso,
        "last_active": now_iso,
    }


_CLAIM_RELEASING_COMMANDS: Final = frozenset({"reopen", "obe"})
"""Commands that end a claim without minting a replacement (vs ``start``)."""


def _check_claim_collision(
    item: BacklogItem,
    current_harness: str,
    current_machine: str,
    current_pid: int,
    force: bool = False,
    quiet: bool = False,
    current_owner_pid: int = 0,
    *,
    current_rev: int = 0,
    journal_path: Path | None = None,
    verbose: bool = False,
    cmd: str = "start",
) -> str | None:
    """Check claim collision, raising ClaimCollisionError or returning takeover notice.

    ``cmd`` selects the message vocabulary: ``start`` acquires a claim ("take
    over"/"Taking over claim."), while ``reopen`` and ``obe`` release one and
    mint no replacement ("release"/"Releasing claim.") — the semantics differ enough
    that reusing start's wording verbatim would point users at the wrong
    command's ``--force`` and describe a takeover that does not happen.
    """
    releasing = cmd in _CLAIM_RELEASING_COMMANDS
    take_phrase = "release" if releasing else "take over"
    notice_phrase = "Releasing" if releasing else "Taking over"
    past_phrase = "released" if releasing else "took over"
    claim = cast(dict[str, object], item.get("claimed_by"))
    if not isinstance(claim, dict):
        return None
    claim_harness = str(claim.get("harness", "unknown"))
    claim_machine = str(claim.get("machine_id", ""))
    claim_pid = int(claim.get("pid") or 0) if str(claim.get("pid", "")).isdigit() else 0
    claim_owner_pid = (
        int(claim.get("owner_pid")) if str(claim.get("owner_pid", "")).isdigit() else 0
    )
    claim_last_active = str(claim.get("last_active") or claim.get("claimed_at") or "")
    ttl_only = _claim_uses_ttl(claim)

    if (
        not ttl_only
        and claim_machine == current_machine
        and claim_pid == current_pid
        and current_pid > 0
    ):
        return None

    if (
        not ttl_only
        and claim_machine == current_machine
        and claim_owner_pid > 0
        and claim_owner_pid == current_owner_pid
        and current_owner_pid > 0
    ):
        return None

    if force:
        anchor_pid = claim_owner_pid if claim_owner_pid > 0 else claim_pid
        if claim_machine == current_machine:
            stolen_live = (
                _claim_within_ttl(claim_last_active)
                if ttl_only
                else anchor_pid > 0 and _is_pid_alive(anchor_pid)
            )
        else:
            stolen_live = _claim_within_ttl(claim_last_active)
        if stolen_live:
            _append_journal_event(
                work_tracker_storage.journal_entry(
                    "claim-theft",
                    "backlog",
                    current_rev,
                    slug=str(item.get("id", "?")),
                    detail=(
                        f"--force {past_phrase} live {claim_harness} claim "
                        f"(PID {anchor_pid}, machine {claim_machine[:6]})"
                    ),
                    diagnostic=True,
                ),
                journal_file=journal_path,
                verbose=verbose,
            )
        return None

    if claim_machine == current_machine and not ttl_only and claim_owner_pid > 0:
        if _is_pid_alive(claim_owner_pid):
            raise ClaimCollisionError(
                f"[{cmd}] {item.get('id', '?')} is actively claimed by {claim_harness} "
                f"(PID {claim_owner_pid} on this machine). Use --force to {take_phrase} the claim."
            )
        return (
            f"[{cmd}] Previous claim by {claim_harness} (PID {claim_owner_pid}) is dead. "
            f"{notice_phrase} claim."
        )

    if claim_machine == current_machine and not ttl_only and claim_pid > 0:
        if _is_pid_alive(claim_pid):
            raise ClaimCollisionError(
                f"[{cmd}] {item.get('id', '?')} is actively claimed by {claim_harness} "
                f"(PID {claim_pid} on this machine). Use --force to {take_phrase} the claim."
            )
        return (
            f"[{cmd}] Previous claim by {claim_harness} (PID {claim_pid}) is dead. "
            f"{notice_phrase} claim."
        )

    ttl = _claim_ttl_seconds()
    if claim_last_active:
        try:
            ts_str = claim_last_active.replace("Z", "+00:00")
            dt = datetime.fromisoformat(ts_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            now = datetime.now(UTC)
            elapsed = (now - dt).total_seconds()
            if elapsed < ttl:
                rem_mins = int((ttl - elapsed) / 60)
                raise ClaimCollisionError(
                    f"[{cmd}] {item.get('id', '?')} was claimed by {claim_harness} on machine {claim_machine[:6]} "
                    f"{int(elapsed / 60)}m ago (active for {rem_mins}m more). Use --force to {take_phrase}."
                )
            return (
                f"[{cmd}] Previous claim by {claim_harness} expired (idle {int(elapsed / 60)}m). "
                f"{notice_phrase} claim."
            )
        except (ValueError, TypeError):
            pass
    return None


# ── Path & Execution Helpers ──────────────────────────────────────────────────


def _repo_root_for_path(path: str) -> Path | None:
    """Resolve a path to its enclosing git worktree root."""
    candidate = Path(path).expanduser()
    start: Path | None = candidate if candidate.is_dir() else None
    if start is None:
        for ancestor in candidate.parents:
            if ancestor.is_dir():
                start = ancestor
                break
    if start is None:
        return None
    result = cli_common.run_git(
        ["rev-parse", "--path-format=absolute", "--show-toplevel"],
        cwd=start,
        timeout=5,
    )
    if result is None or result.returncode != 0:
        return None
    top = result.stdout.strip()
    if not top:
        return None
    p = Path(top)
    return p if p.is_dir() else None


def _committed_work_refusals(
    cmd: str, slug: str, item: BacklogItem
) -> tuple[list[str], list[str]]:
    """The item's attributable local work: refusal lines, and advisory lines
    for damaged worktrees that are not its own (worktree_provenance owns the
    git mechanics and every fail-closed boundary; this is the lifecycle
    policy). The merge target is the item's declared ``integration_branch``
    when set, else the local default branch. Empty refusals = allow."""
    target_branch = item.get("integration_branch")
    warnings: list[str] = []
    inspections = worktree_provenance.inspect_item_worktrees(
        related_files=item.get("related_files") or [],
        slug=slug,
        cwd=Path.cwd(),
        target_branch=target_branch,
        warnings=warnings,
    )
    into = target_branch or "the local default branch"
    refusals: list[str] = []
    for insp in inspections:
        if insp.problem is not None:
            refusals.append(f"{insp.target}: {insp.problem}")
        elif insp.dirty:
            refusals.append(f"{insp.target}: uncommitted changes ({insp.dirty_sample})")
        elif insp.head_ancestor_of_default is False:
            refusals.append(
                f"{insp.target}: commits not on {insp.default_ref} — merge the "
                f"branch into {into} first"
            )
    return refusals, warnings


def _committed_work_message(cmd: str, slug: str, refusals: list[str]) -> str:
    """One actionable diagnostic: what is unsaved where, plus the two
    escape hatches (squash-merge cleanup and detached HEAD) so the fix is
    obvious rather than a dead end."""
    return (
        f"[{cmd}] {slug}: refusing — the item's local work is not saved "
        "(uncommitted or unmerged): "
        + "; ".join(refusals)
        + ". Squash- or rebase-merged instead? Delete the stale local branch "
        "or worktree AFTER a human confirms the content reached the merge "
        "target. Detached HEAD? Check the item branch back out."
    )


@dataclass(frozen=True)
class _PrepassVerdict:
    """The unlocked pre-pass's refusal lines (empty = allow), its advisory
    warnings, and the ``integration_branch`` they were computed against, so the
    locked section can refuse when a concurrent ``update`` changed it."""

    refusals: list[str]
    integration_branch: str | None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class _PrepassReadFailure:
    """The unlocked store read failed before committed-work inspection."""


def _prepass_committed_work(
    cmd: str,
    slug_or_id: str,
    paths: Mapping[str, Path | None],
) -> _PrepassVerdict | _PrepassReadFailure | None:
    """Unlocked advisory pre-pass for review/approve/done/obe: resolve the item
    and run the read-only git inspection OUTSIDE the storage lock, so
    bounded subprocess calls never stall a concurrent session's mutation.

    Returns the verdict (empty refusals = allow), ``_PrepassReadFailure``
    when an unlocked store load fails, or None for an expected validation
    refusal that the locked section will raise with authoritative precedence.
    The inspection call itself sits outside every broad except: its
    failures arrive as ``problem`` entries (deny), and a genuine bug
    propagates loudly rather than collapsing into an allow."""
    try:
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
    except Exception:
        return _PrepassReadFailure()
    try:
        kind, slug = resolve_id(slug_or_id, items, pending_items)
        if kind != "backlog":
            return None
        item = build_index(items).get(slug)
        if item is None:
            return None
        if cmd == "done":
            if item.get("status") in ("in-review", "obe"):
                return None
        elif cmd == "review":
            if item.get("status") not in ("in-progress", "in-review"):
                return None
        elif cmd == "approve":
            if item.get("status") != "in-review":
                return None
            if item.get("review_content_hash") != _content_hash(item):
                return None
        elif cmd == "obe":
            if item.get("status") != "open":
                return None
        else:  # pragma: no cover — callers pass only the four commands
            return None
        if cmd in ("done", "approve") and _gate_block_message(cmd, item):
            return None
    except BacklogMutationError:
        return None  # resolve_id's typed refusal — the locked section raises its own
    refusals, warnings = _committed_work_refusals(cmd, slug, item)
    return _PrepassVerdict(
        refusals=refusals,
        integration_branch=item.get("integration_branch"),
        warnings=tuple(warnings),
    )


def _prepass_warnings(
    verdict: _PrepassVerdict | _PrepassReadFailure | None,
) -> tuple[str, ...]:
    """The pre-pass's advisory lines, for the renderer to print on stderr.

    Warnings never decide anything, so a skipped or failed pre-pass carries
    none: an item whose transition is about to be refused for another reason
    does not also need to hear about someone else's damaged worktree."""
    if isinstance(verdict, _PrepassVerdict):
        return verdict.warnings
    return ()


def _raise_on_prepass(
    cmd: str,
    slug: str,
    item: BacklogItem,
    verdict: _PrepassVerdict | _PrepassReadFailure | None,
) -> None:
    """Locked-section consumer of the pre-pass: refuse when the item's
    ``integration_branch`` changed since the verdict was computed (a racing
    ``update``), then on any refusal line."""
    if verdict is None:
        return
    if isinstance(verdict, _PrepassReadFailure):
        raise InvalidItemStateError(
            f"[{cmd}] {slug}: refusing — committed-work precheck could not read "
            "the backlog store — retry",
            state="retry",
        )
    if verdict.integration_branch != item.get("integration_branch"):
        raise InvalidItemStateError(
            f"[{cmd}] {slug}: refusing — integration_branch changed while the "
            "committed-work check ran — retry",
            state="retry",
        )
    if verdict.refusals:
        raise InvalidItemStateError(
            _committed_work_message(cmd, slug, verdict.refusals),
            state="committed-work",
        )


def _derive_run_cwd(
    item: BacklogItem | None,
    explicit_cwd: str | None,
    *,
    in_progress_ids: set[str],
) -> Path:
    """Determine the working directory for ``work_tracker run``.

    An explicit ``--cwd`` is used as given. Otherwise the run goes to the
    checkout :func:`worktree_provenance.resolve_run_checkout` attributes to
    the item -- its linked worktree, or a main checkout that already holds
    its work -- and is refused when no checkout can be trusted to. With no
    related repository at all, the session cwd is used.
    """
    if explicit_cwd is not None:
        p = Path(explicit_cwd).expanduser().resolve()
        if not p.is_dir():
            raise ValidationError(
                f"[run] specified cwd '{explicit_cwd}' is not a directory"
            )
        return p

    if item is not None:
        checkout = worktree_provenance.resolve_run_checkout(
            related_files=item.get("related_files", []),
            slug=str(item["id"]),
            in_progress_ids=in_progress_ids | {str(item["id"])},
            target_branch=item.get("integration_branch"),
            cwd=Path.cwd(),
        )
        if checkout.problem is not None:
            raise ValidationError(f"[run] {checkout.problem}")
        if checkout.path is not None:
            return checkout.path

    return Path.cwd()


def enforce_rev_guard(
    cmd: str,
    id_arg: str,
    if_rev_arg: int | None,
    current_rev: int,
    items: list[BacklogItem],
    pending_items: list[PendingItem],
) -> None:
    """Refuse a numeric-id mutation that lacks a fresh --if-rev."""
    try:
        int(id_arg)
    except (ValueError, TypeError):
        return

    if if_rev_arg is None:
        msg = (
            f"[{cmd}] numeric id '{id_arg}' requires --if-rev <N> to guard "
            f"against a stale position — refusing (no write).\n"
            f"[{cmd}] current rev is {current_rev}. Re-confirm your target "
            f"below, then retry with --if-rev {current_rev}."
        )
        raise RevisionConflictError(
            msg,
            items=items,
            pending_items=pending_items,
            rev=current_rev,
        )

    if if_rev_arg != current_rev:
        msg = (
            f"[{cmd}] stale rev: --if-rev {if_rev_arg} given, current is "
            f"{current_rev} — the backlog changed since you last read it. "
            f"Refusing (no write)."
        )
        raise RevisionConflictError(
            msg,
            items=items,
            pending_items=pending_items,
            rev=current_rev,
        )


def _storage_bundle(items_path: Path | None) -> dict[str, Path | None]:
    """Derive explicit file paths when items_path is given, else None defaults."""
    if items_path is None:
        return {
            "items_path": None,
            "archive_path": None,
            "pending_path": None,
            "meta_path": None,
            "lock_file": None,
            "journal_path": None,
            "runs_path": None,
            "data_dir": None,
            "machine_id_file": None,
        }
    data_dir = items_path.parent
    return {
        "items_path": items_path,
        "archive_path": data_dir / "items-archive.json",
        "pending_path": data_dir / "pending_items.json",
        "meta_path": data_dir / "_meta.json",
        "lock_file": data_dir / ".backlog.lock",
        "journal_path": data_dir / "journal.jsonl",
        "runs_path": data_dir / "runs.jsonl",
        "data_dir": data_dir,
        "machine_id_file": data_dir / "_machine_id",
    }


# ── Acceptance & verifier-token helpers ───────────────────────────────────────


def _resolve_data_dir(data_dir: Path | None) -> Path:
    return work_tracker_storage.data_dir() if data_dir is None else data_dir


def _verifier_token_path_for(data_dir: Path | None, slug: str) -> Path:
    return _resolve_data_dir(data_dir) / "verifier" / f"{slug}.token"


def _verifier_token_new_path_for(data_dir: Path | None, slug: str) -> Path:
    return _resolve_data_dir(data_dir) / "verifier" / f"{slug}.token.new"


def _token_sha256(token: str) -> str:
    """The sha256 hex digest stored on the item for a verifier token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _generate_verifier_token() -> str:
    """A fresh 256-bit random token (64 hex chars)."""
    return secrets.token_hex(32)


def _write_token_new(path: Path, token: str) -> None:
    """Write the in-flight publication file (0600), never the final path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, token.encode("utf-8"))
    finally:
        os.close(fd)


def _read_token_file(path: Path) -> str | None:
    """Read a token file's content, stripped; None when missing/unreadable."""
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return raw or None


def _token_matches(item: Mapping[str, object], token: str) -> bool:
    """True when ``token`` hashes to ``item``'s stored ``verifier_token_sha256``."""
    acc = item.get("acceptance")
    if not isinstance(acc, dict):
        return False
    want = acc.get("verifier_token_sha256")
    return isinstance(want, str) and want == _token_sha256(token)


def _recover_verifier_token(
    item: Mapping[str, object], data_dir: Path | None, slug: str
) -> None:
    """Finalize or discard a leftover ``<slug>.token.new`` from a crashed publish.

    A matching hash is renamed into place (the crash hit between the item
    save and the publish rename); a non-matching one is deleted (the crash
    hit before the item save, so the on-disk hash is the older token's).
    """
    new_path = _verifier_token_new_path_for(data_dir, slug)
    if not new_path.exists():
        return
    token = _read_token_file(new_path)
    if token is not None and _token_matches(item, token):
        with contextlib.suppress(OSError):
            os.replace(new_path, _verifier_token_path_for(data_dir, slug))
    else:
        with contextlib.suppress(OSError):
            new_path.unlink()


def _acceptance_texts(acc: Mapping[str, object] | None) -> list[str]:
    """The acceptance criterion texts in order, from a stored acceptance."""
    if not isinstance(acc, dict):
        return []
    criteria = acc.get("criteria")
    if not isinstance(criteria, list):
        return []
    return [
        c.get("text")
        for c in criteria
        if isinstance(c, dict) and isinstance(c.get("text"), str)
    ]


def _criteria_equal(a: list[dict[str, object]], b: list[object]) -> bool:
    """Ordered structural equality over criteria (text + refs, all of repo/path/clause).

    The acceptance no-op check must compare refs too: changing a criterion's
    cited contract file while keeping its text is a real change, not a no-op,
    otherwise ``contract-touch`` would keep pointing at the stale file.
    """
    if len(a) != len(b):
        return False
    for ca, cb in zip(a, b):
        if not isinstance(cb, dict):
            return False
        if ca.get("text") != cb.get("text"):
            return False
        refs_a = ca.get("refs") or []
        refs_b = cb.get("refs") or []
        if len(refs_a) != len(refs_b):
            return False
        for ra, rb in zip(refs_a, refs_b):
            if not isinstance(rb, dict):
                return False
            if (ra.get("repo"), ra.get("path"), ra.get("clause")) != (
                rb.get("repo"),
                rb.get("path"),
                rb.get("clause"),
            ):
                return False
    return True


def _acceptance_refs(
    acc: Mapping[str, object] | None,
) -> list[tuple[str, str, str, str]]:
    """(criterion_text, repo, path, clause) tuples across every criterion's refs."""
    if not isinstance(acc, dict):
        return []
    criteria = acc.get("criteria")
    if not isinstance(criteria, list):
        return []
    refs: list[tuple[str, str, str, str]] = []
    for c in criteria:
        if not isinstance(c, dict):
            continue
        text = c.get("text")
        for r in c.get("refs") or []:
            if not isinstance(r, dict):
                continue
            repo = r.get("repo")
            path = r.get("path")
            clause = r.get("clause")
            if (
                isinstance(text, str)
                and isinstance(repo, str)
                and isinstance(path, str)
                and isinstance(clause, str)
            ):
                refs.append((text, repo, path, clause))
    return refs


def _acceptance_frozen(item: Mapping[str, object]) -> bool:
    """True when acceptance can no longer be replaced without ``--operator-override``.

    Freezing is permanent once any work has started: status left ``open``,
    ``worked_by`` non-empty, or a claim still present (a malformed record
    with a live claim at first set counts as worked).
    """
    if item.get("status") != "open":
        return True
    if item.get("worked_by"):
        return True
    return bool(isinstance(item.get("claimed_by"), dict))


def _validate_acceptance_shape(acc: Mapping[str, object]) -> list[str]:
    """One message per shape problem; empty list = valid."""
    if not isinstance(acc, Mapping):
        return ["'acceptance' must be an object"]
    problems: list[str] = []
    criteria = acc.get("criteria")
    if not isinstance(criteria, list) or not criteria:
        problems.append("'acceptance.criteria' must be a non-empty list")
        return problems
    for i, c in enumerate(criteria):
        if not isinstance(c, dict):
            problems.append(f"acceptance.criteria[{i}] must be an object")
            continue
        text = c.get("text")
        if not isinstance(text, str) or not text.strip():
            problems.append(f"acceptance.criteria[{i}].text must be a non-empty string")
        refs = c.get("refs")
        if refs is None:
            continue
        if not isinstance(refs, list):
            problems.append(f"acceptance.criteria[{i}].refs must be a list")
            continue
        for j, ref in enumerate(refs):
            if not isinstance(ref, dict):
                problems.append(f"acceptance.criteria[{i}].refs[{j}] must be an object")
                continue
            for key in ("repo", "path", "clause"):
                if not isinstance(ref.get(key), str):
                    problems.append(
                        f"acceptance.criteria[{i}].refs[{j}].{key} must be a string"
                    )
    if not isinstance(acc.get("independent_verifier"), bool):
        problems.append("'acceptance.independent_verifier' must be a boolean")
    return problems


def _normalize_acceptance_criteria(
    acc: Mapping[str, object],
) -> list[dict[str, object]]:
    """Coerce a validated acceptance payload's criteria to the stored shape."""
    criteria: list[dict[str, object]] = []
    for c in acc.get("criteria") or []:
        if not isinstance(c, dict):
            continue
        criteria.append(
            {
                "text": str(c.get("text")),
                "refs": [
                    {
                        "repo": str(r.get("repo", "")),
                        "path": str(r.get("path", "")),
                        "clause": str(r.get("clause", "")),
                    }
                    for r in c.get("refs") or []
                    if isinstance(r, dict)
                ],
            }
        )
    return criteria


def _apply_acceptance_to_gate(
    item: dict[str, object], new_texts: list[str], old_texts: list[str]
) -> None:
    """Set the item's gate to the new acceptance plus surviving worker extras.

    The gate becomes ``required: true`` with criteria = new acceptance
    texts + the previous gate's criteria that were not among the *previous*
    acceptance texts (deduped, order preserved), and any prior pass is
    invalidated — obsolete acceptance text never lingers, and re-classifying
    orphans older evidence via a refreshed ``set_at``.
    """
    old_text_set = set(old_texts)
    extra: list[str] = []
    gate = item.get("gate")
    if isinstance(gate, dict):
        extra = [c for c in (gate.get("criteria") or []) if c not in old_text_set]
    seen: set[str] = set()
    criteria: list[str] = []
    for text in [*new_texts, *extra]:
        if text not in seen:
            seen.add(text)
            criteria.append(text)
    item["gate"] = {
        "required": True,
        "criteria": criteria,
        "passed_at": None,
        "set_at": datetime.now(UTC).isoformat(),
    }


def _invalidate_passed_gate(
    item: dict[str, object], *, refresh_set_at: bool = True
) -> None:
    """Clear a passed gate's evidence, refreshing ``set_at`` only when asked.

    Applied on any transition into in-progress for acceptance-bearing items;
    a legacy item's passed gate is deliberately left untouched. Refreshing
    ``set_at`` orphans run evidence recorded before the transition: it belongs
    on transitions that undo a completion or rework (``reject``, and ``start``
    from ``done``), not on a plain reclaim (``start`` from ``open`` or
    ``in-progress``), where the criteria are unchanged and previously recorded
    runs stay citable.
    """
    gate = item.get("gate")
    if isinstance(gate, dict):
        gate["passed_at"] = None
        gate.pop("passed_via", None)
        gate.pop("coverage", None)
        gate.pop("verified_by", None)
        if refresh_set_at:
            gate["set_at"] = datetime.now(UTC).isoformat()


def _has_acceptance(item: Mapping[str, object]) -> bool:
    acc = item.get("acceptance")
    return isinstance(acc, dict) and bool(acc.get("criteria"))


def _store_acceptance(
    item: dict[str, object],
    *,
    data_dir: Path | None,
    slug: str,
    new_criteria: list[dict[str, object]],
    new_iv: bool,
    existing_acc: Mapping[str, object] | None,
    history_kind: str | None,
    history: list[dict[str, object]],
    previous: Mapping[str, object],
) -> str | None:
    """Set ``item['acceptance']`` (and the implied gate) from normalized inputs.

    Returns the fresh token plaintext when ``independent_verifier`` is on (the
    caller publishes it after the item save), else None. Appends a history
    entry when ``history_kind`` is set (``replace``/``override``/``rotate``).
    The ``.token.new`` file is written here (0600); publication is the
    caller's job, after the item with the matching hash is persisted.
    """
    now = datetime.now(UTC).isoformat()
    harness = _detect_harness(None)
    new_history = list(history)
    if history_kind is not None:
        new_history.append(
            {
                "at": now,
                "kind": history_kind,
                "by": {"harness": harness},
                "previous": {
                    "criteria": list(previous.get("criteria", [])),
                    "independent_verifier": bool(previous.get("independent_verifier")),
                },
            }
        )
    acc: dict[str, object] = {
        "criteria": new_criteria,
        "independent_verifier": new_iv,
        "set_at": now,
        "set_by": {"harness": harness},
        "history": new_history,
    }
    token: str | None = None
    if new_iv:
        token = _generate_verifier_token()
        acc["verifier_token_sha256"] = _token_sha256(token)
        _write_token_new(_verifier_token_new_path_for(data_dir, slug), token)
    # Turning the verifier off (or never on) deletes no token here: the old
    # token must stay valid until the updated item is persisted. The caller
    # removes the now-orphaned token file after the save.
    item["acceptance"] = acc
    old_texts = _acceptance_texts(existing_acc)
    _apply_acceptance_to_gate(item, [str(c["text"]) for c in new_criteria], old_texts)
    return token


def _publish_verifier_token(data_dir: Path | None, slug: str) -> None:
    """Rename the in-flight ``.token.new`` into place after the item save."""
    new_path = _verifier_token_new_path_for(data_dir, slug)
    if new_path.exists():
        with contextlib.suppress(OSError):
            os.replace(new_path, _verifier_token_path_for(data_dir, slug))


def _gate_covers_acceptance(item: Mapping[str, object]) -> bool:
    """True when the gate is required, passed, and a superset of acceptance texts."""
    gate = item.get("gate")
    if not isinstance(gate, dict) or not gate.get("required"):
        return False
    if gate.get("passed_at") is None:
        return False
    acc_texts = _acceptance_texts(item.get("acceptance"))
    gate_criteria = set(gate.get("criteria") or [])
    return all(t in gate_criteria for t in acc_texts)


def _completion_acceptance_block(
    cmd: str, item: Mapping[str, object]
) -> tuple[str, str] | None:
    """Refusal ``(message, state)`` when acceptance blocks a done-transition.

    ``None`` = allow. The state tells the footer's next step apart: a gate that
    is required but unpassed needs evidence + ``gate-pass``; a gate that does
    not cover acceptance needs ``gate-set``; a missing independent verifier
    needs a handoff.
    """
    if not _has_acceptance(item):
        return None
    gate = item.get("gate")
    if not isinstance(gate, dict) or not gate.get("required"):
        return (
            (
                f"[{cmd}] {item.get('id', '?')} has acceptance criteria but no required "
                "gate covering them -- run 'gate-set' with the acceptance texts plus "
                "any worker extras, then 'gate-pass'."
            ),
            "gate-setup",
        )
    if gate.get("passed_at") is None:
        return (
            (
                f"[{cmd}] {item.get('id', '?')} has an unmet gate -- record evidence "
                "and 'gate-pass' before completing."
            ),
            "gate-unmet",
        )
    acc_texts = _acceptance_texts(item.get("acceptance"))
    gate_criteria = set(gate.get("criteria") or [])
    missing = [t for t in acc_texts if t not in gate_criteria]
    if missing:
        return (
            (
                f"[{cmd}] {item.get('id', '?')} gate does not cover every acceptance "
                f"criterion; missing: {missing}"
            ),
            "gate-setup",
        )
    acc = item.get("acceptance")
    if (
        isinstance(acc, dict)
        and acc.get("independent_verifier")
        and not gate.get("verified_by")
    ):
        return (
            (
                f"[{cmd}] {item.get('id', '?')} requires an independent verifier -- "
                "a verifier token must pass 'gate-pass' first."
            ),
            "verifier",
        )
    return None


def _git_show_toplevel(repo_dir: str) -> str | None:
    r = cli_common.run_git(["rev-parse", "--show-toplevel"], cwd=repo_dir, timeout=10)
    if r is None or r.returncode != 0 or not r.stdout.strip():
        return None
    return str(Path(r.stdout.strip()).resolve())


def _main_checkout_root(repo_dir: str) -> str | None:
    """The main checkout root: realpath of the parent of ``--git-common-dir``."""
    r = cli_common.run_git(["rev-parse", "--git-common-dir"], cwd=repo_dir, timeout=10)
    if r is None or r.returncode != 0 or not r.stdout.strip():
        return None
    common = Path(r.stdout.strip())
    if not common.is_absolute():
        common = Path(repo_dir).resolve() / common
    return str(common.resolve().parent)


def _parse_name_status(raw: bytes) -> list[tuple[str, str | None, str | None]]:
    """Parse NUL-delimited ``--name-status -z`` output into (status, old, new)."""
    tokens = raw.split(b"\0")
    out: list[tuple[str, str | None, str | None]] = []
    i = 0
    while i < len(tokens):
        if not tokens[i]:
            i += 1
            continue
        status = tokens[i].decode("utf-8", "replace")
        i += 1
        if status[:1] in ("R", "C"):
            old = tokens[i].decode("utf-8", "replace") if i < len(tokens) else None
            new = (
                tokens[i + 1].decode("utf-8", "replace")
                if i + 1 < len(tokens)
                else None
            )
            i += 2
            out.append((status, old, new))
        else:
            path = tokens[i].decode("utf-8", "replace") if i < len(tokens) else None
            i += 1
            out.append((status, None, path))
    return out


def _run_git_name_status(
    repo_dir: str, argv: list[str]
) -> list[tuple[str, str | None, str | None]] | None:
    """Run a name-status git command; ``None`` on failure, ``[]`` on empty diff.

    The ``None``/``[]`` distinction is load-bearing: ``contract-touch`` must
    report a failed inspection (bad revision, bad range, not a repository),
    never silently answer "no contract changes" when git errored.
    """
    r = cli_common.run_git(argv, cwd=repo_dir, timeout=30, text=False)
    if r is None or r.returncode != 0:
        return None
    return _parse_name_status(r.stdout)


def _git_name_status(
    repo_dir: str, diff_args: list[str]
) -> list[tuple[str, str | None, str | None]] | None:
    """``(status, old_path, new_path)`` tuples from a NUL-delimited name-status diff.

    ``old_path`` is set only for renames/copies; every other entry carries its
    single path as ``new_path``.
    """
    return _run_git_name_status(
        repo_dir,
        ["diff", *diff_args, "--name-status", "-z", "-M", "-C"],
    )


def _git_commit_name_status(
    repo_dir: str, commit: str
) -> list[tuple[str, str | None, str | None]] | None:
    """One commit's name-status diff via ``git show`` (root commits included).

    ``--first-parent`` makes merge commits report what they introduced into
    the branch (the first-parent diff) rather than the combined diff, which
    omits files that match one parent.
    """
    return _run_git_name_status(
        repo_dir,
        [
            "show",
            "--first-parent",
            "--name-status",
            "--format=",
            "-z",
            "-M",
            "-C",
            commit,
        ],
    )


def _git_name_status_range(
    repo_dir: str, range_spec: str
) -> list[tuple[str, str | None, str | None]] | None:
    """Union of per-commit name-status diffs across ``range_spec``.

    A single ``git diff <base> <head>`` compares endpoint trees, so a contract
    file changed in one commit and restored in a later one would be missed.
    Enumerating every commit (via ``git show``, which handles root and merge
    commits) catches the intermediate change. ``None`` on any git failure.
    """
    r = cli_common.run_git(
        ["rev-list", range_spec], cwd=repo_dir, timeout=60, text=False
    )
    if r is None or r.returncode != 0:
        return None
    commits = [c for c in r.stdout.decode("utf-8", "replace").split() if c]
    out: list[tuple[str, str | None, str | None]] = []
    for c in commits:
        entries = _git_commit_name_status(repo_dir, c)
        if entries is None:
            return None
        out.extend(entries)
    return out


# ── The 16 Service Mutations ──────────────────────────────────────────────────


# What a valid resource tag looks like: a short identifier, first char
# alphanumeric, the rest alphanumeric/`.`/`_`/`-`. The positive pattern is
# load-bearing rather than a denylist: it excludes the strings that would
# make a tag pseudo-path degenerate (`""`, `"/"`, `"."`, `".."`, control
# chars), any of which could become a claim over the whole `@resource/`
# namespace once folded into `selectSchedulable`'s collision check.
_RESOURCE_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _resource_tag_problems(tags: Sequence[object]) -> list[str]:
    """Return human-readable problems for any invalid resource tag entry."""
    problems: list[str] = []
    for tag in tags:
        if not isinstance(tag, str):
            problems.append(f"resource tag {tag!r} must be a string")
        elif not _RESOURCE_TAG_RE.fullmatch(tag):
            problems.append(
                f"resource tag {tag!r} must match the identifier pattern "
                "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ (1-64 chars, first "
                "alphanumeric, then alphanumeric/./_/-)"
            )
    return problems


def _normalize_resource_tags(tags: Sequence[object], cmd: str) -> list[str]:
    """Validate and de-duplicate resource tags, or raise ``ValidationError``.

    Returns the cleaned list in first-seen order (duplicates dropped). Raises
    on any invalid entry with a message naming the offending value, so a
    non-string or degenerate tag is refused rather than silently coerced or
    stored as a wildcard pseudo-path.
    """
    problems = _resource_tag_problems(tags)
    if problems:
        raise ValidationError(f"[{cmd}] " + "; ".join(problems))
    seen: set[str] = set()
    cleaned: list[str] = []
    for tag in tags:
        assert isinstance(
            tag, str
        )  # _resource_tag_problems already refused non-strings
        if tag in seen:
            continue
        seen.add(tag)
        cleaned.append(tag)
    return cleaned


def _new_item_problems(request: NewItemRequest, slug: str) -> list[str]:
    """Every problem in ``request`` that needs no store lookup; empty = valid.

    All of them at once, because some harnesses ask the user to approve each
    attempt.
    """
    problems: list[str] = []
    if not slug:
        problems.append("'id' is required")
    elif err := validate_slug(slug):
        problems.append(err)
    if not request.summary.strip():
        problems.append("'summary' is required")
    if request.priority is not None and request.priority not in VALID_PRIORITIES:
        problems.append(
            f"invalid priority '{request.priority}' — must be one of: "
            f"{', '.join(sorted(VALID_PRIORITIES))}"
        )
    if request.no_worker is not None and not isinstance(request.no_worker, bool):
        problems.append("'no_worker' must be a boolean")
    if request.no_worker_reason is not None and not isinstance(
        request.no_worker_reason, str
    ):
        problems.append("'no_worker_reason' must be a string")
    problems += _resource_tag_problems(request.resource_tags)
    if request.acceptance is not None:
        problems += _validate_acceptance_shape(request.acceptance)
    return problems


def add_item(
    request: NewItemRequest,
    *,
    verbose: bool = False,
    items_path: Path | None = None,
) -> MutationResult:
    """Append a new backlog item."""
    slug = request.id.strip()
    problems = _new_item_problems(request, slug)
    if problems:
        raise ValidationError("\n".join(f"[add] {p}" for p in problems))

    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        index = build_index(items)

        if slug in index:
            raise DuplicateSlugError(f"[add] duplicate slug: {slug}")
        if slug in work_tracker_storage.archived_ids(paths.get("archive_path")):
            raise DuplicateSlugError(
                f"[add] duplicate slug: {slug} (exists in archive)"
            )
        if any(p["id"] == slug for p in pending_items):
            raise DuplicateSlugError(
                f"[add] slug '{slug}' already exists as a pending item — "
                "remove or rename the pending item first"
            )

        pending_ids = {p["id"] for p in pending_items}
        for dep in request.blocked_by:
            if dep not in index and dep not in pending_ids:
                raise ValidationError(
                    f"[add] blocked_by references unknown slug: {dep}"
                )
        _refuse_obe_blockers("add", request.blocked_by, index)

        item: BacklogItem = {
            "id": slug,
            "created": today(),
            "updated": today(),
            "status": "open",
            "summary": request.summary.strip(),
            "category": request.category,
            "blocked_by": list(request.blocked_by),
            "related_files": [dict(rf) for rf in request.related_files],
            "context": request.context,
            "next_steps": request.next_steps,
        }
        if request.priority is not None:
            item["priority"] = request.priority
        if request.no_worker is not None:
            item["no_worker"] = request.no_worker
        if request.no_worker_reason is not None:
            item["no_worker_reason"] = request.no_worker_reason
        if request.resource_tags:
            item["resource_tags"] = _normalize_resource_tags(
                request.resource_tags, "add"
            )

        token_to_publish: str | None = None
        if request.acceptance is not None:
            token_to_publish = _store_acceptance(
                item,
                data_dir=paths["data_dir"],
                slug=slug,
                new_criteria=_normalize_acceptance_criteria(request.acceptance),
                new_iv=bool(request.acceptance.get("independent_verifier")),
                existing_acc=None,
                history_kind=None,
                history=[],
                previous={},
            )

        items.append(item)
        new_rev = _bump_rev(paths["meta_path"])
        _save_items(items, paths["items_path"])
        if token_to_publish is not None:
            _publish_verifier_token(paths["data_dir"], slug)
        _append_journal_event(
            work_tracker_storage.journal_entry(
                "add", "backlog", new_rev, slug=slug, summary=item["summary"]
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )

        return MutationResult(
            cmd="add",
            slug=slug,
            status="open",
            rev=new_rev,
            ref=None,
            detail=item["summary"],
            item=item,
            items=items,
            pending_items=pending_items,
        )


def update_item(
    slug_or_id: str,
    request: ItemUpdateRequest,
    *,
    if_rev: int | None = None,
    verbose: bool = False,
    items_path: Path | None = None,
) -> MutationResult:
    """Merge an update request into a backlog item.

    Content fields only: ``status`` and ``claimed_by`` cannot be requested
    here (see :class:`ItemUpdateRequest`); lifecycle transitions go through
    the validating command for the edge. ``resource_tags`` are frozen while
    an item is in-progress or in-review -- a mid-flight tag change would
    leave a scheduler's snapshot stale -- so such a patch is refused
    here until the item is reopened (an in-review item must be rejected back
    to in-progress first).
    """
    # Pre-lock defensive validations
    if (
        request.priority is not UNSET
        and request.priority is not None
        and request.priority not in VALID_PRIORITIES
    ):
        raise ValidationError(
            f"[update] invalid priority '{request.priority}' — must be one of: "
            f"{', '.join(sorted(VALID_PRIORITIES))}"
        )

    if request.integration_branch is not UNSET and (
        request.integration_branch is not None
    ):
        why = worktree_provenance.branch_name_problem(request.integration_branch)
        if why is not None:
            raise ValidationError(
                f"[update] invalid integration_branch "
                f"{request.integration_branch!r}: {why}"
            )

    if (
        request.no_worker is not UNSET
        and request.no_worker is not None
        and not isinstance(request.no_worker, bool)
    ):
        raise ValidationError("[update] 'no_worker' must be a boolean")
    if (
        request.no_worker_reason is not UNSET
        and request.no_worker_reason is not None
        and not isinstance(request.no_worker_reason, str)
    ):
        raise ValidationError("[update] 'no_worker_reason' must be a string")

    nulled = [
        f
        for f, val in (
            ("summary", request.summary),
            ("category", request.category),
            ("related_files", request.related_files),
            ("context", request.context),
            ("next_steps", request.next_steps),
            ("resource_tags", request.resource_tags),
        )
        if val is None
    ]
    if nulled:
        raise ValidationError(
            f"[update] field(s) cannot be null: {', '.join(sorted(nulled))} — "
            "omit the field to leave it unchanged"
        )

    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])
        enforce_rev_guard(
            "update", slug_or_id, if_rev, current_rev, items, pending_items
        )

        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("update", slug_or_id, kind, "backlog")

        index = build_index(items)
        item = index.get(slug)
        if item is None:
            raise NotFoundError(f"[update] not found: {slug}")

        fields: list[str] = []

        if request.summary is not UNSET and request.summary is not None:
            item["summary"] = request.summary
            fields.append("summary")
        if request.category is not UNSET and request.category is not None:
            item["category"] = request.category
            fields.append("category")
        if request.context is not UNSET and request.context is not None:
            item["context"] = request.context
            fields.append("context")
        if request.next_steps is not UNSET and request.next_steps is not None:
            item["next_steps"] = request.next_steps
            fields.append("next_steps")
        if request.related_files is not UNSET:
            item["related_files"] = (
                [dict(rf) for rf in request.related_files]
                if request.related_files is not None
                else []
            )
            fields.append("related_files")
        if request.priority is not UNSET:
            fields.append("priority")
            if request.priority is None:
                item.pop("priority", None)
            else:
                item["priority"] = request.priority
        if request.integration_branch is not UNSET:
            fields.append("integration_branch")
            if request.integration_branch is None:
                item.pop("integration_branch", None)
            else:
                item["integration_branch"] = cast(str, request.integration_branch)
        if request.no_worker is not UNSET:
            fields.append("no_worker")
            if request.no_worker is None or request.no_worker is False:
                item.pop("no_worker", None)
                item.pop("no_worker_reason", None)
            else:
                item["no_worker"] = request.no_worker
        if request.no_worker_reason is not UNSET:
            fields.append("no_worker_reason")
            if request.no_worker_reason is None:
                item.pop("no_worker_reason", None)
            else:
                item["no_worker_reason"] = request.no_worker_reason
        if request.resource_tags is not UNSET:
            if item.get("status") in ("in-progress", "in-review"):
                status = item.get("status")
                reopen_hint = (
                    "reopen the item first ('reopen <id>')"
                    if status == "in-progress"
                    else "reject it back to in-progress, then reopen "
                    "('reject <id> <feedback>' then 'reopen <id>')"
                )
                raise InvalidItemStateError(
                    f"[update] {slug} is {status} -- resource_tags are fixed "
                    f"once an item is in progress; {reopen_hint} to change "
                    "them."
                )
            fields.append("resource_tags")
            tags = _normalize_resource_tags(request.resource_tags, "update")
            if tags:
                item["resource_tags"] = tags
            else:
                item.pop("resource_tags", None)

        item["updated"] = today()
        new_rev = _bump_rev(paths["meta_path"])
        _save_items(items, paths["items_path"])

        _append_journal_event(
            work_tracker_storage.journal_entry(
                "update",
                "backlog",
                new_rev,
                slug=slug,
                summary=cast(str, item.get("summary", "")),
                fields=sorted(fields),
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )

        detail = f"updated {', '.join(sorted(fields))}: {item.get('summary', '')}"
        return MutationResult(
            cmd="update",
            slug=slug,
            status=cast(str, item.get("status", "open")),
            rev=new_rev,
            ref=slug_or_id,
            detail=detail,
            item=item,
            items=items,
            pending_items=pending_items,
        )


def start_item(
    slug_or_id: str,
    *,
    if_rev: int | None = None,
    claimed_by: str | None = None,
    force: bool = False,
    verbose: bool = False,
    items_path: Path | None = None,
) -> MutationResult:
    """Mark a backlog item in-progress."""
    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])
        enforce_rev_guard(
            "start", slug_or_id, if_rev, current_rev, items, pending_items
        )

        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("start", slug_or_id, kind, "backlog")

        index = build_index(items)
        item = index.get(slug)
        if item is None:
            raise NotFoundError(f"[start] not found: {slug}")

        if item.get("status") == "in-review":
            raise InvalidItemStateError(
                f"[start] {slug} is in-review -- use 'approve <id>' to "
                "accept it or 'reject <id> <feedback>' to send it back to "
                "in-progress."
            )
        if item.get("status") == "obe":
            raise InvalidItemStateError(
                f"[start] {slug} is OBE (no longer needed) -- 'reopen' it first "
                "if that call was wrong."
            )

        mid = work_tracker_storage.machine_id(
            paths["machine_id_file"], paths["data_dir"]
        )
        notice = _check_claim_collision(
            item,
            current_harness=_detect_harness(claimed_by),
            current_machine=mid,
            current_pid=os.getpid(),
            current_owner_pid=_find_owner_pid()[0],
            force=force,
            current_rev=current_rev,
            journal_path=paths["journal_path"],
            verbose=verbose,
        )

        old_status = item.get("status")
        _apply_status_transition(item, "in-progress", "completed_at", "done")
        item["status"] = "in-progress"
        item["claimed_by"] = _make_claim(
            claimed_by,
            data_dir=paths["data_dir"],
            machine_id_file=paths["machine_id_file"],
        )
        # Work log: appended on every transition into in-progress (open,
        # repeated start, takeover, start-from-done) and informational only;
        # its presence also records "this item has been worked" for the
        # acceptance freeze rule.
        item.setdefault("worked_by", []).append(
            {
                "harness": _detect_harness(claimed_by),
                "at": datetime.now(UTC).isoformat(),
            }
        )
        # Acceptance-bearing items: any transition into in-progress
        # invalidates a passed gate. A reclaim (start from open or
        # in-progress) clears the pass but keeps set_at -- the criteria are
        # unchanged, so previously recorded runs stay citable. start from done
        # undoes a completion, so it refreshes set_at to orphan prior evidence
        # (as reopen does). Legacy items keep today's behaviour.
        warnings: tuple[str, ...] = ()
        if _has_acceptance(item):
            _invalidate_passed_gate(item, refresh_set_at=(old_status == "done"))
        elif old_status == "open":
            warnings = (
                (
                    "no acceptance criteria; starting freezes acceptance, so "
                    "adding criteria later needs the operator"
                ),
            )
        item["updated"] = today()

        new_rev = _bump_rev(paths["meta_path"])
        _save_items(items, paths["items_path"])

        _append_journal_event(
            work_tracker_storage.journal_entry(
                "start",
                "backlog",
                new_rev,
                slug=slug,
                summary=cast(str, item.get("summary", "")),
                from_status=old_status if old_status != "in-progress" else None,
                to_status="in-progress" if old_status != "in-progress" else None,
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )

        notices = (notice,) if notice else ()
        return MutationResult(
            cmd="start",
            slug=slug,
            status="in-progress",
            rev=new_rev,
            ref=slug_or_id,
            detail=cast(str, item.get("summary", "")),
            item=item,
            items=items,
            pending_items=pending_items,
            notices=notices,
            warnings=warnings,
        )


def done_item(
    slug_or_id: str,
    *,
    if_rev: int | None = None,
    verbose: bool = False,
    items_path: Path | None = None,
) -> MutationResult:
    """Mark a backlog item done."""
    paths = _storage_bundle(items_path)
    pre_verdict = _prepass_committed_work("done", slug_or_id, paths)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])
        enforce_rev_guard("done", slug_or_id, if_rev, current_rev, items, pending_items)

        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("done", slug_or_id, kind, "backlog")

        index = build_index(items)
        item = index.get(slug)
        if item is None:
            raise NotFoundError(f"[done] not found: {slug}")

        if item.get("status") == "in-review":
            raise InvalidItemStateError(
                f"[done] {slug} is in-review -- use 'approve <id>' to "
                "complete it or 'reject <id> <feedback>' to send it back to "
                "in-progress."
            )
        if item.get("status") == "obe":
            raise InvalidItemStateError(
                f"[done] {slug} is OBE (no longer needed) -- 'reopen' it first "
                "if work on it actually shipped."
            )

        gate_msg = _gate_block_message("done", item)
        if gate_msg:
            raise GateUnmetError(gate_msg)

        acc_block = _completion_acceptance_block("done", item)
        if acc_block is not None:
            raise GateUnmetError(acc_block[0], state=acc_block[1])

        _raise_on_prepass("done", slug, item, pre_verdict)

        old_status = item.get("status")
        _apply_status_transition(item, "done", "completed_at", "done")
        item["status"] = "done"
        item.setdefault("worked_by", []).append(
            {"harness": _detect_harness(None), "at": datetime.now(UTC).isoformat()}
        )
        item["updated"] = today()

        new_rev = _bump_rev(paths["meta_path"])
        _save_items(items, paths["items_path"])

        _append_journal_event(
            work_tracker_storage.journal_entry(
                "done",
                "backlog",
                new_rev,
                slug=slug,
                summary=cast(str, item.get("summary", "")),
                from_status=old_status if old_status != "done" else None,
                to_status="done" if old_status != "done" else None,
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )

        return MutationResult(
            cmd="done",
            slug=slug,
            status="done",
            rev=new_rev,
            ref=slug_or_id,
            detail=cast(str, item.get("summary", "")),
            item=item,
            items=items,
            pending_items=pending_items,
            warnings=_prepass_warnings(pre_verdict),
        )


_OBE_STATUS_REFUSALS: Final[Mapping[str, str]] = {
    "in-progress": "it is in-progress -- 'reopen' it first",
    "in-review": "it is in-review -- 'reject' it first",
    "done": "it is done (shipped) -- 'reopen' it first if that was wrong",
    "obe": "it is already OBE",
}
"""Why ``obe`` refuses each non-open status, with the command that moves it.

Only an open item can be closed as OBE: it has no live work, review, or gate
pass in flight, so skipping the delivered-work checks is safe."""


def obe_item(
    slug_or_id: str,
    *,
    reason: str,
    superseded_by: str | None = None,
    if_rev: int | None = None,
    force: bool = False,
    verbose: bool = False,
    items_path: Path | None = None,
) -> MutationResult:
    """Close an open item as overtaken by events (its need went away).

    Distinct from ``done`` (work this item delivered), an out-of-scope
    record (a need deliberately declined), and ``remove`` (an item that
    should never have existed). ``superseded_by`` names what delivered the
    need instead; without it the need went away on its own.

    Refuses unless the item is ``open``, and while any non-terminal item
    still lists it in ``blocked_by``: each dependent must be OBE'd or
    unblocked first, so closing a blocker never silently releases work into
    READY -- neither now nor when ``prune`` later purges the closed item's
    inbound references. The committed-work pre-pass runs (an open item may
    be a reopened one with unlanded work in its worktree) and a live foreign
    claim is refused unless ``force``, exactly as ``reopen`` handles it.
    Gate and acceptance checks do not run: they verify delivered work, and
    OBE asserts there is none to verify.
    """
    reason = reason.strip()
    if not reason:
        raise ValidationError("[obe] a non-empty reason is required")
    superseded = superseded_by.strip() if superseded_by is not None else None
    if superseded == "":
        raise ValidationError("[obe] --superseded-by must not be empty")

    paths = _storage_bundle(items_path)
    pre_verdict = _prepass_committed_work("obe", slug_or_id, paths)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])
        enforce_rev_guard("obe", slug_or_id, if_rev, current_rev, items, pending_items)

        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("obe", slug_or_id, kind, "backlog")

        index = build_index(items)
        item = index.get(slug)
        if item is None:
            raise NotFoundError(f"[obe] not found: {slug}")

        status = item["status"]
        if status != "open":
            refusal = _OBE_STATUS_REFUSALS.get(status, f"its status is {status!r}")
            raise InvalidItemStateError(f"[obe] {slug}: {refusal}.")

        dependents = sorted(
            other["id"]
            for other in items
            if slug in other.get("blocked_by", [])
            and other["status"] not in work_tracker_types.TERMINAL_STATUSES
        )
        if dependents:
            raise InvalidItemStateError(
                f"[obe] {slug} still blocks {', '.join(dependents)} -- OBE them "
                "first, or 'unblock' them if they stand on their own."
            )

        mid = work_tracker_storage.machine_id(
            paths["machine_id_file"], paths["data_dir"]
        )
        notice = _check_claim_collision(
            item,
            current_harness=_detect_harness(None),
            current_machine=mid,
            current_pid=os.getpid(),
            current_owner_pid=_find_owner_pid()[0],
            force=force,
            cmd="obe",
            current_rev=current_rev,
            journal_path=paths["journal_path"],
            verbose=verbose,
        )

        if pre_verdict is None:
            # The pre-pass saw a non-open item and skipped the worktree
            # inspection; it has been reopened since, so that inspection
            # never ran for the item about to be closed.
            raise InvalidItemStateError(
                f"[obe] {slug}: refusing — the item changed while the "
                "committed-work check ran — retry",
                state="retry",
            )
        _raise_on_prepass("obe", slug, item, pre_verdict)

        record: work_tracker_types.ObeRecord = {
            "reason": reason,
            "at": today(),
            "by": _detect_harness(None),
        }
        if superseded is not None:
            record["superseded_by"] = superseded
        _apply_status_transition(item, "obe", "completed_at", "done")
        # Popped unconditionally, as reopen does: a malformed open record may
        # carry a stale done stamp, and an OBE record must never sit beside one.
        item.pop("completed_at", None)
        item["status"] = "obe"
        item["obe"] = record
        item["updated"] = today()

        new_rev = _bump_rev(paths["meta_path"])
        _save_items(items, paths["items_path"])

        _append_journal_event(
            work_tracker_storage.journal_entry(
                "obe",
                "backlog",
                new_rev,
                slug=slug,
                summary=item["summary"],
                from_status="open",
                to_status="obe",
                reason=reason,
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )

        return MutationResult(
            cmd="obe",
            slug=slug,
            status="obe",
            rev=new_rev,
            ref=slug_or_id,
            detail=item["summary"],
            item=item,
            items=items,
            pending_items=pending_items,
            notices=(notice,) if notice else (),
            warnings=_prepass_warnings(pre_verdict),
        )


def review_item(
    slug_or_id: str,
    *,
    if_rev: int | None = None,
    verbose: bool = False,
    items_path: Path | None = None,
) -> MutationResult:
    """Submit (or re-submit) an item for review."""
    paths = _storage_bundle(items_path)
    pre_verdict = _prepass_committed_work("review", slug_or_id, paths)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])
        enforce_rev_guard(
            "review", slug_or_id, if_rev, current_rev, items, pending_items
        )

        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("review", slug_or_id, kind, "backlog")

        index = build_index(items)
        item = index.get(slug)
        if item is None:
            raise NotFoundError(f"[review] not found: {slug}")

        if item.get("status") not in ("in-progress", "in-review"):
            raise InvalidItemStateError(
                f"[review] {slug} is '{item.get('status')}' -- only an "
                "in-progress (or already in-review) item can be submitted "
                "for review."
            )

        _raise_on_prepass("review", slug, item, pre_verdict)

        old_status = item.get("status")
        _apply_status_transition(item, "in-review", "completed_at", "done")
        item["status"] = "in-review"
        item["review_content_hash"] = _content_hash(item)
        item.pop("review_feedback", None)
        item["updated"] = today()

        new_rev = _bump_rev(paths["meta_path"])
        _save_items(items, paths["items_path"])

        _append_journal_event(
            work_tracker_storage.journal_entry(
                "review",
                "backlog",
                new_rev,
                slug=slug,
                summary=cast(str, item.get("summary", "")),
                from_status=old_status if old_status != "in-review" else None,
                to_status="in-review" if old_status != "in-review" else None,
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )

        return MutationResult(
            cmd="review",
            slug=slug,
            status="in-review",
            rev=new_rev,
            ref=slug_or_id,
            detail=cast(str, item.get("summary", "")),
            item=item,
            items=items,
            pending_items=pending_items,
            warnings=_prepass_warnings(pre_verdict),
        )


def approve_item(
    slug_or_id: str,
    *,
    if_rev: int | None = None,
    verbose: bool = False,
    items_path: Path | None = None,
) -> MutationResult:
    """Accept an in-review item, marking it done."""
    paths = _storage_bundle(items_path)
    pre_verdict = _prepass_committed_work("approve", slug_or_id, paths)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])
        enforce_rev_guard(
            "approve", slug_or_id, if_rev, current_rev, items, pending_items
        )

        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("approve", slug_or_id, kind, "backlog")

        index = build_index(items)
        item = index.get(slug)
        if item is None:
            raise NotFoundError(f"[approve] not found: {slug}")

        if item.get("status") != "in-review":
            raise InvalidItemStateError(
                f"[approve] {slug} is '{item.get('status')}', not "
                "in-review -- nothing to approve."
            )

        if item.get("review_content_hash") != _content_hash(item):
            raise InvalidItemStateError(
                f"[approve] {slug}'s content changed since it was "
                "submitted for review -- run 'review <id>' again to re-pin "
                "the current content before approving."
            )

        gate_msg = _gate_block_message("approve", item)
        if gate_msg:
            raise GateUnmetError(gate_msg)

        acc_block = _completion_acceptance_block("approve", item)
        if acc_block is not None:
            raise GateUnmetError(acc_block[0], state=acc_block[1])

        _raise_on_prepass("approve", slug, item, pre_verdict)

        old_status = item.get("status")
        _apply_status_transition(item, "done", "completed_at", "done")
        item["status"] = "done"
        item.setdefault("worked_by", []).append(
            {"harness": _detect_harness(None), "at": datetime.now(UTC).isoformat()}
        )
        item["updated"] = today()

        new_rev = _bump_rev(paths["meta_path"])
        _save_items(items, paths["items_path"])

        _append_journal_event(
            work_tracker_storage.journal_entry(
                "approve",
                "backlog",
                new_rev,
                slug=slug,
                summary=cast(str, item.get("summary", "")),
                from_status=old_status if old_status != "done" else None,
                to_status="done" if old_status != "done" else None,
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )

        return MutationResult(
            cmd="approve",
            slug=slug,
            status="done",
            rev=new_rev,
            ref=slug_or_id,
            detail=cast(str, item.get("summary", "")),
            item=item,
            items=items,
            pending_items=pending_items,
            warnings=_prepass_warnings(pre_verdict),
        )


def reject_item(
    slug_or_id: str,
    feedback: str,
    *,
    if_rev: int | None = None,
    verbose: bool = False,
    items_path: Path | None = None,
) -> MutationResult:
    """Send an in-review item back to in-progress with feedback."""
    clean_fb = feedback.strip()
    if not clean_fb:
        raise ValidationError("[reject] feedback is required and cannot be empty")

    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])
        enforce_rev_guard(
            "reject", slug_or_id, if_rev, current_rev, items, pending_items
        )

        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("reject", slug_or_id, kind, "backlog")

        index = build_index(items)
        item = index.get(slug)
        if item is None:
            raise NotFoundError(f"[reject] not found: {slug}")

        if item.get("status") != "in-review":
            raise InvalidItemStateError(
                f"[reject] {slug} is '{item.get('status')}', not "
                "in-review -- nothing to reject."
            )

        if item.get("review_content_hash") != _content_hash(item):
            raise InvalidItemStateError(
                f"[reject] {slug}'s content changed since it was "
                "submitted for review -- run 'review <id>' again to re-pin "
                "the current content, then reject with feedback that "
                "applies to what's actually there."
            )

        old_status = item.get("status")
        _apply_status_transition(item, "in-progress", "completed_at", "done")
        item["status"] = "in-progress"
        item["review_feedback"] = clean_fb
        item.pop("review_content_hash", None)
        item.setdefault("worked_by", []).append(
            {"harness": _detect_harness(None), "at": datetime.now(UTC).isoformat()}
        )
        if _has_acceptance(item):
            _invalidate_passed_gate(item)
        item["updated"] = today()

        new_rev = _bump_rev(paths["meta_path"])
        _save_items(items, paths["items_path"])

        _append_journal_event(
            work_tracker_storage.journal_entry(
                "reject",
                "backlog",
                new_rev,
                slug=slug,
                summary=cast(str, item.get("summary", "")),
                from_status=old_status if old_status != "in-progress" else None,
                to_status="in-progress" if old_status != "in-progress" else None,
                feedback=clean_fb,
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )

        return MutationResult(
            cmd="reject",
            slug=slug,
            status="in-progress",
            rev=new_rev,
            ref=slug_or_id,
            detail=cast(str, item.get("summary", "")),
            item=item,
            items=items,
            pending_items=pending_items,
        )


SENDBACK_FEEDBACK_MAX_CHARS: Final = 8000
"""Most feedback characters a ``sendback`` event stores."""


def _read_sendback_feedback(clean_path: str) -> tuple[str, bool]:
    """Read a send-back's feedback file: ``(text, truncated)``.

    Reads a bounded prefix of a regular file (never a FIFO or directory), so a
    huge or endless path cannot stall the backlog lock the caller takes next.
    Undecodable bytes become the replacement character in the stored text. An
    unreadable, non-regular or blank file raises ``ValidationError``.
    """
    cap = SENDBACK_FEEDBACK_MAX_CHARS
    try:
        raw = cli_common.read_regular_file_head(
            Path(clean_path).expanduser(), 4 * cap + 4
        )
    except (OSError, RuntimeError) as exc:
        # RuntimeError: ``~user`` for a user that does not exist.
        raise ValidationError(
            f"[sendback] feedback file unreadable: {clean_path} ({exc})"
        ) from exc
    text = raw.decode("utf-8", errors="replace")
    if not text.strip():
        raise ValidationError(f"[sendback] feedback file is empty: {clean_path}")
    return text[:cap], len(text) > cap


def sendback_item(
    slug_or_id: str,
    feedback_path: str,
    round_num: int,
    reason: str,
    fault: str,
    *,
    if_rev: int | None = None,
    verbose: bool = False,
    items_path: Path | None = None,
) -> SendbackResult:
    """Append one durable ``sendback`` journal event for a rework feedback round.

    The event records why (``reason``), whose miss it was (``fault``), the
    feedback file's path, and the feedback text itself (capped), so the reason
    outlives the file. The item's status, claim, and gate are untouched -- this
    is a journal append only, no ``items.json`` write and no rev bump. Only an
    ``in-progress`` or ``in-review`` item may be sent back; an unknown item or
    any other status is refused. A failed append raises, so the caller never
    reports a send-back it did not durably record.
    """
    clean_path = feedback_path.strip()
    if not clean_path:
        raise ValidationError("[sendback] --feedback is required and cannot be empty")
    if isinstance(round_num, bool) or not isinstance(round_num, int) or round_num < 1:
        raise ValidationError("[sendback] --round must be an integer >= 1")
    if reason not in work_tracker_types.SENDBACK_REASONS:
        raise ValidationError(
            f"[sendback] --reason must be one of "
            f"{', '.join(work_tracker_types.SENDBACK_REASONS)}"
        )
    if fault not in work_tracker_types.SENDBACK_FAULTS:
        raise ValidationError(
            f"[sendback] --fault must be one of "
            f"{', '.join(work_tracker_types.SENDBACK_FAULTS)}"
        )
    feedback_text, truncated = _read_sendback_feedback(clean_path)

    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])
        enforce_rev_guard(
            "sendback", slug_or_id, if_rev, current_rev, items, pending_items
        )

        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("sendback", slug_or_id, kind, "backlog")

        item = build_index(items).get(slug)
        if item is None:
            raise NotFoundError(f"[sendback] not found: {slug}")

        status = item.get("status")
        if status not in ("in-progress", "in-review"):
            raise InvalidItemStateError(
                f"[sendback] {slug} is '{status}', not in-progress or "
                "in-review -- nothing to send back."
            )

        entry = work_tracker_storage.journal_entry(
            "sendback",
            "backlog",
            current_rev,
            slug=slug,
            summary=cast(str, item.get("summary", "")),
            feedback=clean_path,
            round=round_num,
            reason=reason,
            fault=fault,
            feedback_text=feedback_text,
            feedback_truncated=True if truncated else None,
        )
        appended = work_tracker_storage.append_journal_event(
            entry, journal_file=paths["journal_path"], verbose=verbose
        )
        if not appended:
            raise BacklogMutationError(
                f"[sendback] failed to append journal event for {slug}",
                state="sendback-unrecorded",
            )

    return SendbackResult(
        slug=slug,
        status=cast(str, status),
        feedback=clean_path,
        round_num=round_num,
        rev=current_rev,
        reason=reason,
        fault=fault,
    )


def reopen_item(
    slug_or_id: str,
    *,
    if_rev: int | None = None,
    force: bool = False,
    verbose: bool = False,
    items_path: Path | None = None,
) -> MutationResult:
    """Return an in-progress, done, or obe item to ``open``, releasing its claim.

    The only sanctioned ``-> open`` edge. Unlike ``start``, ``reopen``
    deliberately has no worktree guard (it moves items *out* of work, and
    must stay usable to clean up after a session that died before creating
    a worktree -- the documented revert-a-mis-resolution case) and no gate
    block (a passed gate must not lock the completion it justified against
    being undone). It refuses ``open`` as a no-op and ``in-review`` with a
    pointer to ``reject``, which mandates feedback -- symmetric with
    ``start``'s own in-review refusal.

    A prior gate *pass* is always invalidated: ``passed_at``/``passed_via``/
    ``coverage`` are cleared and ``set_at`` refreshed, so a
    ``done -> reopen -> rework -> done`` cycle cannot re-complete on stale
    evidence and runs recorded before the reopen fail gate-pass's staleness
    check until re-run. ``review_content_hash`` and ``review_feedback`` are
    preserved: the hash is the approval audit trail ``approve`` keeps
    deliberately (``review`` overwrites it on resubmission anyway) and the
    feedback survives ``reject`` the same way. ``completed_at`` is popped
    unconditionally -- not via ``_apply_status_transition``'s done-only
    branch -- to also repair a malformed in-progress record carrying a
    stale stamp. An ``obe`` record is popped the same way: it only exists
    while the item is OBE.
    """
    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])
        enforce_rev_guard(
            "reopen", slug_or_id, if_rev, current_rev, items, pending_items
        )

        remaining_archive: list[BacklogItem] | None = None
        try:
            kind, slug = resolve_id(slug_or_id, items, pending_items)
            require_kind("reopen", slug_or_id, kind, "backlog")
            index = build_index(items)
            item = index.get(slug)
        except NotFoundError:
            archive_path = paths.get("archive_path")
            archive_items = work_tracker_storage.load_archive(archive_path)
            archive_index = {a["id"]: a for a in archive_items}
            if slug_or_id in archive_index:
                kind = "backlog"
                slug = slug_or_id
                item = archive_index[slug]
                remaining_archive = [a for a in archive_items if a["id"] != slug]
                items.append(item)
            else:
                raise

        if item is None:
            raise NotFoundError(f"[reopen] not found: {slug}")

        old_status = item.get("status")
        if old_status == "open":
            raise InvalidItemStateError(
                f"[reopen] {slug} is already open -- nothing to reopen."
            )
        if old_status == "in-review":
            raise InvalidItemStateError(
                f"[reopen] {slug} is in-review -- use 'reject <id> <feedback>' "
                "to send it back to in-progress first (feedback is mandatory "
                "from review); 'reopen' then returns it to open."
            )

        # The release guard keys on claim presence, not status: a malformed
        # done item still carrying a live foreign claim must hit the same
        # refusal/--force audit path rather than silently discard it.
        mid = work_tracker_storage.machine_id(
            paths["machine_id_file"], paths["data_dir"]
        )
        notice = _check_claim_collision(
            item,
            current_harness=_detect_harness(None),
            current_machine=mid,
            current_pid=os.getpid(),
            current_owner_pid=_find_owner_pid()[0],
            force=force,
            cmd="reopen",
            current_rev=current_rev,
            journal_path=paths["journal_path"],
            verbose=verbose,
        )

        item["status"] = "open"
        item.pop("completed_at", None)
        item.pop("obe", None)
        item.pop("claimed_by", None)
        gate = item.get("gate")
        if isinstance(gate, dict):
            gate["passed_at"] = None
            gate.pop("passed_via", None)
            gate.pop("coverage", None)
            gate.pop("verified_by", None)
            gate["set_at"] = datetime.now(UTC).isoformat()
        item["updated"] = today()

        if remaining_archive is not None:
            # Keep only refs to live records: an archived blocker is terminal
            # (resolved), and a pruned one would otherwise block forever.
            live_ids = {i["id"] for i in items} | {p["id"] for p in pending_items}
            item["blocked_by"] = [s for s in item["blocked_by"] if s in live_ids]

        new_rev = _bump_rev(paths["meta_path"])
        _save_items(items, paths["items_path"])
        if remaining_archive is not None:
            work_tracker_storage.save_archive(
                remaining_archive, paths.get("archive_path")
            )

        _append_journal_event(
            work_tracker_storage.journal_entry(
                "reopen",
                "backlog",
                new_rev,
                slug=slug,
                summary=cast(str, item.get("summary", "")),
                from_status=old_status,
                to_status="open",
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )

        notices = (notice,) if notice else ()
        return MutationResult(
            cmd="reopen",
            slug=slug,
            status="open",
            rev=new_rev,
            ref=slug_or_id,
            detail=cast(str, item.get("summary", "")),
            item=item,
            items=items,
            pending_items=pending_items,
            notices=notices,
        )


def block_item(
    slug_or_id: str,
    blocker_slug_or_id: str,
    *,
    if_rev: int | None = None,
    verbose: bool = False,
    items_path: Path | None = None,
) -> MutationResult:
    """Add a blocker to a backlog item."""
    blocker = blocker_slug_or_id
    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])
        enforce_rev_guard(
            "block", slug_or_id, if_rev, current_rev, items, pending_items
        )

        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("block", slug_or_id, kind, "backlog")

        index = build_index(items)
        item = index.get(slug)
        if item is None:
            raise NotFoundError(f"[block] not found: {slug}")

        pending_ids = {p["id"] for p in pending_items}
        if blocker not in index and blocker not in pending_ids:
            raise NotFoundError(f"[block] blocker not found: {blocker}")
        _refuse_obe_blockers("block", [blocker], index)

        if blocker in item.get("blocked_by", []):
            raise ValidationError(f"[block] {slug} already blocked by {blocker}")

        if detect_cycle(slug, blocker, index):
            raise CycleError(
                f"[block] would create a cycle: {blocker} already depends on {slug}"
            )

        item.setdefault("blocked_by", []).append(blocker)
        item["updated"] = today()

        new_rev = _bump_rev(paths["meta_path"])
        _save_items(items, paths["items_path"])

        _append_journal_event(
            work_tracker_storage.journal_entry(
                "block",
                "backlog",
                new_rev,
                slug=slug,
                summary=cast(str, item.get("summary", "")),
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )

        return MutationResult(
            cmd="block",
            slug=slug,
            status=cast(str, item.get("status", "open")),
            rev=new_rev,
            ref=slug_or_id,
            detail=f"blocked by {blocker}",
            item=item,
            items=items,
            pending_items=pending_items,
        )


def unblock_item(
    slug_or_id: str,
    blocker_slug_or_id: str,
    *,
    if_rev: int | None = None,
    verbose: bool = False,
    items_path: Path | None = None,
) -> MutationResult:
    """Remove a blocker from a backlog item."""
    blocker = blocker_slug_or_id
    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])
        enforce_rev_guard(
            "unblock", slug_or_id, if_rev, current_rev, items, pending_items
        )

        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("unblock", slug_or_id, kind, "backlog")

        index = build_index(items)
        item = index.get(slug)
        if item is None:
            raise NotFoundError(f"[unblock] not found: {slug}")

        if blocker not in item.get("blocked_by", []):
            raise ValidationError(f"[unblock] {slug} is not blocked by {blocker}")

        item["blocked_by"] = [s for s in item.get("blocked_by", []) if s != blocker]
        item["updated"] = today()

        new_rev = _bump_rev(paths["meta_path"])
        _save_items(items, paths["items_path"])

        _append_journal_event(
            work_tracker_storage.journal_entry(
                "unblock",
                "backlog",
                new_rev,
                slug=slug,
                summary=cast(str, item.get("summary", "")),
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )

        return MutationResult(
            cmd="unblock",
            slug=slug,
            status=cast(str, item.get("status", "open")),
            rev=new_rev,
            ref=slug_or_id,
            detail=f"unblocked from {blocker}",
            item=item,
            items=items,
            pending_items=pending_items,
        )


def set_gate(
    slug_or_id: str,
    request: GateSetRequest,
    *,
    if_rev: int | None = None,
    verbose: bool = False,
    items_path: Path | None = None,
) -> MutationResult:
    """Classify an item's judgment-step verification gate."""
    if not isinstance(request.required, bool):
        raise ValidationError("[gate-set] 'required' (bool) is required")
    if not all(isinstance(c, str) and c.strip() for c in request.criteria):
        raise ValidationError(
            "[gate-set] 'criteria' must be a list of non-empty strings"
        )
    if request.required and not request.criteria:
        raise ValidationError(
            "[gate-set] 'criteria' cannot be empty when required=true"
        )

    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])
        enforce_rev_guard(
            "gate-set", slug_or_id, if_rev, current_rev, items, pending_items
        )

        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("gate-set", slug_or_id, kind, "backlog")

        index = build_index(items)
        item = index.get(slug)
        if item is None:
            raise NotFoundError(f"[gate-set] not found: {slug}")

        if _has_acceptance(item):
            if not request.required:
                raise ValidationError(
                    "[gate-set] an item with acceptance cannot have an unrequired gate"
                )
            acc_texts = _acceptance_texts(item.get("acceptance"))
            missing = [t for t in acc_texts if t not in request.criteria]
            if missing:
                raise ValidationError(
                    "[gate-set] gate must include all acceptance criteria; "
                    f"missing: {missing}"
                )

        item["gate"] = {
            "required": request.required,
            "criteria": list(request.criteria),
            "passed_at": None,
            "set_at": datetime.now(UTC).isoformat(),
        }
        item["updated"] = today()

        new_rev = _bump_rev(paths["meta_path"])
        _save_items(items, paths["items_path"])

        _append_journal_event(
            work_tracker_storage.journal_entry(
                "gate-set",
                "backlog",
                new_rev,
                slug=slug,
                summary=cast(str, item.get("summary", "")),
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )

        detail = f"gate set ({len(request.criteria)} criteria, required={str(request.required).lower()})"
        return MutationResult(
            cmd="gate-set",
            slug=slug,
            status=cast(str, item.get("status", "open")),
            rev=new_rev,
            ref=slug_or_id,
            detail=detail,
            item=item,
            items=items,
            pending_items=pending_items,
        )


def set_acceptance(
    slug_or_id: str,
    request: AcceptanceSetRequest,
    *,
    if_rev: int | None = None,
    verbose: bool = False,
    items_path: Path | None = None,
) -> MutationResult:
    """Set or replace an item's contract-derived acceptance record.

    Mutable only while the item is ``open`` and never worked; frozen (any
    in-progress, including after ``reopen``) requires ``--operator-override``,
    which appends an ``override`` history entry and invalidates the gate.
    ``--rotate-token`` regenerates the verifier token for unchanged
    acceptance. Setting acceptance implies a required gate covering it.
    """
    problems = _validate_acceptance_shape(request.acceptance)
    if problems:
        raise ValidationError("[acceptance-set] " + "; ".join(problems))

    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])

        # acceptance-set requires --if-rev even for slug ids: the rev check,
        # freeze check, equality, token generation, history append and gate
        # invalidation all run in one locked transaction, so an unrelated
        # concurrent change forces a re-read rather than silently clobbering.
        if if_rev is None or if_rev != current_rev:
            raise RevisionConflictError(
                f"[acceptance-set] --if-rev required (current rev is {current_rev}) — "
                "re-read the store ('show'/'render') and retry with "
                f"--if-rev {current_rev}.",
                items=items,
                pending_items=pending_items,
                rev=current_rev,
            )

        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("acceptance-set", slug_or_id, kind, "backlog")

        index = build_index(items)
        item = index.get(slug)
        if item is None:
            raise NotFoundError(f"[acceptance-set] not found: {slug}")

        existing = item.get("acceptance")
        existing_acc = existing if isinstance(existing, dict) else None
        new_criteria = _normalize_acceptance_criteria(request.acceptance)
        new_iv = bool(request.acceptance.get("independent_verifier"))
        old_iv = (
            bool(existing_acc.get("independent_verifier"))
            if existing_acc is not None
            else False
        )
        content_identical = (
            existing_acc is not None
            and new_iv == old_iv
            and _criteria_equal(new_criteria, list(existing_acc.get("criteria", [])))
        )
        now = datetime.now(UTC).isoformat()
        harness = _detect_harness(None)
        previous = {
            "criteria": list(existing_acc.get("criteria", []))
            if existing_acc is not None
            else [],
            "independent_verifier": old_iv,
        }

        if request.rotate_token:
            if existing_acc is None or not existing_acc.get("independent_verifier"):
                raise InvalidItemStateError(
                    "[acceptance-set] --rotate-token requires existing acceptance "
                    "with independent_verifier: true"
                )
            token = _generate_verifier_token()
            _recover_verifier_token(item, paths["data_dir"], slug)
            _write_token_new(
                _verifier_token_new_path_for(paths["data_dir"], slug), token
            )
            new_acc: dict[str, object] = dict(existing_acc)
            new_acc["verifier_token_sha256"] = _token_sha256(token)
            new_acc["set_at"] = now
            new_history = list(existing_acc.get("history") or [])
            new_history.append(
                {
                    "at": now,
                    "kind": "rotate",
                    "by": {"harness": harness},
                    "previous": previous,
                }
            )
            new_acc["history"] = new_history
            item["acceptance"] = new_acc
            item["updated"] = today()
            new_rev = _bump_rev(paths["meta_path"])
            _save_items(items, paths["items_path"])
            _publish_verifier_token(paths["data_dir"], slug)
            _append_journal_event(
                work_tracker_storage.journal_entry(
                    "acceptance-set",
                    "backlog",
                    new_rev,
                    slug=slug,
                    summary=cast(str, item.get("summary", "")),
                    detail="rotated verifier token",
                ),
                journal_file=paths["journal_path"],
                verbose=verbose,
            )
            return MutationResult(
                cmd="acceptance-set",
                slug=slug,
                status=cast(str, item.get("status", "open")),
                rev=new_rev,
                ref=slug_or_id,
                detail="verifier token rotated",
                item=item,
                items=items,
                pending_items=pending_items,
            )

        frozen = _acceptance_frozen(item)
        if frozen and not request.operator_override:
            raise InvalidItemStateError(
                "[acceptance-set] acceptance is frozen once work has started",
                state="acceptance-frozen",
            )

        if (
            content_identical
            and existing_acc is not None
            and not request.operator_override
        ):
            return MutationResult(
                cmd="acceptance-set",
                slug=slug,
                status=cast(str, item.get("status", "open")),
                rev=current_rev,
                ref=slug_or_id,
                detail="acceptance unchanged (no-op)",
                item=item,
                items=items,
                pending_items=pending_items,
            )

        if request.operator_override:
            history_kind: str | None = "override"
            detail_label = "override"
        elif existing_acc is not None:
            history_kind = "replace"
            detail_label = "replace"
        else:
            # A first set appends no history entry (nothing was replaced);
            # its journal and result detail must say so instead of claiming
            # a replace.
            history_kind = None
            detail_label = "set"
        token = _store_acceptance(
            item,
            data_dir=paths["data_dir"],
            slug=slug,
            new_criteria=new_criteria,
            new_iv=new_iv,
            existing_acc=existing_acc,
            history_kind=history_kind,
            history=(
                list(existing_acc.get("history") or [])
                if existing_acc is not None
                else []
            ),
            previous=previous,
        )
        item["updated"] = today()
        new_rev = _bump_rev(paths["meta_path"])
        _save_items(items, paths["items_path"])
        if token is not None:
            _publish_verifier_token(paths["data_dir"], slug)
        elif old_iv:
            # Verifier turned off: the item is now persisted without a token
            # hash, so the old token file is safe to remove.
            with contextlib.suppress(OSError):
                _verifier_token_path_for(paths["data_dir"], slug).unlink()
            with contextlib.suppress(OSError):
                _verifier_token_new_path_for(paths["data_dir"], slug).unlink()
        _append_journal_event(
            work_tracker_storage.journal_entry(
                "acceptance-set",
                "backlog",
                new_rev,
                slug=slug,
                summary=cast(str, item.get("summary", "")),
                detail=f"acceptance {detail_label}",
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )
        return MutationResult(
            cmd="acceptance-set",
            slug=slug,
            status=cast(str, item.get("status", "open")),
            rev=new_rev,
            ref=slug_or_id,
            detail=f"acceptance {detail_label}",
            item=item,
            items=items,
            pending_items=pending_items,
        )


def pass_gate(
    slug_or_id: str,
    request: GatePassRequest,
    *,
    if_rev: int | None = None,
    verbose: bool = False,
    items_path: Path | None = None,
    verifier_token_file: str | None = None,
) -> MutationResult:
    """Record that an item's gate criteria are satisfied."""
    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])
        enforce_rev_guard(
            "gate-pass", slug_or_id, if_rev, current_rev, items, pending_items
        )

        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("gate-pass", slug_or_id, kind, "backlog")

        index = build_index(items)
        item = index.get(slug)
        if item is None:
            raise NotFoundError(f"[gate-pass] not found: {slug}")

        gate = item.get("gate")
        if not gate or not gate.get("required"):
            raise InvalidItemStateError(
                f"[gate-pass] {slug} has no required gate -- nothing to pass"
            )

        if request.coverage is None or not isinstance(request.coverage, Mapping):
            raise ValidationError(
                "[gate-pass] a coverage payload is required: "
                '{"coverage": {"<criterion#>": "run:<run_id>" or "manual:<note>"}} — '
                "every criterion needs recorded run evidence ('work_tracker run <id> -- <command...>') or a manual note"
            )

        criteria = cast(list[str], gate.get("criteria", []))
        n = len(criteria)
        runs = work_tracker_storage.load_runs(slug, runs_file=paths["runs_path"])
        problems: list[str] = []
        covered: dict[str, dict[str, str]] = {}

        for key, value in request.coverage.items():
            if not isinstance(key, str) or not key.isdigit():
                problems.append(
                    f"coverage key {key!r}: not a criterion number (criteria are 1..{n})"
                )
                continue
            if not 1 <= int(key) <= n:
                problems.append(
                    f"coverage key '{key}': criterion number out of range (criteria are 1..{n})"
                )
                continue
            canonical_key = str(int(key))
            if not isinstance(value, str):
                problems.append(
                    f"criterion {canonical_key}: value must be a string ('run:<run_id>' or 'manual:<note>')"
                )
                continue
            if value.startswith("run:"):
                problem, entry = _validate_run_citation(
                    canonical_key, value[len("run:") :].strip(), runs, gate
                )
                if problem:
                    problems.append(problem)
                else:
                    covered[canonical_key] = cast(dict[str, str], entry)
            elif value.startswith("manual:"):
                note = value[len("manual:") :].strip()
                if not note:
                    problems.append(f"criterion {canonical_key}: empty manual note")
                else:
                    covered[canonical_key] = {"kind": "manual", "note": note}
            else:
                problems.append(
                    f"criterion {canonical_key}: value must be 'run:<run_id>' or 'manual:<note>'"
                )

        for i in range(1, n + 1):
            if str(i) not in covered and not any(
                p.startswith(f"criterion {i}:") for p in problems
            ):
                problems.append(f"criterion {i}: not covered")

        if problems:
            raise ValidationError(_gate_pass_refusal(slug, problems, runs))

        # Independent verifier: a token file whose content hashes to the
        # item's stored ``verifier_token_sha256`` is the verifier role. The
        # token is read only from a path (flag or env var), never a value.
        acceptance = item.get("acceptance")
        need_verifier = isinstance(acceptance, dict) and bool(
            acceptance.get("independent_verifier")
        )
        if need_verifier:
            _recover_verifier_token(item, paths["data_dir"], slug)
            token_path_str = verifier_token_file or _env(
                "WORK_TRACKER_VERIFIER_TOKEN_FILE"
            )
            token = (
                _read_token_file(Path(token_path_str).expanduser())
                if token_path_str
                else None
            )
            if token is None or not _token_matches(item, token):
                raise ValidationError(
                    "[gate-pass] independent verifier required: no valid verifier token",
                    state="verifier",
                )

        kinds = {entry["kind"] for entry in covered.values()}
        gate["passed_at"] = today()
        gate["passed_via"] = (
            "manual"
            if kinds == {"manual"}
            else "run-evidence"
            if kinds == {"run"}
            else "mixed"
        )
        gate["coverage"] = covered
        if need_verifier:
            gate["verified_by"] = {
                "harness": _detect_harness(None),
                "at": datetime.now(UTC).isoformat(),
                "via": "token",
            }
        item["updated"] = today()

        new_rev = _bump_rev(paths["meta_path"])
        _save_items(items, paths["items_path"])

        _append_journal_event(
            work_tracker_storage.journal_entry(
                "gate-pass",
                "backlog",
                new_rev,
                slug=slug,
                summary=cast(str, item.get("summary", "")),
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )

        return MutationResult(
            cmd="gate-pass",
            slug=slug,
            status=cast(str, item.get("status", "open")),
            rev=new_rev,
            ref=slug_or_id,
            detail=f"gate passed via {gate['passed_via']}",
            item=item,
            items=items,
            pending_items=pending_items,
        )


def verifier_check(
    slug_or_id: str,
    token_file: str,
    *,
    items_path: Path | None = None,
) -> str:
    """Return ``"valid"`` when ``token_file`` hashes to the item's stored token.

    Read-only: no identity is required and nothing is written (except the
    idempotent ``.token.new`` recovery, which never invents a token).
    """
    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(
        paths["data_dir"], paths["lock_file"], require_identity=False
    ):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("verifier-check", slug_or_id, kind, "backlog")
        item = build_index(items).get(slug)
        if item is None:
            raise NotFoundError(f"[verifier-check] not found: {slug}")
        _recover_verifier_token(item, paths["data_dir"], slug)
        token = _read_token_file(Path(token_file).expanduser())
        if token is not None and _token_matches(item, token):
            return "valid"
        return "invalid"


def contract_touch(
    slug_or_id: str,
    *,
    repo: str | None = None,
    commit: str | None = None,
    range_spec: str | None = None,
    items_path: Path | None = None,
) -> list[dict[str, object]]:
    """List acceptance contract refs touched by a staged diff, commit, or range.

    Computes touched paths with a NUL-delimited name-status diff (so unusual
    filenames survive), including both sides of renames and copies, relative
    to ``git rev-parse --show-toplevel`` even when ``repo`` names a
    subdirectory. Matching is ``repo`` (main checkout root) plus ``path``
    (git-tree-relative POSIX), so a linked worktree, symlinked path or
    subdirectory input all resolve to the same canonical repo.
    """
    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(
        paths["data_dir"], paths["lock_file"], require_identity=False
    ):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("contract-touch", slug_or_id, kind, "backlog")
        item = build_index(items).get(slug)
        if item is None:
            raise NotFoundError(f"[contract-touch] not found: {slug}")
        refs = _acceptance_refs(item.get("acceptance"))

    if not refs:
        return []

    inspect_dir = repo
    if inspect_dir is None:
        for rf in item.get("related_files") or []:
            if isinstance(rf, dict) and isinstance(rf.get("path"), str):
                candidate = _repo_root_for_path(str(rf["path"]))
                if candidate is not None:
                    inspect_dir = str(candidate)
                    break
    if inspect_dir is None:
        inspect_dir = os.getcwd()

    if range_spec:
        touched = _git_name_status_range(inspect_dir, range_spec)
    elif commit:
        touched = _git_commit_name_status(inspect_dir, commit)
    else:
        touched = _git_name_status(inspect_dir, ["--cached"])

    if touched is None:
        raise ValidationError(
            "[contract-touch] git inspection failed — check the repository "
            "path, revision, or range"
        )
    main_root = _main_checkout_root(inspect_dir)
    if main_root is None:
        raise ValidationError(
            f"[contract-touch] cannot resolve repository root for {inspect_dir}"
        )

    matches: list[dict[str, object]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for status, old_path, new_path in touched:
        for candidate in (old_path, new_path):
            if candidate is None:
                continue
            for text, ref_repo, ref_path, clause in refs:
                try:
                    same = Path(main_root).resolve() == Path(ref_repo).resolve()
                except OSError:
                    same = main_root == ref_repo
                if not same:
                    continue
                if candidate != ref_path:
                    continue
                key = (text, ref_path, clause, status)
                if key in seen:
                    continue
                seen.add(key)
                entry: dict[str, object] = {
                    "criterion": text,
                    "clause": clause,
                    "path": ref_path,
                    "repo": ref_repo,
                    "status": status,
                }
                if status[:1] in ("R", "C"):
                    entry["renamed"] = True
                matches.append(entry)
    return matches


# ── slug-check ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SlugFinding:
    """One staged added line (or staged blob line) containing a backlog id."""

    path: str
    line: int
    item_id: str
    text: str


@dataclass(frozen=True)
class SlugCheckResult:
    """Outcome of :func:`slug_check`: findings, applied overrides, diff hash.

    ``override_reasons`` parallels ``overridden`` positionally.
    """

    findings: tuple[SlugFinding, ...]
    overridden: tuple[SlugFinding, ...]
    override_reasons: tuple[str, ...]
    diff_sha256: str

    @property
    def remaining(self) -> tuple[SlugFinding, ...]:
        return tuple(f for f in self.findings if f not in self.overridden)


def _load_universe(items_path: Path | None) -> list[dict[str, object]]:
    """Backlog items validated strictly — the fail-closed universe loader.

    ``work_tracker_storage.load_items`` answers ``[]`` for a missing file and
    raises ``StoreLoadError`` on decode errors; either would let ``slug-check``
    pass clean over a broken store, so this boundary validates the parsed
    structure itself: schema_version 2, an ``items`` list, and a string
    ``id`` on every entry. A well-formed empty store is legitimately clean;
    anything else is an error, never an empty universe.
    """
    target = items_path or work_tracker_storage.items_file()
    if not target.exists():
        raise ValidationError(
            f"[slug-check] backlog store not found: {target}",
            state="store-unreadable",
        )
    try:
        data = json.loads(target.read_text())
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
        raise ValidationError(
            f"[slug-check] backlog store unreadable at {target}: {e}",
            state="store-unreadable",
        ) from e
    if not isinstance(data, dict) or data.get("schema_version") != 2:
        raise ValidationError(
            f"[slug-check] backlog store at {target} is not schema_version 2",
            state="store-unreadable",
        )
    items = data.get("items")
    if not isinstance(items, list):
        raise ValidationError(
            f"[slug-check] backlog store at {target} has no items list",
            state="store-unreadable",
        )
    for entry in items:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            raise ValidationError(
                f"[slug-check] backlog store at {target} has an entry "
                "without a string id",
                state="store-unreadable",
            )
    return items


def _load_pending_safe(pending_path: Path | None) -> list[dict[str, object]]:
    """Pending items for id resolution; decode failures become typed errors."""
    try:
        return list(work_tracker_storage.load_pending(pending_path))
    except work_tracker_storage.StoreLoadError as exc:
        raise ValidationError(
            f"[slug-check] pending-items store unreadable: {exc}",
            state="store-unreadable",
        ) from exc


def _is_zero_oid(oid: str) -> bool:
    """True for the all-zero OID — git's "no such object" sentinel, any length."""
    return bool(oid) and set(oid) == {"0"}


def _git_cat_file_blob(repo_dir: str, oid: str) -> bytes | None:
    """One immutable blob by object id; ``None`` on failure."""
    proc = cli_common.run_git(["cat-file", "blob", oid], cwd=repo_dir, text=False)
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout


def _git_blob_diff(repo_dir: str, old_oid: str, new_oid: str) -> bytes | None:
    """Text diff of two immutable blobs by object id; ``None`` on failure.

    Path-free, so pathname-based attributes (``-diff``, textconv drivers)
    are not consulted — the caller decides binary-vs-text from the numstat
    snapshot and calls this only for files numstat classified as text.
    """
    proc = cli_common.run_git(
        [
            "diff",
            "--unified=0",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            old_oid,
            new_oid,
        ],
        cwd=repo_dir,
        text=False,
    )
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout


def _parse_slug_check_snapshot(
    output: bytes,
) -> tuple[list[tuple[str, str, str, str, str, str]], dict[str, bool]]:
    """Read the staged file records and classify their binary contents."""
    try:
        entries, additions = cli_common.parse_raw_numstat(output)
    except ValueError as exc:
        raise ValidationError(f"[slug-check] {exc}") from exc
    return entries, {path: count is None for path, count in additions.items()}


def _parse_blob_text_diff(diff: bytes) -> list[tuple[int, str]] | None:
    """Parse a blob-to-blob text diff into ``(new_line_no, text)`` added lines.

    Returns ``None`` when the diff is the ``Binary files … differ`` marker (a
    legitimate branch — the caller falls back to a full-blob scan); raises
    :class:`ValidationError` on any line or hunk structure it cannot account
    for, including a hunk that ends before its declared counts are consumed.
    """
    added: list[tuple[int, str]] = []
    text = diff.decode("utf-8", "surrogateescape")
    in_hunk = False
    new_ln = 0
    old_remaining = 0
    new_remaining = 0
    for raw_line in text.split("\n"):
        if raw_line.startswith("@@ "):
            m = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", raw_line)
            if m is None:
                raise ValidationError(
                    f"[slug-check] cannot decode hunk header: {raw_line[:80]!r}"
                )
            old_remaining = int(m.group(2) or "1")
            new_ln = int(m.group(3))
            new_remaining = int(m.group(4) or "1")
            in_hunk = True
            continue
        if in_hunk:
            if raw_line.startswith("+"):
                if new_remaining <= 0:
                    raise ValidationError(
                        f"[slug-check] added line past hunk count: {raw_line[:80]!r}"
                    )
                added.append((new_ln, raw_line[1:]))
                new_ln += 1
                new_remaining -= 1
            elif raw_line.startswith("-"):
                if old_remaining <= 0:
                    raise ValidationError(
                        f"[slug-check] removed line past hunk count: {raw_line[:80]!r}"
                    )
                old_remaining -= 1
            elif raw_line.startswith(" "):
                new_ln += 1
                old_remaining -= 1
                new_remaining -= 1
            elif raw_line.startswith("\\"):
                pass  # "\ No newline at end of file"
            elif raw_line == "":
                # a hunk is never followed by a blank line, so this is the
                # trailing newline of the diff
                if old_remaining or new_remaining:
                    raise ValidationError(
                        "[slug-check] truncated diff: hunk ended early"
                    )
                in_hunk = False
            else:
                raise ValidationError(
                    f"[slug-check] unexpected line inside hunk: {raw_line[:80]!r}"
                )
            continue
        if raw_line == "":
            continue
        if raw_line.startswith("Binary files ") and raw_line.endswith(" differ"):
            return None
        if raw_line.startswith(("diff --git ", "index ", "--- ", "+++ ")):
            continue
        raise ValidationError(
            f"[slug-check] unexpected diff structure: {raw_line[:80]!r}"
        )
    if in_hunk and (old_remaining or new_remaining):
        raise ValidationError("[slug-check] truncated diff: hunk ended early")
    return added


def _scan_blob(path: str, blob: bytes) -> list[tuple[str, int, str]]:
    """Every line of a blob as ``(path, line_no, text)``, split on ``\n`` only.

    ``str.splitlines`` would treat a form feed inside content as a line
    boundary and could hide a slug behind the fragment; splitting on ``\n``
    alone keeps content bytes intact. An empty blob yields no rows.
    """
    if not blob:
        return []
    return [
        (path, n, raw.decode("utf-8", "surrogateescape"))
        for n, raw in enumerate(blob.split(b"\n"), start=1)
    ]


def _match_ids(
    lines: list[tuple[str, int, str]], universe: set[str]
) -> list[SlugFinding]:
    """Findings for (path, line, text) rows: plain substring, one per id."""
    findings: list[SlugFinding] = []
    for path, line, text in lines:
        for item_id in sorted(universe):
            if item_id in text:
                findings.append(SlugFinding(path, line, item_id, text))
    return findings


def _parse_finding_key(spec: str) -> tuple[str, int, str] | None:
    """ "<path>:<line>:<id>" — split from the right so paths may contain ':'"""
    parts = spec.rsplit(":", 2)
    if len(parts) != 3:
        return None
    path, line_s, item_id = parts
    if not path or not item_id or not line_s.isdigit():
        return None
    return path, int(line_s), item_id


def _append_override_rows(rows: list[dict[str, object]], overrides_path: Path) -> None:
    """Record overrides fail-closed: a short or failed write invalidates them.

    Unlike the best-effort ``runs.jsonl`` appender, an unrecorded override is
    refused — "recorded with a reason" is a precondition of the override; the
    sidecar is locked across write+fsync and truncated back on failure.
    """
    payload = "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows).encode(
        "utf-8"
    )
    try:
        fd = os.open(overrides_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    except OSError as e:
        raise ValidationError(
            f"[slug-check] override record unwritable at {overrides_path}: {e}"
        ) from e
    start: int | None = None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        start = os.fstat(fd).st_size
        written = os.write(fd, payload)
        if written == len(payload):
            os.fsync(fd)
        else:
            os.ftruncate(fd, start)
    except OSError as e:
        if start is not None:
            with contextlib.suppress(OSError):
                os.ftruncate(fd, start)
        raise ValidationError(
            f"[slug-check] override record unwritable at {overrides_path}: {e}"
        ) from e
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    if written != len(payload):
        raise ValidationError(
            "[slug-check] override record write was short — override refused"
        )


def _text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


def _load_recorded_overrides(
    overrides_path: Path, repo_toplevel: str, diff_sha256: str
) -> list[dict[str, object]]:
    """This repo's recorded override rows, validated fail-closed by line."""
    try:
        with open(overrides_path, encoding="utf-8", errors="surrogateescape") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_SH)
            text = fh.read()
    except FileNotFoundError:
        return []
    except OSError as e:
        raise ValidationError(
            f"[slug-check] override record unreadable at {overrides_path}: {e}"
        ) from e
    if text and not text.endswith("\n"):
        raise ValidationError(
            f"[slug-check] override record at {overrides_path} has no trailing newline"
        )
    rows: list[dict[str, object]] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip():
            continue
        where = f"[slug-check] override record at {overrides_path}:{lineno}"
        try:
            row = json.loads(raw)
        except ValueError as e:
            raise ValidationError(f"{where} is not valid JSON: {e}") from e
        if not isinstance(row, dict):
            raise ValidationError(f"{where} is not a JSON object")
        for key in ("repo", "path", "id", "text_sha256"):
            if not isinstance(row.get(key), str) or not row[key]:
                raise ValidationError(f"{where} has no non-empty string {key!r}")
        if not isinstance(row.get("reason"), str) or not row["reason"].strip():
            raise ValidationError(f"{where} has no non-blank string 'reason'")
        line = row.get("line")
        if isinstance(line, bool) or not isinstance(line, int) or line < 1:
            raise ValidationError(f"{where} has no positive integer 'line'")
        if not re.fullmatch(r"[0-9a-f]{64}", str(row["text_sha256"])):
            raise ValidationError(f"{where} has no valid sha256 'text_sha256'")
        if "diff_sha256" not in row:
            continue  # legacy row: not bound to a staged state
        digest = row["diff_sha256"]
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValidationError(f"{where} has no valid sha256 'diff_sha256'")
        if row["repo"] == repo_toplevel and digest == diff_sha256:
            rows.append(row)
    return rows


def slug_check(
    slug_or_id: str | None = None,
    *,
    repo: str,
    overrides: Sequence[tuple[str, str]] | None = None,
    items_path: Path | None = None,
) -> SlugCheckResult:
    """Scan a staged diff for added lines containing a backlog-store id.

    Match universe: every backlog item id in the store (all statuses) plus
    the resolved ``slug_or_id`` — a numeric position resolves first and
    never enters the universe as digits. Deleted and context lines are not
    scanned; a changed file with a content change but no text added lines
    (binary classification, incl. ``.gitattributes`` ``-diff``) has its
    staged blob scanned line-by-line via the OID pinned in the
    ``git diff --cached`` snapshot instead of silently passing.

    ``overrides`` are ``("<path>:<line>:<id>", "<reason>")`` pairs, each
    covering exactly one finding present in this run's scan (no blanket
    bypass, no persistent allowlist) and recorded to the
    ``slug_overrides.jsonl`` sidecar fail-closed.
    """
    paths = _storage_bundle(items_path)
    items = _load_universe(paths["items_path"])
    pending_items = _load_pending_safe(paths["pending_path"])
    try:
        archived = work_tracker_storage.archived_ids(paths.get("archive_path"))
    except work_tracker_storage.StoreLoadError as exc:
        raise ValidationError(
            f"[slug-check] archive store unreadable: {exc}",
            state="store-unreadable",
        ) from exc
    universe: set[str] = {str(i["id"]) for i in items} | archived
    resolved: str | None = None
    if slug_or_id in archived:
        # An archived item is out of the live store, so resolve_id cannot see
        # it; its slug is still the one being checked for.
        resolved = slug_or_id
    elif slug_or_id is not None:
        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("slug-check", slug_or_id, kind, "backlog")
        resolved = slug
        universe.add(slug)

    toplevel = _git_show_toplevel(repo)
    if toplevel is None:
        raise ValidationError(
            f"[slug-check] not a git repository (or unreadable): {repo}"
        )
    snapshot = cli_common.staged_git_diff(toplevel)
    if snapshot is None:
        raise ValidationError(
            f"[slug-check] git diff failed in {toplevel} — refusing to pass clean"
        )
    diff_sha256 = hashlib.sha256(snapshot).hexdigest()

    entries, binary = _parse_slug_check_snapshot(snapshot)

    rows: list[tuple[str, int, str]] = []
    for old_mode, new_mode, old_oid, new_oid, status, path in entries:
        if status == "D" or new_mode == "160000":
            continue
        if old_oid == new_oid:
            # identical content (e.g. a mode-only change): nothing added
            continue
        if path not in binary:
            raise ValidationError(
                f"[slug-check] numstat missing {path!r} — refusing to pass clean"
            )
        if _is_zero_oid(old_oid) or old_mode == "160000":
            # new file (zero OID), or a gitlink replaced by a real file
            # (commit OID on the old side): there is no text blob to diff
            # against, so scan the new blob wholesale.
            blob = _git_cat_file_blob(toplevel, new_oid)
            if blob is None:
                raise ValidationError(
                    f"[slug-check] cannot read staged blob {new_oid} for {path} — "
                    "refusing to pass clean"
                )
            rows.extend(_scan_blob(path, blob))
        elif binary[path]:
            blob = _git_cat_file_blob(toplevel, new_oid)
            if blob is None:
                raise ValidationError(
                    f"[slug-check] cannot read staged blob {new_oid} for {path} — "
                    "refusing to pass clean"
                )
            rows.extend(_scan_blob(path, blob))
        else:
            diff = _git_blob_diff(toplevel, old_oid, new_oid)
            if diff is None:
                raise ValidationError(
                    f"[slug-check] git diff failed for {path} — refusing to pass clean"
                )
            added = _parse_blob_text_diff(diff)
            if added is None:
                # blob diff says binary despite numstat saying text — scan the
                # whole blob rather than fail open
                blob = _git_cat_file_blob(toplevel, new_oid)
                if blob is None:
                    raise ValidationError(
                        f"[slug-check] cannot read staged blob {new_oid} for {path} — "
                        "refusing to pass clean"
                    )
                rows.extend(_scan_blob(path, blob))
            else:
                rows.extend((path, ln, txt) for ln, txt in added)

    findings = sorted(
        _match_ids(rows, universe), key=lambda f: (f.path, f.line, f.item_id)
    )

    overrides_path = (
        paths["data_dir"] / "slug_overrides.jsonl"
        if paths["data_dir"] is not None
        else work_tracker_storage.slug_overrides_file()
    )
    by_key = {(f.path, f.line, f.item_id): f for f in findings}
    applied: dict[SlugFinding, str] = {}
    for row in _load_recorded_overrides(overrides_path, toplevel, diff_sha256):
        f = by_key.get((str(row["path"]), row["line"], str(row["id"])))
        if f is not None and _text_sha256(f.text) == row["text_sha256"]:
            applied[f] = str(row["reason"])

    explicit: dict[tuple[str, int, str], tuple[SlugFinding, str]] = {}
    for spec, reason in overrides or []:
        key = _parse_finding_key(spec)
        if key is None:
            raise ValidationError(
                f"[slug-check] --allow {spec!r} is not <path>:<line>:<id>"
            )
        if not reason.strip():
            raise ValidationError(
                f"[slug-check] --allow {spec!r} has an empty reason — "
                "an override must be recorded with a reason"
            )
        match = by_key.get(key)
        if match is None or key in explicit:
            raise ValidationError(
                f"[slug-check] --allow {spec!r} matches no un-overridden finding"
            )
        explicit[key] = (match, reason)
        applied[match] = reason

    if explicit:
        now = datetime.now(UTC).isoformat()
        _append_override_rows(
            [
                {
                    "ts": now,
                    "slug": resolved,
                    "repo": toplevel,
                    "path": f.path,
                    "line": f.line,
                    "id": f.item_id,
                    "diff_sha256": diff_sha256,
                    "text_sha256": _text_sha256(f.text),
                    "reason": reason,
                }
                for f, reason in explicit.values()
            ],
            overrides_path,
        )

    return SlugCheckResult(
        findings=tuple(findings),
        overridden=tuple(applied),
        override_reasons=tuple(applied[f] for f in applied),
        diff_sha256=diff_sha256,
    )


def rename_item(
    old_slug_or_id: str,
    new_slug: str,
    *,
    if_rev: int | None = None,
    verbose: bool = False,
    items_path: Path | None = None,
) -> MutationResult:
    """Rename a slug and rewrite every reference to it across both pools."""
    err = validate_slug(new_slug, "rename")
    if err:
        raise ValidationError(err)

    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])
        enforce_rev_guard(
            "rename", old_slug_or_id, if_rev, current_rev, items, pending_items
        )

        kind, old_slug = resolve_id(old_slug_or_id, items, pending_items)
        require_kind("rename", old_slug_or_id, kind, "backlog")

        index = build_index(items)
        pending_index = {p["id"]: p for p in pending_items}

        if new_slug in index:
            raise DuplicateSlugError(f"[rename] collision: '{new_slug}' already exists")
        archive_items = work_tracker_storage.load_archive(paths.get("archive_path"))
        if new_slug in {a["id"] for a in archive_items}:
            raise DuplicateSlugError(
                f"[rename] collision: '{new_slug}' already exists in archive"
            )
        if new_slug in pending_index:
            raise DuplicateSlugError(
                f"[rename] collision: '{new_slug}' already exists as a pending item"
            )

        word_re = re.compile(r"(?<![a-z0-9-])" + re.escape(old_slug) + r"(?![a-z0-9-])")

        def _rewrite_prose(text: str) -> str:
            if old_slug in text:
                return word_re.sub(new_slug, text)
            return text

        def _rewrite_next_steps(
            value: object, rewrite: Callable[[str], str]
        ) -> str | list[str]:
            """Rewrite slug references in a ``next_steps`` field of either type.

            Backlog ``next_steps`` is a ``str | list[str]`` union and the
            pending field is a ``list[str]``, so both branches funnel through
            this one helper: a ``str`` is rewritten whole, a ``list`` per
            element (an ``isinstance`` guard skips any non-str element
            defensively, mirroring the old pending loop). The prior backlog
            code ran :func:`_rewrite_prose` over the whole field, so a
            list-valued field fell into an ``in`` membership test, missed,
            and was silently left un-rewritten.
            """
            if isinstance(value, str):
                return rewrite(value)
            if isinstance(value, list):
                return [
                    rewrite(step) if isinstance(step, str) else cast(str, step)
                    for step in value
                ]
            return cast(str, value)

        def _rewrite_backlog_refs(item: BacklogItem) -> None:
            """Rewrite every reference to the old slug in one backlog record.

            Shared by live and archived records so the two cannot drift.
            """
            item["blocked_by"] = [
                new_slug if s == old_slug else s for s in item.get("blocked_by", [])
            ]
            str_fields = cast(dict[str, str], item)
            for field in ("summary", "context"):
                str_fields[field] = _rewrite_prose(str_fields.get(field, ""))
            item["next_steps"] = _rewrite_next_steps(
                item.get("next_steps", ""), _rewrite_prose
            )
            for rf in item.get("related_files", []):
                note = rf.get("note", "") if isinstance(rf, dict) else ""
                if isinstance(note, str) and note:
                    rf["note"] = _rewrite_prose(note)
            obe = item.get("obe")
            if obe is not None:
                obe["reason"] = _rewrite_prose(obe["reason"])
                if obe.get("superseded_by") == old_slug:
                    obe["superseded_by"] = new_slug

        renamed_item: BacklogItem | None = None
        for item in items:
            if item["id"] == old_slug:
                item["id"] = new_slug
                renamed_item = item
            _rewrite_backlog_refs(item)

        for p in pending_items:
            p["blocking"] = [
                new_slug if s == old_slug else s for s in p.get("blocking", [])
            ]
            p_fields = cast(dict[str, str], p)
            for field in ("description", "context"):
                p_fields[field] = _rewrite_prose(p_fields.get(field, ""))
            p["next_steps"] = _rewrite_next_steps(
                p.get("next_steps", []), _rewrite_prose
            )
            for rf in p.get("related_files", []):
                note = rf.get("note", "") if isinstance(rf, dict) else ""
                if isinstance(note, str) and note:
                    rf["note"] = _rewrite_prose(note)

        # Archive rows rewritten here get a fresh `updated`, so the rewrite
        # wins a later sync merge (newer `updated` wins) over a stale replica.
        archive_modified = False
        for a_item in archive_items:
            before = json.dumps(a_item, sort_keys=True)
            _rewrite_backlog_refs(a_item)
            if json.dumps(a_item, sort_keys=True) != before:
                a_item["updated"] = today()
                archive_modified = True

        new_rev = _bump_rev(paths["meta_path"])
        _save_items(items, paths["items_path"])
        _save_pending(pending_items, paths["pending_path"])
        if archive_modified:
            work_tracker_storage.save_archive(archive_items, paths.get("archive_path"))

        old_token = _verifier_token_path_for(paths["data_dir"], old_slug)
        if old_token.exists():
            with contextlib.suppress(OSError):
                os.replace(
                    old_token, _verifier_token_path_for(paths["data_dir"], new_slug)
                )
        old_new_token = _verifier_token_new_path_for(paths["data_dir"], old_slug)
        if old_new_token.exists():
            with contextlib.suppress(OSError):
                os.replace(
                    old_new_token,
                    _verifier_token_new_path_for(paths["data_dir"], new_slug),
                )

        runs = work_tracker_storage.load_runs(runs_file=paths["runs_path"])
        renamed_runs = 0
        for run in runs:
            if run.get("item") == old_slug:
                run["item"] = new_slug
                renamed_runs += 1
        if renamed_runs:
            work_tracker_storage.write_runs_file(runs, runs_file=paths["runs_path"])

        renamed_summary = cast(BacklogItem, renamed_item)["summary"]
        _append_journal_event(
            work_tracker_storage.journal_entry(
                "rename",
                "backlog",
                new_rev,
                slug=new_slug,
                summary=f"renamed an item ({renamed_summary})",
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )

        return MutationResult(
            cmd="rename",
            slug=new_slug,
            status=cast(str, cast(BacklogItem, renamed_item).get("status", "open")),
            rev=new_rev,
            ref=old_slug,
            detail=f"renamed from {old_slug}",
            item=cast(BacklogItem, renamed_item),
            items=items,
            pending_items=pending_items,
        )


def remove_item(
    slug_or_id: str,
    *,
    if_rev: int | None = None,
    verbose: bool = False,
    items_path: Path | None = None,
) -> MutationResult:
    """Permanently delete one backlog item."""
    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])
        enforce_rev_guard(
            "remove", slug_or_id, if_rev, current_rev, items, pending_items
        )

        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("remove", slug_or_id, kind, "backlog")

        index = build_index(items)
        item = index.get(slug)
        if item is None:
            raise NotFoundError(f"[remove] not found: {slug}")

        remaining_items = [i for i in items if i["id"] != slug]
        _purge_inbound_refs({slug}, remaining_items, pending_items)
        new_rev = _bump_rev(paths["meta_path"])
        _save_items(remaining_items, paths["items_path"])
        _save_pending(pending_items, paths["pending_path"])
        with contextlib.suppress(OSError):
            _verifier_token_path_for(paths["data_dir"], slug).unlink()
        with contextlib.suppress(OSError):
            _verifier_token_new_path_for(paths["data_dir"], slug).unlink()

        _append_journal_event(
            work_tracker_storage.journal_entry(
                "remove",
                "backlog",
                new_rev,
                slug=slug,
                summary=cast(str, item.get("summary", "")),
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )

        return MutationResult(
            cmd="remove",
            slug=slug,
            status="removed",
            rev=new_rev,
            ref=slug_or_id,
            detail=cast(str, item.get("summary", "")),
            item=item,
            items=remaining_items,
            pending_items=pending_items,
        )


def run_item(
    slug_or_id: str,
    command: Sequence[str],
    *,
    if_rev: int | None = None,
    timeout: float | None = None,
    cwd: str | None = None,
    items_path: Path | None = None,
) -> RunResult:
    """Execute a command and record it as run evidence."""
    cmd_list = list(command)
    if not cmd_list:
        raise ValidationError(
            "[run] no command given -- usage: work_tracker run <id> -- <command...>",
            state="usage",
        )

    paths = _storage_bundle(items_path)
    # Brief lock 1: resolve + rev guard + item lookup
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])
        enforce_rev_guard("run", slug_or_id, if_rev, current_rev, items, pending_items)

        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("run", slug_or_id, kind, "backlog")

        item = build_index(items).get(slug)
        in_progress_ids = {
            str(i["id"]) for i in items if i.get("status") == "in-progress"
        }

    run_cwd = _derive_run_cwd(item, cwd, in_progress_ids=in_progress_ids)
    head, head_problem = worktree_provenance.read_head(run_cwd)
    if head_problem is not None:
        raise ValidationError(
            f"[run] {head_problem} — a run must name the commit it exercised"
        )
    # rename-transition: remove after the clean-break renames. Both names must
    # be scrubbed, or a caller using the new name leaks compact mode into the
    # child process.
    child_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("DEVSTATUS_AGENT", "WORK_TRACKER_AGENT")
    }
    started_at = datetime.now(UTC).isoformat()
    start_mono = time.monotonic()

    # Subprocess execution outside the lock
    try:
        proc = subprocess.run(
            cmd_list,
            timeout=timeout,
            env=child_env,
            cwd=str(run_cwd),
        )
        exit_code: int | None = proc.returncode
        timed_out = False
    except subprocess.TimeoutExpired:
        exit_code, timed_out = None, True

    duration_s = round(time.monotonic() - start_mono, 3)

    record: RunRecord = {
        "run_id": uuid.uuid4().hex,
        "item": slug,
        "command": " ".join(cmd_list),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "started_at": started_at,
        "duration_s": duration_s,
        "cwd": str(run_cwd),
        "head": head,
    }

    # Brief lock 2: append evidence row. The subprocess already ran, so a
    # migration-lock refusal here must not say to rerun the command.
    try:
        with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
            appended = work_tracker_storage.append_run_record(
                record, runs_file=paths["runs_path"]
            )
    except migration_lock.MigrationLockBusy as exc:
        if exc.state is failure_contract.SharedState.MIGRATION_LOCK:
            detail = (
                f"the migration lock {migration_lock.lock_path()} is held "
                "(a migration is running)"
            )
        else:
            detail = str(exc)
        raise BacklogMutationError(
            f"[run] {detail}; the command already ran, so its run evidence was "
            "not recorded — report that, and do not rerun the command",
            exit_code=failure_contract.REFUSAL_EXIT_CODE,
            state="run-append-refused",
        ) from None

    return RunResult(
        run_id=record["run_id"],
        item=slug,
        command=record["command"],
        exit_code=exit_code,
        timed_out=timed_out,
        started_at=started_at,
        duration_s=duration_s,
        cwd=str(run_cwd),
        appended=appended,
        head=head,
    )


def add_pending_item(
    request: PendingAddRequest,
    *,
    verbose: bool = False,
    items_path: Path | None = None,
) -> MutationResult:
    """Track a new waiting-on-someone-else item."""
    slug = request.id.strip()
    if not slug:
        raise ValidationError("[pending add] 'id' is required")
    err = validate_slug(slug, "pending add")
    if err:
        raise ValidationError(err)

    desc = request.description.strip()
    if not desc:
        raise ValidationError("[pending add] 'description' is required")

    if request.kind not in VALID_PENDING_KINDS:
        raise ValidationError(
            f"[pending add] invalid kind '{request.kind}' — one of: "
            f"{', '.join(sorted(VALID_PENDING_KINDS))}"
        )
    dates = {"sent_at": request.sent_at, "due": request.due}
    _validate_pending_dates("pending add", dates, allow_unset=False)

    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        if any(p["id"] == slug for p in pending_items):
            raise DuplicateSlugError(f"[pending add] duplicate id: {slug}")

        backlog_items = work_tracker_storage.load_items(paths["items_path"])
        index = build_index(backlog_items)
        if slug in index:
            raise DuplicateSlugError(
                f"[pending add] slug '{slug}' already exists as a backlog item — "
                "remove or rename the backlog item first"
            )

        if slug in work_tracker_storage.archived_ids(paths.get("archive_path")):
            raise DuplicateSlugError(
                f"[pending add] slug '{slug}' already exists in archive — "
                "reopen it instead of adding a new item"
            )

        for dep in request.blocking:
            if dep not in index:
                raise ValidationError(
                    f"[pending add] blocking references unknown slug: {dep}"
                )

        item: PendingItem = {
            "id": slug,
            "created": today(),
            "updated": today(),
            "status": "waiting_for_reply",
            "description": desc,
            "kind": request.kind,
            "source_ref": dict(request.source_ref),
            "context": request.context,
            "next_steps": list(request.next_steps),
            "blocking": list(request.blocking),
            "outcome": None,
        }
        for name, value in dates.items():
            if value is not None:
                cast(dict[str, object], item)[name] = value

        pending_items.append(item)
        new_rev = _bump_rev(paths["meta_path"])
        _save_pending(pending_items, paths["pending_path"])

        _append_journal_event(
            work_tracker_storage.journal_entry(
                "add", "pending", new_rev, slug=slug, summary=desc
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )

        return MutationResult(
            cmd="pending add",
            slug=slug,
            status="waiting_for_reply",
            rev=new_rev,
            ref=None,
            detail=desc,
            item=item,
            items=backlog_items,
            pending_items=pending_items,
        )


def update_pending_item(
    slug_or_id: str,
    request: PendingUpdateRequest,
    *,
    if_rev: int | None = None,
    verbose: bool = False,
    items_path: Path | None = None,
) -> MutationResult:
    """Merge an update request into a pending item."""
    if (
        request.status is not UNSET
        and request.status is not None
        and request.status not in VALID_PENDING_STATUSES
    ):
        raise ValidationError(
            f"[pending update] invalid status '{request.status}' — one of: "
            f"{', '.join(sorted(VALID_PENDING_STATUSES))}"
        )

    nulled = [
        f
        for f, val in (
            ("description", request.description),
            ("context", request.context),
            ("next_steps", request.next_steps),
            ("blocking", request.blocking),
            ("source_ref", request.source_ref),
        )
        if val is None
    ]
    if nulled:
        raise ValidationError(
            f"[pending update] field(s) cannot be null: {', '.join(sorted(nulled))} — "
            "omit the field to leave it unchanged"
        )
    dates = {"sent_at": request.sent_at, "due": request.due}
    _validate_pending_dates("pending update", dates, allow_unset=True)

    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        current_rev = work_tracker_storage.load_rev(paths["meta_path"])
        enforce_rev_guard(
            "pending update",
            slug_or_id,
            if_rev,
            current_rev,
            items,
            pending_items,
        )

        kind, slug = resolve_id(slug_or_id, items, pending_items)
        require_kind("pending update", slug_or_id, kind, "pending")

        index = {p["id"]: p for p in pending_items}
        item = index.get(slug)
        if item is None:
            raise NotFoundError(f"[pending update] not found: {slug}")

        backlog_index = build_index(items)
        if request.blocking is not UNSET and request.blocking is not None:
            for dep in request.blocking:
                if dep not in backlog_index:
                    raise ValidationError(
                        f"[pending update] blocking references unknown slug: {dep}"
                    )

        old_status = item.get("status")
        fields: list[str] = []

        if request.description is not UNSET and request.description is not None:
            item["description"] = request.description
            fields.append("description")
        if request.context is not UNSET and request.context is not None:
            item["context"] = request.context
            fields.append("context")
        if request.outcome is not UNSET:
            item["outcome"] = request.outcome
            fields.append("outcome")
        if request.source_ref is not UNSET and request.source_ref is not None:
            item["source_ref"] = dict(request.source_ref)
            fields.append("source_ref")
        if request.next_steps is not UNSET and request.next_steps is not None:
            item["next_steps"] = list(request.next_steps)
            fields.append("next_steps")
        if request.blocking is not UNSET and request.blocking is not None:
            item["blocking"] = list(request.blocking)
            fields.append("blocking")
        for name, value in dates.items():
            if value is UNSET:
                continue
            if value is None:
                cast(dict[str, object], item).pop(name, None)
            else:
                cast(dict[str, object], item)[name] = value
            fields.append(name)
        if request.status is not UNSET and request.status is not None:
            fields.append("status")
            _apply_status_transition(
                cast(dict[str, object], item),
                request.status,
                "resolved_at",
                "resolved",
            )
            item["status"] = request.status

        item["updated"] = today()
        new_status = item.get("status")
        new_rev = _bump_rev(paths["meta_path"])
        _save_pending(pending_items, paths["pending_path"])

        _append_journal_event(
            work_tracker_storage.journal_entry(
                "update",
                "pending",
                new_rev,
                slug=slug,
                summary=cast(str, item.get("description", "")),
                from_status=old_status if old_status != new_status else None,
                to_status=new_status if old_status != new_status else None,
                fields=sorted(fields),
            ),
            journal_file=paths["journal_path"],
            verbose=verbose,
        )

        return MutationResult(
            cmd="pending update",
            slug=slug,
            status=cast(str, item.get("status", "")),
            rev=new_rev,
            ref=slug_or_id,
            detail=cast(str, item.get("description", "")),
            item=item,
            items=items,
            pending_items=pending_items,
        )


# ── Candidate 13 Batch Primitive: mutation_transaction ────────────────────────


class BacklogTransaction(Protocol):
    """Transaction interface providing single-lock fail-fast batch adds."""

    def index(self) -> BacklogIndex: ...

    def pending_items(self) -> list[PendingItem]: ...

    def add_item(self, request: NewItemRequest) -> MutationResult: ...


class _BacklogTransactionImpl:
    def __init__(
        self,
        items: list[BacklogItem],
        pending_items: list[PendingItem],
        index: BacklogIndex,
        paths: dict[str, Path | None],
        verbose: bool = False,
    ) -> None:
        self._items = items
        self._pending_items = pending_items
        self._index = index
        self._paths = paths
        self._verbose = verbose
        self._archived_ids = work_tracker_storage.archived_ids(
            paths.get("archive_path")
        )

    def index(self) -> BacklogIndex:
        return self._index

    def pending_items(self) -> list[PendingItem]:
        return self._pending_items

    def add_item(self, request: NewItemRequest) -> MutationResult:
        slug = request.id.strip()
        if not slug:
            raise ValidationError("[add] 'id' is required")
        err = validate_slug(slug, "add")
        if err:
            raise ValidationError(err)
        if not request.summary.strip():
            raise ValidationError("[add] 'summary' is required")
        if request.priority is not None and request.priority not in VALID_PRIORITIES:
            raise ValidationError(
                f"[add] invalid priority '{request.priority}' — must be one of: "
                f"{', '.join(sorted(VALID_PRIORITIES))}"
            )

        if request.no_worker is not None and not isinstance(request.no_worker, bool):
            raise ValidationError("[add] 'no_worker' must be a boolean")
        if request.no_worker_reason is not None and not isinstance(
            request.no_worker_reason, str
        ):
            raise ValidationError("[add] 'no_worker_reason' must be a string")

        if slug in self._index:
            raise DuplicateSlugError(f"[add] duplicate slug: {slug}")
        if slug in self._archived_ids:
            raise DuplicateSlugError(
                f"[add] duplicate slug: {slug} (exists in archive)"
            )
        if any(p["id"] == slug for p in self._pending_items):
            raise DuplicateSlugError(
                f"[add] slug '{slug}' already exists as a pending item — "
                "remove or rename the pending item first"
            )
        _refuse_obe_blockers("add", request.blocked_by, self._index)

        item: BacklogItem = {
            "id": slug,
            "created": today(),
            "updated": today(),
            "status": "open",
            "summary": request.summary.strip(),
            "category": request.category,
            "blocked_by": list(request.blocked_by),
            "related_files": [dict(rf) for rf in request.related_files],
            "context": request.context,
            "next_steps": request.next_steps,
        }
        if request.priority is not None:
            item["priority"] = request.priority
        if request.no_worker is not None:
            item["no_worker"] = request.no_worker
        if request.no_worker_reason is not None:
            item["no_worker_reason"] = request.no_worker_reason
        if request.resource_tags:
            item["resource_tags"] = _normalize_resource_tags(
                request.resource_tags, "add"
            )

        token_to_publish: str | None = None
        if request.acceptance is not None:
            problems = _validate_acceptance_shape(request.acceptance)
            if problems:
                raise ValidationError("[add] " + "; ".join(problems))
            token_to_publish = _store_acceptance(
                item,
                data_dir=self._paths["data_dir"],
                slug=slug,
                new_criteria=_normalize_acceptance_criteria(request.acceptance),
                new_iv=bool(request.acceptance.get("independent_verifier")),
                existing_acc=None,
                history_kind=None,
                history=[],
                previous={},
            )

        self._items.append(item)
        self._index[slug] = item

        new_rev = _bump_rev(self._paths["meta_path"])
        _save_items(self._items, self._paths["items_path"])
        if token_to_publish is not None:
            _publish_verifier_token(self._paths["data_dir"], slug)
        _append_journal_event(
            work_tracker_storage.journal_entry(
                "add", "backlog", new_rev, slug=slug, summary=item["summary"]
            ),
            journal_file=self._paths["journal_path"],
            verbose=self._verbose,
        )

        return MutationResult(
            cmd="add",
            slug=slug,
            status="open",
            rev=new_rev,
            ref=None,
            detail=item["summary"],
            item=item,
            items=self._items,
            pending_items=self._pending_items,
        )


@contextmanager
def mutation_transaction(
    *, items_path: Path | None = None, verbose: bool = False
) -> Iterator[BacklogTransaction]:
    """Hold backlog_lock once for batch operations; yields BacklogTransaction."""
    paths = _storage_bundle(items_path)
    with work_tracker_storage.backlog_lock(paths["data_dir"], paths["lock_file"]):
        items = work_tracker_storage.load_items(paths["items_path"])
        pending_items = work_tracker_storage.load_pending(paths["pending_path"])
        index = build_index(items)
        tx = _BacklogTransactionImpl(
            items, pending_items, index, paths, verbose=verbose
        )
        yield tx
