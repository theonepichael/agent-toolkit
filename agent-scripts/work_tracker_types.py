"""Backlog data model — the on-disk shapes shared across the work_tracker stack.

Single source of truth for ``Gate``, ``RunRecord``, ``BacklogItem``,
``PendingItem``, and ``BacklogIndex``. Every other work_tracker module imports
these rather than redefining them — two independent copies of the same
schema can only drift, never help.
"""

from __future__ import annotations

from typing import NotRequired, TypedDict

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "none"

STATUSES: frozenset[str] = frozenset(
    {"open", "in-progress", "in-review", "done", "obe"}
)
"""Every backlog item status. ``obe`` (overtaken by events) closes an item
whose need went away without this item doing the work."""

TERMINAL_STATUSES: frozenset[str] = frozenset({"done", "obe"})
"""Statuses that close an item: shipped (``done``) or no longer needed (``obe``)."""

SENDBACK_REASONS: tuple[str, ...] = (
    "over-built",
    "weak-tests",
    "reuse-existing",
    "wrong-behavior",
    "design",
    "report-rules",
    "docs-sync",
    "other",
)
"""What was wrong with a send-back's diff, recorded with every ``sendback``."""

SENDBACK_FAULTS: tuple[str, ...] = ("worker", "brief", "foreman")
"""Whose miss a send-back was: the worker's, a changed brief, or the foreman's."""


class Gate(TypedDict):
    """A judgment-step verification checkpoint on a backlog item.

    Set once via ``gate-set`` when an item's plan/spec is classified
    (mechanical steps need no gate; a plan with judgment steps gets
    ``required: True`` and ``criteria`` drawn from those steps' acceptance
    criteria). ``passed_at`` stays ``None`` until ``gate-pass`` records one,
    and every ``gate-set`` call resets ``passed_at`` to ``None``
    — re-classifying (e.g. after a plan revision) invalidates any prior
    pass, mirroring grill.py's ``revise`` resetting a decision's verdict.

    ``gate-pass`` only records a pass when every criterion is covered by
    recorded run evidence (a command executed via the ``run`` subcommand)
    or an explicit per-criterion manual note — a bare claim is refused.
    ``set_at`` (full aware-UTC ISO datetime) stamps the current gate
    generation: run evidence with ``started_at`` older than ``set_at`` no
    longer counts, so re-classifying automatically orphans older evidence
    without deleting it. Gates classified before ``set_at`` existed carry
    no key, which gate-pass treats as "no lower bound". ``passed_via`` is
    ``run-evidence``/``manual``/``mixed``; ``coverage`` maps each criterion
    number to ``{"kind": "run", "run_id": ...}`` or
    ``{"kind": "manual", "note": ...}`` so ``show`` displays what
    satisfied what.
    """

    # `passed: bool | None` was dropped — redundant with `passed_at`
    # (non-None means passed); don't reintroduce it.
    required: bool
    criteria: list[str]
    passed_at: str | None
    set_at: NotRequired[str]
    passed_via: NotRequired[str]
    coverage: NotRequired[dict[str, dict[str, str]]]
    verified_by: NotRequired[dict[str, str]]


class ContractRef(TypedDict):
    """One contract clause a criterion cites.

    ``repo`` is the main checkout root — the realpath of the parent of
    ``git rev-parse --git-common-dir`` — so a linked worker worktree, a
    symlinked path and a subdirectory input all resolve to the same string.
    ``path`` is POSIX and relative to that root.
    """

    repo: str
    path: str
    clause: str


class AcceptanceCriterion(TypedDict):
    """One acceptance criterion plus the contract clauses it cites.

    ``refs`` may be empty, meaning "operator-stated, no contract clause".
    Gate comparison uses ``text``; ``refs`` drives the contract-touch
    callout and the step-5/6 contract-derivation rules.
    """

    text: str
    refs: list[ContractRef]


class Acceptance(TypedDict):
    """Contract-derived acceptance criteria locked against worker weakening.

    Set before any worker starts (status ``open`` and ``worked_by`` empty),
    then frozen for the item's life: workers can only *append* gate
    criteria, never drop or reword acceptance ones. When
    ``independent_verifier`` is true, ``gate-pass`` requires a verifier
    token file whose content hashes to ``verifier_token_sha256`` — only the
    hash is stored on the item, never the token. ``history`` is in-item,
    appended on every replacement after the first and never truncated.
    """

    criteria: list[AcceptanceCriterion]
    independent_verifier: bool
    set_at: str
    set_by: dict[str, str]
    verifier_token_sha256: NotRequired[str]
    history: list[dict[str, object]]


class RunRecord(TypedDict):
    """One recorded command execution — a row of the ``runs.jsonl`` sidecar.

    Written by the ``run`` subcommand, which executes the command itself
    (never accepting a self-reported result) and appends one JSON line per
    run: ``{run_id, item, command, exit_code, timed_out, started_at,
    duration_s, cwd, head}``. ``exit_code`` is ``None`` exactly when
    ``timed_out`` is true. ``head`` is the commit checked out in ``cwd``
    when the run started (None outside any git repository); rows written
    before it existed omit it. ``gate-pass`` cites rows from this file as
    per-criterion evidence; ``item`` holds the owning backlog slug.
    """

    run_id: str
    item: str
    command: str
    exit_code: int | None
    timed_out: bool
    started_at: str
    duration_s: float
    cwd: str
    head: NotRequired[str | None]


class ObeRecord(TypedDict):
    """Why an item was closed as overtaken by events.

    Present on a backlog item exactly while its ``status`` is ``"obe"``,
    set by ``obe`` and cleared by ``reopen``. ``superseded_by`` names what
    delivered the item's need (an item slug, commit SHA, PR URL, or upstream
    release); its absence means the need went away on its own. ``at`` is a
    date in the same ``YYYY-MM-DD`` form as ``completed_at``; ``by`` is the
    harness that recorded it.
    """

    reason: str
    superseded_by: NotRequired[str]
    at: str
    by: str


class BacklogItem(TypedDict):
    """A single backlog item as stored in ``items.json`` (schema v2).

    ``priority`` and ``completed_at`` are absent unless explicitly set —
    absence of ``priority`` is equivalent to ``"normal"`` (see
    :data:`_PRIORITY_RANK`), and ``completed_at`` only exists while
    ``status`` is ``"done"`` (stamped and cleared by
    :func:`_apply_status_transition`). ``obe`` likewise only exists while
    ``status`` is ``"obe"`` (see :class:`ObeRecord`). ``gate`` is likewise absent on any
    item created before its introduction or never classified — absence is
    equivalent to an inert gate (see :func:`_gate_blocks`), the same
    absence-means-default convention ``priority`` already uses.
    ``integration_branch`` is absent unless declared via ``update``: a bare
    local branch name that replaces the default branch as the merge target
    of the review/approve/done committed-work guard. ``no_worker`` is absent
    unless an item opts out of worker delegation (``launch --slug``); when
    ``true``, ``ready`` stamps
    both ``worker_safe`` and ``serial_safe`` false whatever its repo.
    ``no_worker_reason`` is an optional human-readable explanation surfaced
    in refusal messages, only meaningful while ``no_worker`` is truthy.
    ``resource_tags`` is absent unless the item declares exclusive resource
    claims a scheduler can read: a list of
    short identifier strings, each matching ``^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$``,
    validated and de-duplicated on write by ``work_tracker_mutation`` and
    emitted verbatim in ``ready`` output so ``selectSchedulable`` can hold two
    items sharing a tag apart.
    """

    id: str
    created: str
    updated: str
    status: str
    summary: str
    category: str
    blocked_by: list[str]
    related_files: list[dict[str, object]]
    context: str
    next_steps: str | list[str]
    priority: NotRequired[str]
    completed_at: NotRequired[str]
    review_feedback: NotRequired[str]
    review_content_hash: NotRequired[str]
    gate: NotRequired[Gate]
    integration_branch: NotRequired[str]
    no_worker: NotRequired[bool]
    no_worker_reason: NotRequired[str]
    resource_tags: NotRequired[list[str]]
    acceptance: NotRequired[Acceptance]
    worked_by: NotRequired[list[dict[str, str]]]
    obe: NotRequired[ObeRecord]


class PendingItem(TypedDict):
    """A single waiting-on-someone-else item as stored in ``pending_items.json``.

    ``resolved_at`` is absent unless ``status`` is ``"resolved"`` (stamped
    and cleared by :func:`_apply_status_transition`). ``sent_at`` (when the
    ask went out) and ``due`` (the date to act by) are optional
    ``YYYY-MM-DD`` dates, absent when unset.
    """

    id: str
    created: str
    updated: str
    status: str
    description: str
    kind: str
    source_ref: dict[str, object]
    context: str
    next_steps: list[str]
    blocking: list[str]
    outcome: str | None
    resolved_at: NotRequired[str]
    sent_at: NotRequired[str]
    due: NotRequired[str]


type BacklogIndex = dict[str, BacklogItem]


def blocker_resolved(dep: BacklogItem | None) -> bool:
    """Whether a ``blocked_by`` referent no longer holds its dependent back.

    A blocker is resolved exactly when it names an existing backlog item in
    a terminal status. A missing referent stays unresolved, so a dangling
    slug never silently releases its dependent.
    """
    return dep is not None and dep.get("status") in TERMINAL_STATUSES
