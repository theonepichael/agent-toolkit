#!/usr/bin/env python3
"""adversarial_review.py — one-shot adversarial critique of a plan from a non-Claude
backend. Single-round by design: the multi-round loop, plan revision, and
convergence judgment all require LLM reasoning and live in prose instructions,
not here.

Described by: templates/adversarial_review.md.tmpl, the canonical body template
gen_adversarial_review.py generates the eight adversarial-review skill/command
copies from (claude/commands/adversarial-review.md, pi/prompts/adversarial-review.md,
opencode/command/adversarial-review.md and the five per-harness
skills/adversarial-review/SKILL.md copies). Changing this
script's flags, env vars, or their behavior? Re-read
templates/adversarial_review.md.tmpl and this file's docstring together before
committing — INTERFACES.md's entry for this module is generated from the
docstring below, and gen_adversarial_review.py --check partially guards the
template against it (see that script's own docstring), but a behavior change
with no corresponding flag/name change isn't caught structurally. See
CLAUDE.md's "Keeping skill docs in sync with their scripts".

Programmatic API: review_plan(ReviewRequest) -> ReviewResult is the facade's
only public entry point over the llm_backends boundary — it runs the same
candidate loop the review subcommand runs, collects stderr-bound diagnostics
on the result/exception instead of printing (except the once-per-process
deprecation line for a retired SECOND_OPINION_* variable), and raises typed errors
(ReviewError subclasses for configuration problems; AllBackendsFailedError —
a BackendError subclass — when every candidate fails). cmd_review is a thin
adapter over it.

Subcommands
  detect   print each backend's presence and isolation-contract eligibility as JSON
           (--mode text-only|grounded selects the contract view; grounded also
           checks the per-mode read-reach override)
  review   one adversarial critique of a plan file or inline text, or, with
           --diff, a bug-hunting review of the staged diff in --dir. When
           stdout is a regular file another live run is already writing,
           refuses (exit 1) before calling any backend: concurrent redirects
           into one file splice the critiques together
  probe   run one trivial text-only health request per pool model and print a
           per-model availability report as JSON (exit 1 when any probed model
           is unavailable; tests must mock the runners, never probe for real).
           Each probed entry carries the installed CLI's own version, so an
           outdated binary cannot pass for a model outage.
           Also warns on stderr (not the JSON, not the exit code; suppressed
           by --quiet) when two backends' configured models share a family
           token, which narrows the distinct families rotation can serve
  panel <plan-file-or-text>
           multi-model panel discussion: round 1 sends the brief to N chosen
           panelists in parallel, round 2 (the single cross-round) gives each
           survivor but the synthesizer the others' round-1 answers anonymised
           (Reviewer A/B/…) to cross-examine, and once that round has finished
           the first survivor synthesizes a final Agreed/Disputed/Open summary
           from the round-1 positions plus whatever replies arrived. When the
           synthesizer's payload limit would be exceeded, evidence is elided
           with an explicit marker rather than the panel abandoned: round-1
           positions are dropped lowest-letter first (the synthesizer's own is
           pinned, and at least two stay), then round-2 replies the same way,
           and the failure list records each elision — saying so as well when
           not even the round-2 marker fits, in which case the summary is built
           from the round-1 positions that did fit. Because eviction is a
           lowest-letter prefix drop, the payload-limit cases are still fatal
           when no permitted drop fits at the two-position floor — a panel that
           could fit some *other* pair does not count.
           Every
           reply is appended to the --transcript file as it lands (path printed
           at start). Fewer than 2
           successful panelists is an error, never a silent single-model review.
           A panelist is a (backend, pool model) slot, not a backend: with
           --backends the roster is the named backends as given (each on its
           own backend's configured model, exactly as before), and without it
           one slot per distinct model family over every eligible backend's
           pools — so a machine with one backend installed but several model
           families in its pool runs a real panel instead of dying on "needs
           2 distinct backends". Families come from the same guess and
           ADVERSARIAL_REVIEW_FAMILY_ALIASES that --author-model resolves with;
           fewer than 2 distinct families after --author-model exclusion is an
           error naming the families found. --author-model drops every slot of
           the author's family from either roster, exactly as it does for
           --review.
           Before round 1, a configured-model preflight checks each panelist's
           own model (its pool entry when the roster pinned one, else
           ADVERSARIAL_REVIEW_<BACKEND>_MODEL, the pool's first entry for the
           backends whose runner consults one, or agy's built-in default)
           against that backend's own model catalogue — `agy models`,
           pi's `~/.pi/agent/models-store.json`, `opencode models` —
           reporting an absent id up front as that backend's round-1 failure
           instead of letting it surface as a raw subprocess error, as is a
           backend whose listing command ran and printed output this parser
           does not recognise (so a changed vendor format cannot switch the
           check off silently); a backend with no catalogue, a failed listing
           command or an empty one (codex, copilot among them) is instead
           reported as unverifiable and still runs. Files a brief cites under the grill
           data root are inlined into round 1's prompt, because backend
           sandboxes cannot read them; content that would exceed the smallest
           panelist's payload limit is trimmed with an explicit marker.
  bind-notes <artifact>
           stamp <artifact without suffix>-critique-notes.md with the
           artifact's SHA-256 as its first line
           (``<!-- critiqued-sha256: <hex> -->``), replacing any earlier
           marker; prints the notes path. Exit 1 when the artifact or the
           notes file is missing. Run by the adversarial-review skill after the
           final plan and notes are saved.
  check-notes <artifact>
           print one status for that binding and exit 0 whatever it is:
           current (marker matches the artifact's bytes), stale (artifact
           changed since binding), unbound (notes lack a first-line marker),
           missing (no notes file), no-artifact. backlog-item's resume check
           trusts a finished critique only on ``current``. Writes nothing.
  Neither notes subcommand creates the data directory, takes the migration
  lock, or counts as a review round.

Flags
  --quiet, -q      suppress non-essential output
  --verbose, -v    emit extra diagnostic messages to stderr
  --dir <path>     (review only) root directory of the codebase to inspect in grounded review (default: current working directory)
  --diff           (review only) review the staged diff (`git diff --cached` in
                   --dir) instead of a plan: the prompt hunts for correctness
                   bugs, regressions, missed callers, test gaps and doc drift,
                   lists removable or over-built code in a "Simplifications:"
                   section, and answers "No findings." on the first line when
                   there are no defects. Mutually exclusive with
                   <plan-file-or-text>; an empty staged diff or a git failure
                   is an error (exit 1), never a silent pass. Staged files left
                   out of the diff — linguist-generated, no_egress-protected,
                   or caller-excluded — are named above; protected files are
                   never shown, and an all-protected scope is an error too.
                   The round cap applies only with --run-id (a diff has no
                   stable file path to key on).
  --backend NAME[,NAME...]  (review only) force backend(s) in order, first
                   success wins; turns backend rotation off (see Backend
                   rotation below).
  --author-model ID  the model id of the session asking for the review, or of
                   the session asking for the panel. Every candidate (every
                   panelist, for the panel) whose model resolves to that id's
                   family (see ADVERSARIAL_REVIEW_FAMILY_ALIASES below) is
                   dropped, so the reviewer is never the author's own model
                   family — even when the author's harness is not a backend at
                   all, and even on a machine with only one backend installed.
                   Omitted: nothing is excluded. A routing mode is not a model
                   id and is refused on both subcommands (exit 1) before any
                   family is resolved: `auto` (and its provider-prefixed or
                   suffixed spellings) would resolve to a family no reviewer
                   has, excluding nobody while looking like it had — a Copilot
                   `--model auto` session gets its real id from
                   copilot_author_model.py (and drops the flag when that prints
                   nothing). For the review, omission prints "author family
                   unknown" in the critique header, exclusion is priority-order
                   only (a --model-index pin or a single-model override names
                   the reviewer, so that model runs unchanged and the header
                   still prints the author family, the same rule
                   --exclude-backend follows), and excluding every candidate is
                   the usual "no backend available" error (exit 1) naming the
                   family. For the panel, it applies to an explicit --backends
                   roster too, and excluding everyone is the panel's own "needs
                   at least 2 panelists" error naming what was dropped.
  --exclude-backend NAME  (review only) skip NAME in priority-order backend
                   selection; repeatable. A blunter tool than --author-model:
                   it excludes a whole harness, so on a single-backend machine
                   it excludes everything. Applied before rotation, so an
                   excluded backend never rotates in. Excluding every
                   installed backend is the usual "no backend available"
                   error (exit 1). An unknown NAME, or combining it with
                   --backend, is an error.
  --diff-path P    (review only, with --diff) limit the staged diff to git
                   pathspec P; repeatable, and ':!<glob>' excludes. Splits a
                   diff too large for one prompt (see the payload-size limit)
                   into reviewable parts. Without --diff it is an error.
  --image PATH     (review only) attach an image file to the review
                   (repeatable): the images plus the rubric (the plan/prompt
                   text) go to a vision-capable backend. The review then runs
                   text-only (no codebase read tools), and is mutually
                   exclusive with --diff. Images are limited to
                   MAX_IMAGE_COUNT=8 files, MAX_IMAGE_BYTES=5000000 each, and
                   the suffixes .png/.jpg/.jpeg/.gif/.webp/.bmp. A backend
                   without a headless image flag (agy) is skipped in
                   priority/list selection or fails explicitly when forced —
                   never a silent text-only review. Backend image support is
                   recorded in llm_backends.BACKEND_IMAGE_INPUT (surveyed from
                   each CLI's real flags: codex -i, pi @file, copilot
                   --attachment, opencode --file).
  --prompt-only    (review only) print the exact prompt the review would send
                   (plan or --diff, grounded or --text-only) and exit 0,
                   calling no backend and spending no round — for a caller
                   running its own reviewer, e.g. a same-model subagent when
                   no backend is available.
  --text-only      (review only) disable codebase exploration and run ungrounded text-only critique
  --model-index N  (review only) 0-based index into the selected backend's
                   model pool (ADVERSARIAL_REVIEW_<BACKEND>_MODEL_POOL) for this
                   call — a manual pin of one pool entry, usually with
                   --backend. Turns backend rotation off; a pool-skip can
                   still advance to a later entry of the same backend.
                   Supported for codex, agy, pi, opencode, and copilot. An explicit
                   index selects the pool even when a single-model override
                   is set, and is a hard error if the selected backend has no
                   configured pool or the index is out of range — it no
                   longer silently falls back. Must be non-negative.

Env vars
  AGENT_TOOLKIT_TIMING=1           opt-in timing JSONL under $XDG_STATE_HOME/agent-toolkit
                                    (default ~/.local/state); no prompts or argv
  ADVERSARIAL_REVIEW_CODEX_EFFORT       Codex reasoning effort (default "high"); the
                                    effort in Codex's own config.toml is ignored
  ADVERSARIAL_REVIEW_CODEX_MODEL        force the Codex CLI model (default: unset)
  ADVERSARIAL_REVIEW_CODEX_MODEL_POOL   comma-separated Codex model pool
                                    (default: unset). An unindexed review
                                    starts at its first entry — or, on a
                                    rotating keyed review, at the
                                    least-recently-served family — and
                                    pool-skips forward; --model-index picks one. ADVERSARIAL_REVIEW_CODEX_MODEL, if
                                    set without --model-index, wins outright
                                    over the pool; an explicit --model-index
                                    selects the pool regardless.
  ADVERSARIAL_REVIEW_AGY_MODEL          force the agy model (default "gemini-4-neon-high")
  ADVERSARIAL_REVIEW_AGY_MODEL_POOL     comma-separated agy model pool
                                    (default: unset). An unindexed review
                                    starts at its first entry — or, on a
                                    rotating keyed review, at the
                                    least-recently-served family — and
                                    pool-skips forward; --model-index picks one. ADVERSARIAL_REVIEW_AGY_MODEL, if
                                    set without --model-index, wins outright
                                    over the pool; an explicit --model-index
                                    selects the pool regardless.
  ADVERSARIAL_REVIEW_PI_MODEL           force the Pi model (default: unset, Pi's
                                    configured default model)
  ADVERSARIAL_REVIEW_PI_MODEL_POOL      comma-separated Pi model pool
                                    (default: unset). An unindexed review
                                    starts at its first entry — or, on a
                                    rotating keyed review, at the
                                    least-recently-served family — and
                                    pool-skips forward; --model-index picks one. ADVERSARIAL_REVIEW_PI_MODEL, if
                                    set without --model-index, wins outright
                                    over the pool; an explicit --model-index
                                    selects the pool regardless.
  ADVERSARIAL_REVIEW_COPILOT_MODEL      force the Copilot model (default: unset)
  ADVERSARIAL_REVIEW_OPENCODE_MODEL     force the opencode adversary-agent model (default: live config)
  ADVERSARIAL_REVIEW_OPENCODE_MODEL_POOL  comma-separated opencode model pool
                                      (default: unset). An unindexed review
                                      starts at its first entry — or, on a
                                      rotating keyed review, at the
                                      least-recently-served family — and
                                      pool-skips forward; --model-index picks one. ADVERSARIAL_REVIEW_OPENCODE_MODEL,
                                      if set without --model-index, wins
                                      outright over the pool; an explicit
                                      --model-index selects the pool
                                      regardless.
  ADVERSARIAL_REVIEW_COPILOT_MODEL_POOL   same, for the copilot backend and
                                      ADVERSARIAL_REVIEW_COPILOT_MODEL. copilot's
                                      --model flag requires a GitHub Copilot Pro
                                      or Enterprise plan: on a free tier no id
                                      works and the call fails with an
                                      entitlement error naming this variable --
                                      leave the pool unset there so copilot
                                      uses its default.
  ADVERSARIAL_REVIEW_FAMILY_ALIASES    token=family,... corrections for the
                                    model-family guess (default: unset). The guess
                                    is the leading letters of a model id after any
                                    provider/ prefix, and it decides
                                    --author-model exclusion, rotation's
                                    family order, and probe's reported
                                    families. A provider-prefixed id such as
                                    anthropic.claude-sonnet resolves to anthropic,
                                    so it needs anthropic=claude here. Both sides
                                    are lowercase letters; a repeated key keeps the
                                    last value.
  ADVERSARIAL_REVIEW_TIMEOUT_SECONDS    default per-backend timeout in seconds (default 120)
  ADVERSARIAL_REVIEW_CODEX_TIMEOUT_SECONDS override the timeout for codex calls only
  ADVERSARIAL_REVIEW_AGY_TIMEOUT_SECONDS      override the timeout for agy calls only
  ADVERSARIAL_REVIEW_PI_TIMEOUT_SECONDS       override the timeout for pi calls only
  ADVERSARIAL_REVIEW_OPENCODE_TIMEOUT_SECONDS override the timeout for opencode calls only
  ADVERSARIAL_REVIEW_COPILOT_TIMEOUT_SECONDS  override the timeout for copilot calls only
                                     Unset/blank/non-integer/zero/negative
                                     falls back to ADVERSARIAL_REVIEW_TIMEOUT_SECONDS
                                     (opencode to max(that, 450) in text-only or
                                     max(that, 600) in grounded — measured
                                     text-only latency is 200-270s while
                                     progressing grounded runs exceeded 450s;
                                     the flat default timed out on real
                                     critiques;
                                     codex to max(that, 600) — a review at its
                                     default high effort has taken 270s;
                                     agy/copilot grounded
                                     reviews to max(that, 600) — a grounded
                                     review reads the codebase and large specs
                                     timed out at the flat 120s default; pi to
                                     max(that, 600) — its pool models' real
                                     review prompts have completed in 68-451s,
                                     several needing more than the flat 120s,
                                     and every recorded pi timeout since
                                     2026-11-24 was a 120s budget kill. A
                                     backend-unspecific value below a floor
                                     does not drop that backend below it —
                                     name the per-backend override (e.g.
                                     ADVERSARIAL_REVIEW_PI_TIMEOUT_SECONDS)
                                     to go lower).
                                     A value above 600 is clamped to 600 —
                                     the hard ceiling on every timeout,
                                     default or overridden.

Pool skip-to-next-model: a pool attempt that fails with a tool-call-instead-
of-text reply (BackendToolUseError — a real tool_use event or leaked
tool-call markup), or, for the opencode backend, an error naming the model
access as disabled ("Model access is disabled"), skips to the next pool
model instead of failing the round. A skipped pair is quarantined for the
process (:data:`_UNFIT_MODELS`), the skip is recorded in backend_calls.jsonl
as an ``outcome="skipped"`` record, and the surviving attempt's record names
``fallback_reason="pool_skip"``. A single-model override stays strict: the
caller named the model, so there is no silent replacement.

Backend rotation: a keyed review (--run-id, or the plan-file path) with
  neither --backend nor --model-index rotates priority-order selection
  across (backend, model) slots. The run's state file records which slot
  served and which slots failed each round (cleared with the run when a
  plan-path key expires): the next round sorts failed slots last, then
  least-recently-served model family first, then least-recently-served
  backend, then least-recently-served slot, with priority order and pool
  index breaking ties. Families come from the same _family_token guess plus
  ADVERSARIAL_REVIEW_FAMILY_ALIASES that --author-model resolves with, so a
  pool holding several families gives a single-backend machine something to
  rotate over instead of re-hitting pool[0]; with one family per backend
  (the at-home pools) the order is exactly the backend rotation this
  replaces. Only a real dispatch counts as a failure — a timeout, an error,
  an empty or tool-use answer — so a payload-size rule-out, an
  all-quarantined pool, or a missing install is re-checked cheaply instead
  of demoted. A failed preferred backend still skips forward through the
  normal fallback with a stderr notice naming what it was passed over for
  (suppressed by --quiet), and the policy is the pure function
  slot_rotation_order(); rotation_order() is its one-slot-per-backend view.

Files written: <data-dir>/adversarial-review-runs/<sha256>.json — a per-run
  critique counter used to enforce the round cap (see Round-cap enforcement
  below), plus the ``served``/``failed`` backend histories and the
  ``served_slots``/``failed_slots`` (backend, model) histories that drive
  slot rotation.

Round-cap enforcement (added 2026-09-24, after a worker ignored the documented cap and ran 31 critique rounds on one spec): ``review`` refuses
  once a run has already had ``MAX_ROUNDS`` critiques. The counter is keyed by
  the caller-supplied ``--run-id`` (the adversarial-review skill passes one per
  loop) or, when that is omitted, by the resolved absolute plan-file path — so
  a loop on the same plan file is caught even without ``--run-id``. Inline-text
  reviews with no ``--run-id`` have nothing stable to key on and stay
  unenforced. The ``--allow-extra-round`` flag lifts the cap; it is documented
  for humans (this docstring, INTERFACES.md, the generated skill text) but
  deliberately never named in the refusal message, so a runaway loop cannot
  read the bypass out of it.

Absent-config notice: a review whose dispatched backend has no model pool
and no single-model override configured (both env vars unset) prints a
one-line stderr notice saying so, naming the pool var, where to set it, and
a realistic example — suppressed by --quiet. The run still proceeds with the
backend's default model. See README.md's "What you supply vs. what the
toolkit creates" section for the full supplied-vs-created contract.

Failure contract: every failure of this script (argument parsing, setup, and
every subcommand except the internal ``panel-worker``, whose parent reads its
stderr verbatim) ends stderr with two footer lines, a recovery step and then
one machine-readable state:
    [adversarial_review] next: <what the calling agent should do>
    [adversarial_review] fallback=<outcome>   or   reason=<outcome>
  Only the :data:`FALLBACK_OUTCOMES` (``eligible-exhausted``: every eligible
  backend was dispatched and failed; ``no-backend``: none installed, or no
  forced one is; ``no-sandbox``: a grounded ``--diff`` review blocked only by
  this host's missing OS sandbox) let a caller use its own fallback reviewer;
  ``--diff`` reviews keep ``fallback=eligible-exhausted``, while a plan review
  whose typed cause names one retry reports ``reason=tool-denied``, ``timeout``
  or ``timeout-ceiling`` instead. Every other failure uses
  ``reason=<state>`` (``reason=usage`` for argument errors, exit 2; a
  migration-lock refusal exits 75 with ``reason=migration-lock`` or
  ``reason=lock-unusable``), and ``reason=unclassified`` names one nothing
  classified. A backend held back (payload size, quota cooldown, quarantine)
  outranks a real failure elsewhere, because it could still answer. The states
  are :class:`ReviewOutcome` plus the shared :class:`failure_contract.SharedState`.
  Marker-like text inside vendor or error detail is redacted. Declared results
  (``probe``'s valid unhealthy report, exit 1; ``check-notes``' statuses, exit
  0) print no footer.

Exit codes: 0 success or ``--help``; 1 any failure and ``probe``'s declared
unhealthy report (no backend available, all backends failed, bad
--focus-file, missing subcommand, --diff with an empty staged diff or a plan
argument, neither a plan nor --diff, --spec without --diff or naming a
missing, unreadable or blank file); 2 argument-usage error with a footer;
75 migration-lock refusal.

Requires Python 3.12+.
"""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import FrameType
from typing import NoReturn, TextIO

import agent_toolkit_paths
import cli_common
import failure_contract
import llm_backends
import migration_lock
import rename_transition  # rename-transition: remove after the clean-break renames
import worker_policy
from llm_backends import (
    BackendError,
    _backend_failure,
    _finalize_text_response,
    _opencode_json_events,
    _opencode_text_chunks,
    _raise_on_tool_use,
    _safe_get,
    available_backends,
)

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "writer"

BACKEND_PRIORITY = llm_backends.BACKEND_PRIORITY


def _data_dir() -> Path:
    """Shared artifact storage, the same directory grill.py owns.

    Resolved at each call so a long-lived process follows a layout flip.
    Kept in sync with grill.py's store by test_adversarial_review.py's
    DataDirSelfEnsureTests.
    """
    return agent_toolkit_paths.path_for("decisions")


MAX_FOCUS_FILE_BYTES = 8192


# --- review_plan facade -----------------------------------------------------
#
# The facade's only public entry point is review_plan(): typed request/result
# objects over the same orchestration cmd_review used to inline. All
# subprocess/network effects stay delegated to the llm_backends-backed runner
# wrappers (BACKEND_RUNNERS); the facade itself adds no new effect surface —
# stderr-bound diagnostics are *collected* on the result/exception and printed
# by the CLI layer, never by the facade.


@dataclass(frozen=True)
class ReviewRequest:
    """One review request for :func:`review_plan`.

    ``plan_text`` is the raw, pre-sanitization plan text; ``focus_hints`` is
    the raw focus-file text (or ``None``). ``backend`` forces one backend, or
    a comma-separated candidate list tried in order with first success winning
    (a single name keeps the strict one-backend-only contract; a list skips an
    entry that is not installed with a notice); ``None`` means priority-order
    fallback over all installed backends. Direct callers get the same
    comma-split validation as the CLI — the same helper runs inside
    :func:`review_plan`, so both entrances share one contract.

    ``rotation_history`` (backends that served this run's earlier rounds,
    oldest first) turns on slot rotation for priority-order selection:
    candidates are reordered by :func:`slot_rotation_order`, and so is each
    candidate's own attempt list. ``None`` means no rotation; it is ignored
    when ``backend`` is set and is an error together with ``model_index`` (an
    index pins the selection). ``rotation_failed`` is the demotion history used
    beside it, and is ignored without it. ``rotation_served_slots`` and
    ``rotation_failed_slots`` are the ``(backend, model)`` histories the slot
    ordering orders by, exactly as the run state holds them: a pre-slot state
    file loads with both empty, so its first new round starts at the top of the
    priority order before any slot history exists.

    ``author_model`` is the *author's* own model id — the model the session
    asking for this review is running as. Its resolved family is excluded from
    selection (see :func:`_drop_author_family`), so no candidate of that family
    can serve as the reviewer. ``None`` excludes nothing.
    """

    plan_text: str
    focus_hints: str | None = None
    backend: str | None = None
    model_index: int | None = None
    text_only: bool = False
    target_dir: Path | None = None
    diff: bool = False
    exclude_backends: tuple[str, ...] = ()
    images: tuple[str, ...] = ()
    spec_text: str | None = None
    rotation_history: tuple[str, ...] | None = None
    rotation_failed: tuple[str, ...] = ()
    rotation_served_slots: tuple[tuple[str, str | None], ...] = ()
    rotation_failed_slots: tuple[tuple[str, str | None], ...] = ()
    author_model: str | None = None


@dataclass(frozen=True)
class ReviewResult:
    """A successful critique: the backend used, its response, and diagnostics.

    ``bytes_saved`` counts UTF-8 bytes removed from the plan by
    :func:`sanitize_plan_text` (focus-file truncation is not counted).
    ``notices`` holds the stderr-bound diagnostic lines in emission order;
    the CLI layer prints them, the facade never does. ``backend`` is the bare
    name of the backend that served (what rotation history records);
    :func:`review_plan` always sets it. ``served_slot`` is the ``(backend,
    model)`` pair that served, which slot rotation records; ``model`` is
    ``None`` when the backend ran on its own default. ``failed_backends`` names
    the candidates this round dispatched and moved past, in pass-over order,
    and ``failed_slots`` the individual pool models that failed or were
    skipped (a payload-size rule-out demotes neither).
    """

    backend_label: str
    response_text: str
    bytes_saved: int
    notices: tuple[str, ...] = ()
    backend: str | None = None
    failed_backends: tuple[str, ...] = ()
    served_slot: tuple[str, str | None] | None = None
    failed_slots: tuple[tuple[str, str | None], ...] = ()


class ReviewOutcome(StrEnum):
    """Failure states behind this script's footer lines across its subcommands.

    Only the states in :data:`FALLBACK_OUTCOMES` let a caller with its own
    fallback reviewer use it. Every member needs a recovery step in
    :data:`_OUTCOME_ADVICE`; a failure nobody classified is ``UNCLASSIFIED``,
    which never permits a fallback.
    """

    ELIGIBLE_EXHAUSTED = "eligible-exhausted"
    NO_BACKEND = "no-backend"
    TOOL_DENIED = "tool-denied"
    TIMEOUT = "timeout"
    TIMEOUT_CEILING = "timeout-ceiling"
    NOTES_MISSING = "notes-missing"
    PANEL_FAILED = "panel-failed"
    PANEL_NO_BACKEND = "panel-no-backend"
    INVALID_REQUEST = "invalid-request"
    EMPTY_DIFF = "empty-diff"
    GIT_FAILED = "git-failed"
    CONFIG_ERROR = "config-error"
    RUN_STATE = "run-state"
    ROUND_CAP = "round-cap"
    OUTPUT_LOCKED = "output-locked"
    PAYLOAD_SIZE = "payload-size"
    QUOTA_COOLDOWN = "quota-cooldown"
    QUARANTINED = "quarantined"
    ISOLATION = "isolation"
    NO_SANDBOX = "no-sandbox"
    IMAGE_CAPABILITY = "image-capability"
    AUTHOR_FAMILY = "author-family"
    EXCLUDED = "excluded"
    INTERRUPTED = "interrupted"
    UNCLASSIFIED = "unclassified"


FALLBACK_OUTCOMES = frozenset(
    {
        ReviewOutcome.ELIGIBLE_EXHAUSTED,
        ReviewOutcome.NO_BACKEND,
        ReviewOutcome.NO_SANDBOX,
    }
)

_FALLBACK_ADVICE = (
    "review-diff may use its same-model fallback now; any other caller follows "
    "its own steps for a failed review"
)
_OUTCOME_ADVICE: dict[ReviewOutcome | failure_contract.SharedState, str] = {
    ReviewOutcome.ELIGIBLE_EXHAUSTED: _FALLBACK_ADVICE,
    ReviewOutcome.NO_BACKEND: _FALLBACK_ADVICE,
    ReviewOutcome.TOOL_DENIED: (
        "rerun once with --text-only and tell the user the critique could not "
        "read the code; never loosen the backend's permissions"
    ),
    ReviewOutcome.TIMEOUT: "raise the timeout limit named above and retry once",
    ReviewOutcome.TIMEOUT_CEILING: "narrow or split the plan and retry once",
    ReviewOutcome.NOTES_MISSING: (
        "report which path is missing above; ask the user before writing a "
        "missing artifact or notes file, then rerun"
    ),
    ReviewOutcome.PANEL_FAILED: (
        "report that the panel produced no result; run probe to check "
        "per-model health before retrying, and never loosen permissions"
    ),
    ReviewOutcome.PANEL_NO_BACKEND: (
        "install an eligible backend (run detect to see what is present) or "
        "name installed ones with --backends, then rerun"
    ),
    ReviewOutcome.INVALID_REQUEST: "correct the argument named above and rerun",
    ReviewOutcome.EMPTY_DIFF: "stage the intended changes, or widen --diff-path, "
    "and rerun",
    ReviewOutcome.GIT_FAILED: "point --dir at the git worktree under review and rerun",
    ReviewOutcome.CONFIG_ERROR: "correct the setting named above and rerun",
    ReviewOutcome.RUN_STATE: "repair the run-counter directory as described above "
    "and rerun",
    ReviewOutcome.ROUND_CAP: "stop reviewing this run and report the last critique",
    ReviewOutcome.OUTPUT_LOCKED: (
        "rerun with its output in its own file (mktemp); for a panel, pass a "
        "fresh --transcript path"
    ),
    ReviewOutcome.PAYLOAD_SIZE: "split the input and rerun each part: --diff-path "
    "groups for a diff, a trimmed plan otherwise",
    ReviewOutcome.QUOTA_COOLDOWN: "report that the run produced no result; do not "
    "wait, the user can rerun once the cooldown expires",
    ReviewOutcome.QUARANTINED: "rerun in a fresh process; the quarantine does not "
    "outlive this one",
    ReviewOutcome.ISOLATION: (
        "fix the backend isolation problem (run detect for the reason, with "
        "--mode grounded for a grounded run), or on a plan critique retry with "
        "--text-only, or report that the run produced no result; never loosen "
        "the backend's permissions"
    ),
    ReviewOutcome.NO_SANDBOX: (
        "this machine has no working sandbox for a grounded diff review; "
        "review-diff may use its same-model fallback now"
    ),
    ReviewOutcome.IMAGE_CAPABILITY: "install or name a backend that accepts images",
    ReviewOutcome.AUTHOR_FAMILY: "ask the user to configure a model of another "
    "family, or report that the run produced no result",
    ReviewOutcome.EXCLUDED: "drop an --exclude-backend and rerun",
    ReviewOutcome.INTERRUPTED: "rerun if the interruption was not deliberate",
    ReviewOutcome.UNCLASSIFIED: "report the error above; no result was produced",
    failure_contract.SharedState.USAGE: (
        "run it with --help, correct the arguments, then rerun"
    ),
}


class ReviewError(Exception):
    """Facade-level failure: configuration or request shape, not a backend.

    Deliberately *not* an ``llm_backends.BackendError`` subclass — a caller
    handling ``BackendError`` must never mistake a config error for a backend
    outage. Raised before any backend runs. ``outcome`` classifies it for the
    CLI; each subclass sets its own default.
    """

    outcome = ReviewOutcome.CONFIG_ERROR

    def __init__(self, message: str, *, outcome: ReviewOutcome | None = None) -> None:
        super().__init__(message)
        if outcome is not None:
            self.outcome = outcome


class NoBackendAvailableError(ReviewError):
    """No reviewer of a non-author family is available.

    All causes exit 1 before any runner runs, and ``outcome`` tells them apart:
    no backend is installed/on PATH and none was forced; ``--exclude-backend``
    dropped every installed one; none accepts images; none meets the review
    mode's isolation contract; a grounded ``--diff`` review whose only dropped
    candidates lack a working OS sandbox (``NO_SANDBOX``); or ``--author-model``
    excluded every candidate because each one's model resolves to the author's
    family. Only :data:`FALLBACK_OUTCOMES` permit a fallback; a raise that names
    no outcome is ``UNCLASSIFIED``.
    """

    outcome = ReviewOutcome.UNCLASSIFIED


class UnknownBackendError(ReviewError):
    """The forced ``--backend`` is not present on PATH."""

    outcome = ReviewOutcome.NO_BACKEND


class ModelIndexConfigError(ReviewError):
    """``--model-index`` names a pool that is unset/empty or an out-of-range
    index. Raised on the first offending candidate, before any runner runs, so
    automatic selection never silently skips to another backend.
    """


class ImageInputError(ReviewError):
    """An image request failed validation (bad path, count, size, or format).

    Wraps an ``llm_backends.ImageValidationError``; raised from
    :func:`review_plan` before any backend runs.
    """

    outcome = ReviewOutcome.INVALID_REQUEST


class ImageSupportError(ReviewError):
    """A forced backend cannot accept image input (no headless image flag)."""

    outcome = ReviewOutcome.IMAGE_CAPABILITY


_UNSET = object()
"""Sentinel for :func:`backend_label`'s ``model`` parameter: "re-resolve"
versus an explicit captured model (``None`` means "resolved to nothing").
"""

_OPENCODE_MODEL_ACCESS_DISABLED_MARKER = "Model access is disabled"
"""Error-text fragment the opencode-go gateway emits for a pooled model id
its access policy refuses outright (observed 2026-09-23 on
``opencode-go/deepseek-v4-flash`` during a spec critique). A pool entry that fails this way can never succeed within the
process, so it is a skip-to-next-model condition, not a round-failing one —
see :func:`_pool_skip_condition`. opencode only: other backends' error
texts are not matched against this fragment (pi shares the gateway but its
error surface is unverified — extend deliberately, with evidence).
"""


def _pool_skip_condition(backend: str, exc: BaseException) -> bool:
    """True when ``exc`` should skip to the next pool model, not fail the round.

    The two conditions, observed in a 2026-09-23 spec critique (2 of 3 pool
    entries dead): a tool-call-instead-of-text reply —
    :class:`llm_backends.BackendToolUseError` covers both a real ``tool_use``
    event (:func:`llm_backends._raise_on_tool_use`) and tool-call markup
    leaking through as text (:func:`llm_backends._raise_on_emitted_tool_call`)
    — and, opencode only, the gateway's access-disabled rejection
    (:data:`_OPENCODE_MODEL_ACCESS_DISABLED_MARKER`). A generic
    :class:`llm_backends.BackendError` that merely contains the fragment in
    its text counts: the fragment's presence is the classification, whether
    it arrived via stderr or an error event.

    Only meaningful for pool-derived attempts (``model_index is not None`` in
    ``review_plan``'s loop); a single-model override ignores it by contract.
    """
    if isinstance(exc, llm_backends.BackendToolUseError):
        return True
    return backend == "opencode" and _OPENCODE_MODEL_ACCESS_DISABLED_MARKER in (
        llm_backends.classification_text(exc)
    )


def _log_quota_cooldown_skip(
    backend: str,
    model: str | None,
    prompt_bytes: int,
    *,
    mode: str,
) -> None:
    """Record one pre-dispatch skip for a quota-cooled backend."""
    try:
        llm_backends._log_backend_call(
            backend,
            model,
            "skipped",
            0.0,
            prompt_bytes,
            fallback_reason="quota_cooldown",
            mode=mode,
            timeout_seconds=None,
            error_kind=None,
        )
    except Exception as exc_log:  # noqa: BLE001 — telemetry never raises
        print(
            failure_contract.redact_markers(
                f"[adversarial_review] quota cooldown skip logging failed: {exc_log}",
                "adversarial_review",
            ),
            file=sys.stderr,
        )


def _log_pool_skip(
    backend: str,
    model: str | None,
    exc: BaseException,
    prompt_bytes: int,
    *,
    mode: str,
) -> None:
    """Record one skip-to-next-model decision in backend-call telemetry.

    Best-effort, like :func:`llm_backends._log_backend_call` (which never
    raises): the failed attempt's own ``error`` record already exists — logged
    by the runner's ``_track_backend_call`` — so this writes the *decision*
    record (``outcome="skipped"``) naming the pair, then parks
    ``fallback_reason="pool_skip"`` so the surviving attempt's record shows
    why it follows a skip. The parked value is reset when a candidate's
    attempts end without another call, so it can never leak into an
    unrelated later chain.

    ``mode`` and the budget are the failed attempt's own:
    ``llm_backends._last_attempt_timeout`` is what that attempt's
    ``_track_backend_call`` captured, so this record cannot disagree with the
    attempt it follows.
    """
    try:
        llm_backends._log_backend_call(
            backend,
            model,
            "skipped",
            0.0,
            prompt_bytes,
            error_snippet=str(exc),
            mode=mode,
            timeout_seconds=llm_backends._last_attempt_timeout,
        )
        llm_backends._pending_fallback_reason = "pool_skip"
    except Exception as exc_log:  # noqa: BLE001 — telemetry must never raise
        print(
            failure_contract.redact_markers(
                f"[adversarial_review] skip logging failed: {exc_log}",
                "adversarial_review",
            ),
            file=sys.stderr,
        )


class AllBackendsFailedError(BackendError):
    """Every candidate backend was tried and failed (or was size-ruled-out).

    Subclasses :class:`llm_backends.BackendError` deliberately: an exhausted
    review *is* a backend failure from the caller's perspective, and the
    facade's contract is that backend failures escape as ``BackendError``
    subclasses — never converted to ``SystemExit`` below the CLI. The caught
    per-candidate exceptions are preserved unmodified on ``errors`` (same
    order as ``failures``); ``failures``/``notices`` are the immutable string
    copies.
    """

    def __init__(
        self,
        message: str,
        *,
        failures: tuple[str, ...] = (),
        errors: tuple[BackendError, ...] = (),
        size_rule_out: bool = False,
        prompt_bytes: int = 0,
        notices: tuple[str, ...] = (),
        failed_backends: tuple[str, ...] = (),
        failed_slots: tuple[tuple[str, str | None], ...] = (),
        outcome: ReviewOutcome = ReviewOutcome.UNCLASSIFIED,
    ) -> None:
        super().__init__(message)
        self.outcome = outcome
        self.failures = tuple(failures)
        self.errors = tuple(errors)
        self.size_rule_out = size_rule_out
        self.prompt_bytes = prompt_bytes
        self.notices = tuple(notices)
        self.failed_backends = tuple(failed_backends)
        self.failed_slots = tuple(failed_slots)


_MAX_BACKEND_TIMEOUT_SECONDS = 600  # hard ceiling on every timeout, default or
# overridden -- sized above opencode's measured real-plan latency (200-270s,
# see _OPENCODE_TIMEOUT_SECONDS) so the override var has real headroom.

# opencode's per-backend timeout FLOOR (2026-09-07): its real-plan critique
# latency measured 200-270s per call regardless of payload size (6KB -> 269s,
# 12KB -> 206s, both exit 0, in that day's critique runs), so the flat 120s default timed out on essentially
# every real plan and the failure read as a backend outage. A floor, not a
# default: a lower global timeout must not drop opencode below what it
# physically needs. pi's floor is _PI_TIMEOUT_SECONDS below (measured
# 2026-12-08); agy/copilot's grounded floor is
# _GROUNDED_TIMEOUT_SECONDS below (measured 2026-10-08).
_OPENCODE_TIMEOUT_SECONDS = 450  # ~1.7x the measured 200-270s mean; absorbs
# pool variance. A floor, not a hard default: an explicit per-backend
# override still wins, and a higher explicit global default applies.

# codex's adversarial-review success-latency FLOOR: at DEFAULT_CODEX_EFFORT,
# two live grounded reviews of 16-18 KB prompts took 114s and 270s (2026-12-16),
# so this is the hard ceiling, as for pi. (The earlier 180s floor was measured at
# the model's default low effort.) Same floor-not-default contract as
# _OPENCODE_TIMEOUT_SECONDS: an explicit override wins.
_CODEX_TIMEOUT_SECONDS = 600

# pi's adversarial-review timeout FLOOR (2026-12-08): pi was the only review
# backend with no floor -- its calls resolved to the flat 120s global -- and
# all 8 recorded pool-review timeouts since 2026-11-24 died at 120.0-120.11s
# (deepseek-v4-pro 4, mimo-v2.6-pro 3, glm-5.3 1), while the same pool models
# completed real review prompts once given room: 136.91s text-only, 285.56s
# and 450.95s grounded (the 450.95s run under an explicit 600s override).
# Every-mode, because the evidence is: text-only real-prompt reviews also
# exceed 120s. Provisional: n=3 completions, mimo/glm untested above 120s,
# hangs not ruled out (the 120s censoring hides them). Floor equals ceiling,
# same as grounded agy/copilot -- the only measured-working budget for this
# class. Same floor-not-default contract: an explicit override wins, a higher
# global applies, everything clamps to 600.
_PI_TIMEOUT_SECONDS = _MAX_BACKEND_TIMEOUT_SECONDS


# grounded-mode timeout FLOOR for agy/copilot (2026-10-08): a grounded review
# of a 57k spec timed out on both backends at the flat 120s default and only
# succeeded with the per-backend override at 600. Grounded reviews read the
# codebase, so their latency is dominated by that read + thinking, not by plan
# size (opencode's own comment above documents 200-270s regardless of payload
# size) -- a flat floor is the right model, not size-scaling. The floor equals
# the hard ceiling, the only measured-working value, so grounded agy/copilot
# default to the max allowed budget. Same floor-not-default contract as the
# opencode/codex floors: an explicit override wins, and a higher global still
# applies. pi is deliberately excluded from this grounded-only floor: it now
# carries its own every-mode floor (_PI_TIMEOUT_SECONDS, measured 2026-12-08),
# which covers its grounded reviews too.
_GROUNDED_TIMEOUT_SECONDS = _MAX_BACKEND_TIMEOUT_SECONDS  # 600


def _parse_positive_int(value: str, default: int) -> int:
    """Parse ``value`` as a positive int, clamped to the max, or fall back to ``default``.

    Blank (after stripping whitespace), non-integer, zero, and negative
    values all fall back to ``default``, itself clamped to the max --
    callers must not rely on an un-clamped ``default`` bypassing the
    ceiling. A parsed value above :data:`_MAX_BACKEND_TIMEOUT_SECONDS` is
    clamped down to it, not treated as invalid -- a large override is
    honored, capped. A leading ``+`` (e.g. ``"+120"``) is accepted, matching
    Python's own ``int()`` semantics for a positive-int string -- not
    special-cased to reject.
    """
    value = value.strip()
    if not value:
        return min(default, _MAX_BACKEND_TIMEOUT_SECONDS)
    try:
        parsed = int(value)
    except ValueError:
        return min(default, _MAX_BACKEND_TIMEOUT_SECONDS)
    if parsed <= 0:
        return min(default, _MAX_BACKEND_TIMEOUT_SECONDS)
    return min(parsed, _MAX_BACKEND_TIMEOUT_SECONDS)


def _env(var: str, env: Mapping[str, str] | None = None) -> str | None:
    """Read ``var`` from ``env`` (tests) or ``os.environ``, or ``None``.

    rename-transition: remove after the clean-break renames. Goes through
    :func:`rename_transition.env`, so a retired ``SECOND_OPINION_*`` name is
    still read, with a one-line deprecation warning, when the new name is
    absent. A present new name wins even when blank.
    """
    return rename_transition.env(var, environ=env)


def _global_timeout(env: Mapping[str, str] | None = None) -> int:
    """The global per-backend timeout: ADVERSARIAL_REVIEW_TIMEOUT_SECONDS, else 120."""
    return _parse_positive_int(
        _env("ADVERSARIAL_REVIEW_TIMEOUT_SECONDS", env) or "", 120
    )


BACKEND_TIMEOUT_SECONDS = _global_timeout()


def _resolve_timeout(env_var: str, default: int | None = None) -> int:
    """Return ``env_var``'s value as a per-backend timeout override.

    Falls back to ``default`` (``default=None`` means
    :data:`BACKEND_TIMEOUT_SECONDS`) if ``env_var`` is unset, blank,
    non-integer, zero, or negative. Callers pass an explicit ``default``
    when their backend needs more than the global baseline (opencode's,
    codex's, and pi's measured-latency floors, or agy/copilot's grounded
    floor). Read
    fresh from the environment on every call
    (unlike the module-latched global) -- matches how
    :func:`_resolve_pooled_model`'s single-override env var is already read
    fresh per call, not latched.
    """
    return _parse_positive_int(
        _env(env_var) or "",
        BACKEND_TIMEOUT_SECONDS if default is None else default,
    )


def _default_timeout_for(backend: str, mode: str | None) -> int:
    """Return the fallback (no-env-override) timeout for ``backend`` in ``mode``.

    ``mode=None`` means text-only (e.g. a runner called directly, not through
    :func:`review_plan`). codex and pi keep their measured-latency floors
    (pi's in every mode); opencode keeps 450 in text-only and raises to 600
    only in ``grounded`` mode, while agy/copilot get the 600 grounded floor
    over the flat global default.
    """
    if backend == "opencode":
        floor = (
            _GROUNDED_TIMEOUT_SECONDS
            if mode == "grounded"
            else _OPENCODE_TIMEOUT_SECONDS
        )
        return max(BACKEND_TIMEOUT_SECONDS, floor)
    if backend == "codex":
        return max(BACKEND_TIMEOUT_SECONDS, _CODEX_TIMEOUT_SECONDS)
    if backend == "pi":
        return max(BACKEND_TIMEOUT_SECONDS, _PI_TIMEOUT_SECONDS)
    if backend in ("agy", "copilot") and mode == "grounded":
        return max(BACKEND_TIMEOUT_SECONDS, _GROUNDED_TIMEOUT_SECONDS)
    return BACKEND_TIMEOUT_SECONDS


# backend -> (pool env var, single-override env var). The single source of
# truth for pool resolution, the validator's error variable names, and test
# cleanup. agy joins opencode/pi/copilot under the same indexed-pool contract;
# its single override is ADVERSARIAL_REVIEW_AGY_MODEL and its pool is
# ADVERSARIAL_REVIEW_AGY_MODEL_POOL.
_POOL_ENV_VARS = {
    "codex": ("ADVERSARIAL_REVIEW_CODEX_MODEL_POOL", "ADVERSARIAL_REVIEW_CODEX_MODEL"),
    "agy": ("ADVERSARIAL_REVIEW_AGY_MODEL_POOL", "ADVERSARIAL_REVIEW_AGY_MODEL"),
    "pi": ("ADVERSARIAL_REVIEW_PI_MODEL_POOL", "ADVERSARIAL_REVIEW_PI_MODEL"),
    "opencode": (
        "ADVERSARIAL_REVIEW_OPENCODE_MODEL_POOL",
        "ADVERSARIAL_REVIEW_OPENCODE_MODEL",
    ),
    "copilot": (
        "ADVERSARIAL_REVIEW_COPILOT_MODEL_POOL",
        "ADVERSARIAL_REVIEW_COPILOT_MODEL",
    ),
}


def _env_stripped(var: str, env: Mapping[str, str] | None = None) -> str:
    """Return ``var``'s value stripped of whitespace, or ``""`` if unset/blank.

    Reads from ``env`` when given (a plain dict in tests) and ``os.environ``
    otherwise, so the pool parser and this helper stay pure and testable
    without host variables leaking in.
    """
    return (_env(var, env) or "").strip()


def _parse_pool(var: str, env: Mapping[str, str] | None = None) -> list[str]:
    """Split ``var``'s comma-separated value into stripped, non-empty entries.

    Reads from ``env`` when given (a plain dict in tests) and ``os.environ``
    otherwise; unset/blank/comma-only values yield ``[]``.
    """
    raw = _env(var, env) or ""
    return [m.strip() for m in raw.split(",") if m.strip()]


def _resolve_pooled_model(
    pool_env_var: str,
    single_env_var: str,
    model_index: int | None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Pick a model for one backend call (opencode/pi/copilot).

    Pure function, no side effects. An explicit ``model_index`` selects the
    matching ``pool_env_var`` entry for that call — even when
    ``single_env_var`` is also set (the non-interactive way to choose the pool
    over a single-model override); :func:`_validate_model_index` has already
    rejected an out-of-range or missing-pool index before this is reached, so
    the bounds guard is only a defensive no-op here. With no ``model_index``,
    ``single_env_var`` wins if set (whitespace-only counts as unset), else the
    pool's first entry, else ``None`` (the "let the backend pick" default).

    Reads from ``env`` when given (tests) and ``os.environ`` otherwise. agy
    uses :func:`_resolve_agy_model` instead, which preserves its pre-pool
    no-index default.
    """
    pool = _parse_pool(pool_env_var, env)
    if model_index is not None:
        if pool and 0 <= model_index < len(pool):
            return pool[model_index]
        return None
    single = _env_stripped(single_env_var, env)
    if single:
        return single
    if pool:
        return pool[0]
    return None


# Realistic example pool values for the absent-config notice, per backend.
# Illustrative, not prescriptive: the notice shows what a pool line looks
# like, it doesn't recommend specific ids.
_EXAMPLE_POOL_VALUES = {
    "codex": "gpt-5.6-luna,o3",
    "agy": "gemini-4-hydrogen-high,gemini-4-argon-high",
    "pi": "opencode-go/glm-5.2,opencode-go/glm-5.3-flash",
    "opencode": "opencode-go/glm-5.2,opencode-go/glm-5.3-flash",
    "copilot": "claude-sonnet-4.5,gpt-5",
}


def _absent_pool_config(backend: str, env: Mapping[str, str] | None = None) -> bool:
    """Return True when ``backend`` would fall back to its default model.

    True exactly when neither the backend's pool var nor its single-override
    var is set (whitespace-only counts as unset) — the "no config at all"
    state the absent-config notice announces. A backend outside
    :data:`_POOL_ENV_VARS` is never "absent-configured". Pure: reads ``env``
    when given (a plain dict in tests) and ``os.environ`` otherwise.
    """
    if backend not in _POOL_ENV_VARS:
        return False
    pool_var, single_var = _POOL_ENV_VARS[backend]
    return not _env_stripped(single_var, env) and not _parse_pool(pool_var, env)


def _default_fallback_notice(backend: str) -> str:
    """Build the one-line absent-config announcement for ``backend``.

    Names the absent pool var, where to set it (shell env — a shell rc file
    or a sourced secrets file), and a realistic example line, so an
    unconfigured machine says so instead of silently using the backend's
    default model. The copilot variant also states the tier requirement:
    copilot's ``--model`` flag needs a Pro or Enterprise plan, and a free-
    tier rejection reads like a wrong model id (see
    ``llm_backends.BackendModelPolicyError``).
    """
    pool_var, single_var = _POOL_ENV_VARS[backend]
    example = _EXAMPLE_POOL_VALUES.get(backend, "model-a,model-b")
    msg = (
        f"[adversarial_review] {backend}: no model pool configured ({pool_var} and "
        f"{single_var} both unset) — falling back to the backend's default "
        f"model. Set {pool_var} in your shell environment (e.g. ~/.zshrc or a "
        f"sourced secrets file such as ~/.secrets); example: "
        f'export {pool_var}="{example}"'
    )
    if backend == "copilot":
        msg += (
            " Note: copilot's --model flag requires a GitHub Copilot Pro or "
            "Enterprise plan — on a free tier, every pooled id is rejected as "
            "an entitlement failure."
        )
    return msg


def _validate_model_index(
    backend: str, model_index: int | None, env: Mapping[str, str] | None = None
) -> str | None:
    """Return a config-error message for ``backend``'s ``model_index``, else ``None``.

    Pure: reads ``env`` (a plain dict in tests) or ``os.environ`` and never
    prints or exits — the caller ``die``s on a non-``None`` return. An
    out-of-range or missing-pool index is a configuration error, not a
    fallback trigger: it must be caught before the runner so an automatic
    selection does not silently skip to another backend.

    Empty-pool is checked before the range, so a missing pool never produces a
    ``0--1`` valid-range error. No ``model_index`` (``None``) is always valid.
    """
    if model_index is None:
        return None
    if backend not in _POOL_ENV_VARS:
        return None
    pool_var, _ = _POOL_ENV_VARS[backend]
    pool = _parse_pool(pool_var, env)
    if not pool:
        return (
            f"--model-index {model_index} requires {pool_var} for backend "
            f"{backend}; set it for pool rotation, use --backend "
            f"<configured-backend> to bypass priority, or omit --model-index"
        )
    if not (0 <= model_index < len(pool)):
        return (
            f"--model-index {model_index} out of range for {pool_var}; pool "
            f"has {len(pool)} entries (valid indexes: 0-{len(pool) - 1})"
        )
    return None


def _resolve_agy_model(model_index: int | None) -> str:
    """Pick the agy model for one call.

    No ``model_index``: ``ADVERSARIAL_REVIEW_AGY_MODEL`` if set, else
    :data:`DEFAULT_AGY_MODEL` — preserves the pre-pool default even when an agy
    pool is configured (an indexed pool rotation is opt-in per call). With
    ``model_index``: the entry at that index from
    ``ADVERSARIAL_REVIEW_AGY_MODEL_POOL``; :func:`_validate_model_index` has already
    died on a missing-pool or out-of-range index, so the guard here is only
    reached if validation is bypassed. Falls back to the single override or
    default when no pool is configured.
    """
    single = _env_stripped("ADVERSARIAL_REVIEW_AGY_MODEL")
    if model_index is None:
        return single or DEFAULT_AGY_MODEL
    pool = _parse_pool("ADVERSARIAL_REVIEW_AGY_MODEL_POOL")
    if pool:
        idx = model_index if 0 <= model_index < len(pool) else 0
        return pool[idx]
    return single or DEFAULT_AGY_MODEL


def _split_backend_list(raw: str) -> list[str]:
    """Split a comma-separated ``--backend`` value into deduped, checked names.

    Split on ``,``, strip whitespace, reject a value with no names at all
    (empty/comma-only) and unknown names with a clean ``ValueError`` —
    argparse wraps this as an ``ArgumentTypeError`` for the CLI, and
    :func:`review_plan` lets the same error surface directly for direct
    ``ReviewRequest`` callers, so both entrances share one contract.
    Duplicates are removed preserving first-seen order (``a,a`` runs once,
    as a one-entry list-mode run).
    """
    names = [m.strip() for m in raw.split(",") if m.strip()]
    if not names:
        raise ValueError(
            f"no backend name in --backend value {raw!r} "
            f"(comma-separated list allowed: e.g. 'opencode,agy')"
        )
    unknown = sorted(set(names) - set(BACKEND_PRIORITY))
    if unknown:
        raise ValueError(
            f"unknown backend(s) in --backend: {', '.join(unknown)} "
            f"(valid: {', '.join(BACKEND_PRIORITY)})"
        )
    return list(dict.fromkeys(names))


def _backend_list_arg(value: str) -> list[str]:
    """argparse ``type=`` for ``--backend``: wrap :func:`_split_backend_list`."""
    try:
        return _split_backend_list(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


_UNFIT_MODELS: set[tuple[str, str]] = set()
"""(backend, model) pairs whose adversarial run answered with a tool-use
transcript instead of a critique, or whose model access is disabled — the
two skip-to-next-model conditions (:func:`_pool_skip_condition`).

Process-lifetime: a fresh process starts clean, and nothing here is persisted
to disk — a later CLI invocation (the adversarial-review skill's separate calls)
can select a model quarantined by an earlier one, deliberately. A quarantined
pair is skipped by pool rotation within the process (see
:func:`_attempts_for`), so a model that answers the critique prompt by driving
an agent's tools — or one the gateway refuses outright — is not re-selected
request after request.
"""


PROBE_PROMPT = """\
Health probe. Reply with exactly the single word: ok
Plain prose only — never emit tool-call markup (XML or JSON tool blocks).
"""
"""The trivial probe request: one cheap text-only round trip per pool model.
Cheap means a one-line prompt with no codebase exploration — the point is
per-model availability (a dead gateway route answers with the access-disabled
error; a tool-hungry model answers with markup), not critique quality. Probed
through the same BACKEND_RUNNERS the review path uses, in text-only mode, so
stall detection, timeout floors, and telemetry behave identically.
"""


def _probe_attempts(
    backend: str, env: Mapping[str, str] | None = None
) -> tuple[str, str, list[tuple[int | None, str | None]]]:
    """The ``(config, pool_var, attempts)`` probe list for ``backend``.

    Unlike the review path's rotation, probe never skips or quarantines: it
    probes every entry independently, because its job is reporting per-model
    availability, not getting one critique through. A configured pool probes
    all of its entries (``config="pool"``, indexes attached); a single-model
    override probes that one model (``config="single"``); neither probes the
    backend's own default (``config="default"``, model ``None``). A pool
    takes precedence over a single override — the pool is what needs health
    checking. Note an unindexed review does the opposite (the override wins
    and the pool is never consulted), so with both set this probes models a
    rotated review would not use.

    Pure: reads ``env`` when given (a plain dict in tests) and ``os.environ``
    otherwise.
    """
    pool_var, single_var = _POOL_ENV_VARS[backend]
    pool = _parse_pool(pool_var, env)
    if pool:
        return "pool", pool_var, [(i, m) for i, m in enumerate(pool)]
    single = _env_stripped(single_var, env)
    if single:
        return "single", pool_var, [(None, single)]
    return "default", pool_var, [(None, None)]


def _resolved_model(backend: str, model_index: int | None) -> str | None:
    """Resolve the model one attempt would use — the same helpers the runner uses.

    One source of truth with the runner wrappers: ``agy`` through
    :func:`_resolve_agy_model`, everything else through
    :func:`_resolve_pooled_model` with that backend's pool/single vars — so an
    attempt list can never name a model the runner would not select.
    """
    if backend == "agy":
        return _resolve_agy_model(model_index)
    pool_var, single_var = _POOL_ENV_VARS[backend]
    return _resolve_pooled_model(pool_var, single_var, model_index)


def _attempts_for(
    backend: str, model_index: int | None
) -> list[tuple[int | None, str | None]]:
    """The ``(model_index, model)`` attempts for one backend candidate.

    Rotation applies only when the caller did not pin the model: a pool-backed
    candidate with no explicit ``--model-index`` and no single-model override
    tries every unquarantined pool entry in index order — a model whose run
    answered with a tool-use transcript was already quarantined by the attempt
    that hit it (:data:`_UNFIT_MODELS`). An explicit ``--model-index`` or a
    single-model override is pinned: exactly one attempt — the caller named
    the model, so there is no silent replacement. Resolved via the same
    helpers the runner uses (:func:`_resolved_model`), so the attempt list can
    never name a model the runner would not select.
    """
    if model_index is not None:
        return [(model_index, _resolved_model(backend, model_index))]
    pool_var, single_var = _POOL_ENV_VARS[backend]
    single = _env_stripped(single_var)
    pool = _parse_pool(pool_var)
    if not single and pool:
        return [(i, m) for i, m in enumerate(pool) if (backend, m) not in _UNFIT_MODELS]
    return [(None, _resolved_model(backend, None))]


def _pool_choice_notice(backend: str, model_index: int | None) -> str | None:
    """Build the --verbose notice about pool/index resolution for ``backend``, or ``None``.

    Pure. A manual/exploratory-CLI and --verbose-debugging convenience, not a
    safety net against a caller forgetting --model-index: callers only surface
    it under verbose mode, so a non-verbose automated caller never sees it.
    Automated multi-round callers no longer pass --model-index at all: they
    rotate across (backend, model) slots by run key (see
    :func:`slot_rotation_order`).
    """
    if backend not in _POOL_ENV_VARS:
        return None
    pool_var, single_var = _POOL_ENV_VARS[backend]
    if model_index is None and _env_stripped(single_var):
        return None
    pool = _parse_pool(pool_var)
    if not pool:
        return None
    index = model_index if model_index is not None else 0
    if not (0 <= index < len(pool)):
        return None
    chosen = pool[index]
    return f"[adversarial_review] {pool_var} -> {chosen} (index {index})"


CRITIQUE_PROMPT = """\
You are reviewing a plan written by another AI assistant.
Your job is to find problems, not to summarize or agree.

Respond in plain prose only: you have no tools, so never emit tool-call
markup (XML like <tool_calls>, JSON tool-call blocks, or fenced tool
invocations) — if you could not check something, say so in the critique.

Be specific and concrete:
- What could go wrong or is underspecified?
- What did the author miss or assume without justification?
- Where do you disagree, and why?
- Is there a simpler approach?
- Does the plan change the mechanism that causes the problem, or work around
  its symptom downstream?
- Does the plan read data another program (or this repo) produces? Is it the
  most structured source available; if this repo produces it, should the
  producer get a machine channel instead; and does the parse fail loudly
  when that format changes?

Keep critiques focused and concise: do not emit full replacement implementations,
long code listings, or boilerplate rewrites. Critique mechanisms, invariants,
interfaces, and failure modes directly in prose.
{focus_section}
{rejected_feedback_section}
If the plan is genuinely solid, say so briefly — but don't pad
agreement with praise. Skip preamble.

---
{plan_text}
"""

_GROUNDED_SANDBOX_NOTE = (
    "Your read-only tools may be sandboxed: files outside the reviewed "
    "directory, including a linked worktree's Git data (its .git file points "
    "into the main repository), may be hidden. If a missing outside file is in "
    "a hidden location, report it as unverified, not as a finding."
)

GROUNDED_CRITIQUE_PROMPT = """\
You are reviewing a plan written by another AI assistant.
Your job is to find problems, not to summarize or agree.

{sandbox_note}

You have read-only access to the codebase. Use your read/grep/find tools to inspect
cited files, verify method signatures, check existing patterns, and validate
assumptions against real code before rendering your critique. Base your critique
on actual facts found in the codebase. Never attempt to write or edit files.

Be specific and concrete:
- What could go wrong or is underspecified?
- What did the author miss or assume without justification?
- Where do you disagree, and why?
- Is there a simpler approach?
- Does the plan change the mechanism that causes the problem, or work around
  its symptom downstream?
- Does the plan read data another program (or this repo) produces? Is it the
  most structured source available; if this repo produces it, should the
  producer get a machine channel instead; and does the parse fail loudly
  when that format changes?

Keep critiques focused and concise: do not emit full replacement implementations,
long code listings, or boilerplate rewrites. Critique mechanisms, invariants,
interfaces, and failure modes directly in prose.
{focus_section}
{rejected_feedback_section}
If the plan is genuinely solid, say so briefly — but don't pad
agreement with praise. Skip preamble.

---
{plan_text}
"""

FOCUS_SECTION = """
The plan's author flagged these as this plan's specific risk points —
scrutinize them closely, but don't let them limit the rest of your review:
{hints}
"""

REJECTED_FEEDBACK_POLICY_SECTION = """
Already considered and rejected feedback:
The plan contains a "Rejected Feedback" section. Treat those points as already
considered and rejected. Do not re-raise them or recommend the rejected
approach again unless you can cite new evidence that materially changes the
author's stated reason for rejection.
"""

IMAGE_CRITIQUE_PROMPT = """\
You are an independent visual reviewer evaluating {count} attached image(s)
against a rubric written by another AI assistant.

Respond in plain prose only: you have no tools, so never emit tool-call
markup (XML like <tool_calls>, JSON tool-call blocks, or fenced tool
invocations) — if you could not check something, say so in the review.

Evaluate the attached images against the rubric below, concretely and
specifically:
- What is wrong, inconsistent, or below the rubric's bar?
- What did the rubric miss or assume without justification?
- Where do you disagree, and why?

Keep the review focused and concise. If the images genuinely satisfy the
rubric, say so briefly — don't pad agreement with praise. Skip preamble.
{focus_section}
{rejected_feedback_section}
---
{plan_text}
"""

DIFF_TOOLS_GROUNDED = (
    """You have read-only access to the codebase. Use your read/grep/find tools to read
the changed files in full, find callers of changed functions, and check the
tests, before you report a finding. Never attempt to write or edit files."""
    "\n" + _GROUNDED_SANDBOX_NOTE
)

DIFF_TOOLS_TEXT_ONLY = """Respond in plain prose only: you have no tools, so never emit tool-call
markup (XML like <tool_calls>, JSON tool-call blocks, or fenced tool
invocations) — judge from the diff alone and say when you could not check
something."""

DIFF_REVIEW_PROMPT = """You are reviewing a staged diff written by another AI assistant, before it is
committed. Your job is to find bugs, not to summarize or approve.

{tools_section}

Look for:
- correctness bugs: wrong logic, bad edge cases, broken error handling
- regressions: behavior that worked before this diff and now does not
- missed callers or sites the change should also have updated
- test gaps: changed behavior with no test that would catch it breaking
- weak tests: a test this diff adds that would still pass without the
  change (it asserts only silence or an unchanged file, or restates the
  code), that sleeps or asserts real elapsed time, or that asserts a whole
  prose message instead of structure or a stable token
- doc drift: docs, help text or comments the change makes wrong
- brittle sources: code that parses another program's human display text
  (screen or TUI output, colours, layout, log prose) or compiled internals,
  or this repo's own display output, when a machine interface the program
  actually offers, or one this repo could add to its own producer, would
  serve; or a last-resort parse of such text keyed on incidental wording or
  glyphs rather than structure; or that decides an expected, non-error
  outcome from error text; or that decides something from a format it
  does not control and silently returns empty when that format is not
  recognised. Matching error text on a failed call, to improve the message
  or try an alternative while the failure stays visible, is not a finding.

Report numbered findings. Each finding gives: file:line, what breaks, a
concrete failing scenario (input or state -> wrong result), and a severity
(high, medium, low). Do not report style, naming or formatting nits. Do not
emit replacement code listings.

After the findings, add a section headed "Simplifications:". It lists code
this diff adds that could be removed, or replaced by a smaller change,
without dropping any required behavior: stated contracts, invariants,
safety and data-integrity properties, or evidence checks, whether tested or
not. Look especially for code that only handles side effects of the diff's
own approach, and for a helper the diff adds that duplicates one the
codebase already has. Give file:line, what would replace it, and which contract or
invariant the code serves, if any. These are suggestions, not defects. If
there are none, write "Simplifications: none."
{spec_section}{focus_section}
If you find no defects, answer "No findings." on the first line, then give the Simplifications section. Skip preamble.

---
{plan_text}
"""

DIFF_SPEC_SECTION = """
Then add a section headed "Spec:". Check the diff against the spec below,
which says what this change was asked to do. Report numbered findings of
five kinds: a requirement that is missing or partial; behavior the diff
adds that the spec has not asked for; a requirement that looks implemented
but is implemented wrongly; a mechanism the spec's "Root cause" line names
that the diff leaves unchanged, adding a catch, retry, or special case
downstream of it instead; a parse of display text or compiled internals
without a 'Source' line justifying it, or lacking the safeguards that line
names. Quote the spec line each finding rests on, or,
for unrequested behavior, the diff hunk that adds it. Keep these
apart from the bug findings above, and do not rank one list against the
other. If the diff meets the spec, write "Spec: no findings."

Spec:
{spec}
"""

DIFF_FOCUS_SECTION = """
The change's author flagged these as its specific risk points — scrutinize
them closely, but don't let them limit the rest of your review:
{hints}
"""


def build_prompt(
    plan_text: str,
    focus_hints: str | None,
    *,
    grounded: bool = True,
    diff: bool = False,
    images: tuple[str, ...] = (),
    spec_text: str | None = None,
) -> str:
    """Build the critique prompt, optionally inserting plan-specific focus hints.

    Args:
        plan_text: The plan to review, or the staged diff when ``diff``.
        focus_hints: Bullet-point text naming risk areas specific to this
            plan, or ``None``/blank to omit the section entirely.
        grounded: When True (default), prompt models to inspect actual codebase
            files using read-only tools. When False, instructs models that no tools
            are available.
        diff: When True, use the bug-hunting diff-review prompt instead of the
            plan-critique prompt.
        images: When non-empty, use the image-review prompt (the images are
            attached out-of-band by the backend; ``plan_text`` is the rubric).
        spec_text: With ``diff``, the spec the change implements; adds a
            separate "Spec:" conformance section. ``None``/blank omits it.

    Returns:
        The fully-formatted critique prompt.
    """
    hints = focus_hints.strip() if focus_hints else ""
    if images:
        sanitized_plan_text, _bytes_saved = sanitize_plan_text(plan_text)
        focus_section = FOCUS_SECTION.format(hints=hints) if hints else ""
        return IMAGE_CRITIQUE_PROMPT.format(
            count=len(images),
            focus_section=focus_section,
            rejected_feedback_section=_rejected_feedback_policy_section(
                sanitized_plan_text
            ),
            plan_text=sanitized_plan_text,
        )
    if diff:
        return DIFF_REVIEW_PROMPT.format(
            tools_section=DIFF_TOOLS_GROUNDED if grounded else DIFF_TOOLS_TEXT_ONLY,
            spec_section=(
                DIFF_SPEC_SECTION.format(spec=spec_text.strip())
                if spec_text and spec_text.strip()
                else ""
            ),
            focus_section=DIFF_FOCUS_SECTION.format(hints=hints) if hints else "",
            plan_text=plan_text,
        )
    sanitized_plan_text, _bytes_saved = sanitize_plan_text(plan_text)
    focus_section = FOCUS_SECTION.format(hints=hints) if hints else ""
    tmpl = GROUNDED_CRITIQUE_PROMPT if grounded else CRITIQUE_PROMPT
    return tmpl.format(
        sandbox_note=_GROUNDED_SANDBOX_NOTE,
        plan_text=sanitized_plan_text,
        focus_section=focus_section,
        rejected_feedback_section=_rejected_feedback_policy_section(
            sanitized_plan_text
        ),
    )


def die(msg: str, *, outcome: ReviewOutcome = ReviewOutcome.UNCLASSIFIED) -> NoReturn:
    """Print an error to stderr, prefixed for this script, and exit with status 1.

    ``outcome`` is printed by :func:`failure_contract.run_command`, which wraps
    the CLI entry point for every subcommand except the internal
    ``panel-worker``.
    """
    print(
        failure_contract.redact_markers(
            f"[adversarial_review] {msg}", "adversarial_review"
        ),
        file=sys.stderr,
    )
    raise failure_contract.FailureExit(1, outcome)


def _parse_atx_heading(stripped: str) -> tuple[int, str] | None:
    """Parse an outside-fence ATX heading into (level, normalized title)."""
    if not stripped.startswith("#"):
        return None
    hash_count = len(stripped) - len(stripped.lstrip("#"))
    if hash_count < 1 or hash_count > 6:
        return None
    rest = stripped[hash_count:]
    if rest and not rest.startswith(" "):
        return None
    return hash_count, rest.strip().lower()


def _parse_fence(stripped: str) -> tuple[str, int] | None:
    """Parse an opening Markdown fence, requiring at least three characters."""
    if not stripped:
        return None
    char = stripped[0]
    if char not in ("`", "~"):
        return None
    run_length = len(stripped) - len(stripped.lstrip(char))
    if run_length < 3:
        return None
    if char == "`" and "`" in stripped[run_length:].strip():
        return None
    return char, run_length


def _iter_outside_fence_lines(
    plan_text: str,
) -> Iterator[tuple[str, tuple[int, str] | None]]:
    """Yield plan lines outside fenced code blocks with parsed ATX headings."""
    in_code_block = False
    fence_char = ""
    fence_length = 0
    for line in plan_text.splitlines(keepends=True):
        stripped = line.strip()
        if in_code_block:
            if stripped.startswith(fence_char):
                run_length = len(stripped) - len(stripped.lstrip(fence_char))
                if run_length >= fence_length and not stripped[run_length:].strip():
                    in_code_block = False
                    fence_char = ""
                    fence_length = 0
            yield line, None
            continue

        opening = _parse_fence(stripped)
        if opening is not None:
            fence_char, fence_length = opening
            in_code_block = True
            yield line, None
            continue

        yield line, _parse_atx_heading(stripped)


PROCESS_SCAFFOLDING_HEADERS: tuple[str, ...] = (
    "critique notes",
    "critique history",
    "review history",
    "round-by-round notes",
    "adversarial review notes",
)


def sanitize_plan_text(plan_text: str) -> tuple[str, int]:
    """Strip ephemeral review debris headers/sections from a plan.

    Uses a shared Markdown scanner respecting fenced code blocks and ATX heading
    levels. Whitelisted process headings such as ``## Critique History`` are
    omitted until the next heading of level <= L (or EOF). ``## Rejected
    Feedback`` remains in the plan for reviewer payloads.

    Returns:
        A tuple of ``(sanitized_text, bytes_saved)`` where bytes_saved is the
        difference in UTF-8 encoded byte count.
    """
    kept_lines: list[str] = []
    stripping_level: int | None = None
    for line, heading in _iter_outside_fence_lines(plan_text):
        if heading is not None:
            level, clean_title = heading
            if stripping_level is not None:
                if level <= stripping_level:
                    stripping_level = None
                else:
                    continue

            if any(
                clean_title == prefix
                or clean_title.startswith((f"{prefix}:", f"{prefix} —", f"{prefix} -"))
                for prefix in PROCESS_SCAFFOLDING_HEADERS
            ):
                stripping_level = level
                continue

        if stripping_level is None:
            kept_lines.append(line)

    sanitized = "".join(kept_lines)
    orig_bytes = len(plan_text.encode("utf-8"))
    sanitized_bytes = len(sanitized.encode("utf-8"))
    return sanitized, max(0, orig_bytes - sanitized_bytes)


def _rejected_feedback_policy_section(plan_text: str) -> str:
    """Return policy text when the delivered plan text contains rejected feedback."""
    for _line, heading in _iter_outside_fence_lines(plan_text):
        if heading is None:
            continue
        _level, clean_title = heading
        if clean_title == "rejected feedback" or clean_title.startswith(
            ("rejected feedback:", "rejected feedback —", "rejected feedback -")
        ):
            return REJECTED_FEEDBACK_POLICY_SECTION
    return ""


GENERATED_EXCLUDE = ":(exclude,attr:linguist-generated)"
_STAGED_NAME_FLAGS = ("--name-only", "--no-relative", "--no-renames", "-z")


def _staged_names(target_dir: Path, pathspecs: list[str]) -> list[str]:
    out = _git_diff_cached(target_dir, pathspecs, *_STAGED_NAME_FLAGS)
    return [name for name in out.split("\0") if name]


def read_staged_diff(target_dir: Path, pathspecs: list[str] | None = None) -> str:
    """Return the staged diff (``git diff --cached``) of the repo at ``target_dir``.

    ``pathspecs`` narrows it with ordinary git pathspecs (``':!*.md'`` excludes).
    Staged files left out — generated, ``no_egress``-protected, or
    caller-excluded — are named above; git failures, an empty diff, malformed
    ``no_egress`` and an all-protected scope exit 1.
    """
    specs = pathspecs or [":/"]  # the whole repository, from any subdirectory
    staged = _staged_names(target_dir, [":/"])  # first: a git failure dies here
    try:
        _, no_egress = llm_backends._target_no_egress(target_dir.resolve())
    except llm_backends.IsolationError as exc:
        die(f"--diff: {exc}", outcome=ReviewOutcome.CONFIG_ERROR)
    protected = {n for n in staged if worker_policy.glob_match(n, no_egress)}
    excludes = [f":(top,exclude,literal){n}" for n in sorted(protected)]
    # --no-relative keeps name lists whole-repo under diff.relative=true;
    # --no-renames keeps a staged rename's source visible as an omission.
    text = _git_diff_cached(
        target_dir, [*specs, GENERATED_EXCLUDE, *excludes], "--no-relative"
    )
    name_specs = [*specs, *excludes]
    if text.strip():
        name_specs.append(GENERATED_EXCLUDE)
    shown = set(_staged_names(target_dir, name_specs))
    if not text.strip() and shown:  # only generated files in scope: show them
        text = _git_diff_cached(target_dir, [*specs, *excludes], "--no-relative")
    if not text.strip():
        scoped = staged if specs == [":/"] else _staged_names(target_dir, specs)
        if scoped and set(scoped) <= protected:
            die(
                f"--diff: every staged file in scope is protected by no_egress in {target_dir}",
                outcome=ReviewOutcome.EMPTY_DIFF,
            )
        die(
            f"--diff: the staged diff is empty in {target_dir} — stage the changes first",
            outcome=ReviewOutcome.EMPTY_DIFF,
        )
    omitted = [name for name in staged if name not in shown]
    if omitted:
        names = "".join(f"#   {name}\n" for name in omitted)
        text = f"# Staged files not shown in this diff:\n{names}{text}"
    return text


def _git_diff_cached(target_dir: Path, pathspecs: list[str], *options: str) -> str:
    """Return ``git diff --cached`` output for ``pathspecs``; die when git fails."""
    proc = cli_common.run_git(
        ["diff", "--cached", "--no-color", *options, "--", *pathspecs],
        cwd=target_dir,
    )
    if proc is None:
        die(
            f"--diff: could not run git in {target_dir} (git could not be started "
            f"or timed out, or its output could not be decoded)",
            outcome=ReviewOutcome.GIT_FAILED,
        )
    if proc.returncode != 0:
        die(
            f"--diff: git diff --cached failed in {target_dir}: {proc.stderr.strip()}",
            outcome=ReviewOutcome.GIT_FAILED,
        )
    return proc.stdout


def resolve_plan_text(arg: str) -> str:
    """Resolve a CLI argument to plan text: a file's contents, or the arg itself.

    Args:
        arg: A filesystem path or inline plan text.

    Returns:
        The file's contents if ``arg`` names an existing file, otherwise
        ``arg`` unchanged (treated as inline text).
    """
    try:
        path = Path(arg).expanduser()
        if path.is_file():
            return path.read_text()
    except OSError:
        pass  # arg is inline text too long/invalid to be a filesystem path
    return arg


# --- round-cap enforcement ------------------------------------------------
#
# The adversarial-review skill documents a 3-round cap, but it lived only in the
# skill's prose — a worker that ignored the text looped 31 times on one spec
# (2026-09-24). The cap is now enforced here: every
# `review` increments a per-run counter and the (MAX_ROUNDS+1)-th call is
# refused. The counter key is the caller-supplied `--run-id` (the skill passes
# one per loop) or, when that is absent, the resolved absolute plan-file path —
# so a loop on the same plan file is caught even when `--run-id` is omitted.
# Inline-text reviews with no run-id have nothing stable to key on and stay
# unenforced.

MAX_ROUNDS = 3
_RUNS_DIR_NAME = "adversarial-review-runs"
# rename-transition: remove after the clean-break renames
_LEGACY_RUNS_DIR_NAME = "second-opinion-runs"
_RUN_TTL_SECONDS = 7 * 24 * 3600  # drop run counters older than a week
_PATH_KEY_TTL_SECONDS = (
    6 * 3600
)  # a plan-path key (--run-id omitted) is a fresh run after this long idle

_ROUND_CAP_MESSAGE = (
    f"adversarial-review round cap ({MAX_ROUNDS}) reached for this review run. "
    "The cap is enforced by adversarial_review.py, not just the skill text — stop "
    "and finalize: move the round-by-round notes out of the plan into a "
    "'<plan>-critique-notes.md' companion, record any unresolved points, and "
    "end the loop here. Do not call review again for this plan."
)


def _runs_dir() -> Path:
    """The per-run critique-counter directory, under the shared data dir.

    Created lock-free (like :func:`ensure_data_dir`): a critique run must not be
    refused while a migration holds the lock, so this never takes
    ``migration_lock`` — it only ever creates an already-owned directory.

    rename-transition: remove after the clean-break renames. The directory
    moved from ``second-opinion-runs/`` at install time, and code is live from
    ``git pull``, before the move. Exits 1 while the old directory exists, so
    a run never starts a second directory beside it (the install's move would
    then refuse). :func:`cmd_review` and :func:`cmd_panel` call this before
    any backend is dispatched; this check is the backstop. It exits rather
    than raising ``OSError``, which callers downgrade to a warning. The target
    is inspected first, so an install's rename landing between the two checks
    reads as already moved.
    """
    data_dir = _data_dir()
    new = data_dir / _RUNS_DIR_NAME
    old = data_dir / _LEGACY_RUNS_DIR_NAME
    try:
        new_kind = cli_common.entry_kind(new)
        old_kind = cli_common.entry_kind(old)
    except OSError as exc:
        die(f"could not inspect {data_dir}: {exc}", outcome=ReviewOutcome.RUN_STATE)
    if old_kind == "absent":
        if new_kind == "other":
            die(
                f"{new} exists but is not a directory; fix it by hand.",
                outcome=ReviewOutcome.RUN_STATE,
            )
        return new
    if new_kind != "absent":
        die(
            f"both {old} and {new} exist; merge or remove one by hand "
            "(install.sh will not move it).",
            outcome=ReviewOutcome.RUN_STATE,
        )
    if old_kind == "other":
        die(
            f"{old} is not a directory, so install.sh cannot move it to {new}; "
            "fix it by hand.",
            outcome=ReviewOutcome.RUN_STATE,
        )
    die(
        f"run counters are still at {old}; run install.sh to move them to {new}.",
        outcome=ReviewOutcome.RUN_STATE,
    )


def _ensure_runs_dir() -> Path:
    """Create the runs directory if missing; return it."""
    runs_dir = _runs_dir()
    if not runs_dir.is_dir():
        runs_dir.mkdir(parents=True, exist_ok=True)
    return runs_dir


def _compute_round_key(args: argparse.Namespace) -> str | None:
    """Return the counter key for one `review` call, or ``None`` if unkeyed.

    ``--run-id`` wins (the skill passes a stable id per loop). Without it, the
    resolved absolute plan-file path is used — a loop on the same plan file is
    caught even when ``--run-id`` is omitted. Inline-text reviews (the arg is
    not an existing file) with no ``--run-id`` have nothing stable to key on
    and return ``None`` (no enforcement for that case).
    """
    run_id = getattr(args, "run_id", None)
    if run_id:
        return "run:" + run_id
    plan = getattr(args, "plan", None)
    if plan:
        try:
            path = Path(plan).expanduser()
            is_file = path.is_file()
        except OSError:
            path = None
            is_file = False
        if path is not None and is_file:
            return "plan:" + str(path.resolve())
    return None


def round_count_for(state: dict[str, object]) -> int:
    """The number of reviews already recorded for a run's state dict."""
    return int(state.get("count", 0))


def would_exceed_cap(count: int) -> bool:
    """True when ``count`` already reaches the cap (the call must be refused).

    Compared ``>= MAX_ROUNDS`` *before* incrementing, so MAX_ROUNDS successful
    reviews are allowed and the (MAX_ROUNDS+1)-th is refused.
    """
    return count >= MAX_ROUNDS


def record_review(state: dict[str, object]) -> dict[str, object]:
    """Return a copy of ``state`` with the review count incremented and the
    ``updated`` timestamp refreshed. Does not touch disk."""
    updated: dict[str, object] = dict(state)
    updated["count"] = int(state.get("count", 0)) + 1
    updated["updated"] = time.time()
    return updated


def _run_state_path(key: str) -> Path:
    """The state file for one counter key — a hashed name so arbitrary
    run-ids / plan paths never collide with the filesystem or leak into it."""
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return _runs_dir() / f"{digest}.json"


@dataclass(frozen=True)
class _RotationState:
    """One run's rotation history: which slots served, and which failed.

    ``served`` and ``failed`` are the backend-name histories, unchanged: a
    pre-slot build reading this state still sees them, and they stay the
    backend-level demotion fact. ``served_slots``/``failed_slots`` are the
    finer ``(backend, model)`` histories slot rotation orders by —
    ``served_slots`` keeps every appearance, repeats included, because a
    slot's *last* position is its recency, while ``failed_slots`` is a
    deduplicated membership set. All four are empty for a run that recorded
    nothing yet, and an old-format file loads with both slot lists empty.
    """

    served: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    served_slots: tuple[tuple[str, str | None], ...] = ()
    failed_slots: tuple[tuple[str, str | None], ...] = ()


def _load_run_state(path: Path, key: str) -> dict[str, object]:
    """Load one run's state from disk, or a fresh zeroed state when absent or corrupt."""
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            data = None
        if isinstance(data, dict):
            data.setdefault("key", key)
            data.setdefault("count", 0)
            data.setdefault("updated", 0.0)
            data["served"] = _normalize_backends(data.get("served"))
            data["failed"] = _normalize_backends(data.get("failed"))
            data["served_slots"] = _normalize_slots(data.get("served_slots"))
            data["failed_slots"] = _normalize_slots(data.get("failed_slots"))
            # A pre-slot file has neither key: normalized to empty above, so
            # it loads and then rotates off its backend history alone.
            return data
    return {
        "key": key,
        "count": 0,
        "updated": 0.0,
        "served": [],
        "failed": [],
        "served_slots": [],
        "failed_slots": [],
    }


def _normalize_backends(raw: object) -> list[str]:
    """A rotation history (``served`` or ``failed``) as clean backend names.

    Normalized at the load boundary: anything but a list (a legacy file with
    no history, ``null``, a string) is an empty history, and only string
    entries naming a known backend survive — the ``isinstance`` check runs
    first, so a nested value can never reach the membership test.
    """
    if not isinstance(raw, list):
        return []
    return [b for b in raw if isinstance(b, str) and b in BACKEND_PRIORITY]


def _normalize_slots(raw: object) -> list[list[str | None]]:
    """A slot history (``served_slots`` or ``failed_slots``) as clean pairs.

    Same load-boundary contract as :func:`_normalize_backends`: anything but a
    list is an empty history, and only a two-element list naming a known
    backend and a string-or-null model survives. A malformed entry is dropped
    rather than repaired — one bad pair must not stop the rest of a run's
    history from rotating.
    """
    if not isinstance(raw, list):
        return []
    slots: list[list[str | None]] = []
    for entry in raw:
        if not isinstance(entry, list) or len(entry) != 2:
            continue
        backend, model = entry
        if (
            isinstance(backend, str)
            and backend in BACKEND_PRIORITY
            and (model is None or isinstance(model, str))
        ):
            slots.append([backend, model])
    return slots


def _save_run_state(path: Path, state: dict[str, object]) -> None:
    """Atomically write one run's state through the shared writer.

    ``cli_common.atomic_write_bytes`` gives the temp file a unique name per
    call: a fixed name let two concurrent runs with the same key write the
    same temp path, and the second rename then failed because the first had
    already moved it away.
    """
    cli_common.atomic_write_text(path, json.dumps(state), mode=0o600)


def _prune_stale_runs(runs_dir: Path) -> None:
    """Best-effort: remove run-state files not updated within the TTL.

    Keeps the directory bounded across many sessions. Failures are ignored —
    pruning is optional hygiene, never a reason to fail a critique.
    """
    try:
        cutoff = time.time() - _RUN_TTL_SECONDS
        for entry in runs_dir.iterdir():
            if entry.suffix != ".json":
                continue
            try:
                data = json.loads(entry.read_text(encoding="utf-8"))
                # A stray file that is not one run's state object is left in
                # place, never deleted: garbage persisting is the same choice
                # the JSONDecodeError arm makes, and a malformed entry must not
                # stop the walk before the stale entries after it.
                if not isinstance(data, dict):
                    continue
                if float(data.get("updated", 0.0)) < cutoff:
                    entry.unlink()
            except (json.JSONDecodeError, OSError, ValueError, TypeError):
                continue
    except OSError:
        return


def _load_state_for_key(path: Path, key: str) -> dict[str, object]:
    """Load state for ``key``, resetting a stale plan-path counter to zero.

    A plan-file-path key (used only when --run-id is omitted) must not leak the
    cap across days: a separate critique of the same plan file much later is a
    fresh run, so its counter and both rotation histories start empty once the
    prior one is older than _PATH_KEY_TTL_SECONDS. Run-id keys keep their full
    7-day lifetime and are never reset here.
    """
    state = _load_run_state(path, key)
    if key.startswith("plan:"):
        last = float(state.get("updated", 0.0))
        if last > 0.0 and (time.time() - last) > _PATH_KEY_TTL_SECONDS:
            state["count"] = 0
            state["served"] = []
            state["failed"] = []
            state["served_slots"] = []
            state["failed_slots"] = []
    return state


def _rotation_state_for(key: str) -> _RotationState:
    """``key``'s rotation history — slots and backend names — oldest first.

    Read-only: never creates the runs directory, so an unkeyed or first round
    costs nothing.
    """
    path = _run_state_path(key)
    if not path.is_file():
        return _RotationState()
    state = _load_state_for_key(path, key)
    # The load boundary already normalized every history for a present file and
    # `_load_run_state` zeroed them for a fresh one, so no second pass here.
    return _RotationState(
        served=tuple(state["served"]),
        failed=tuple(state["failed"]),
        served_slots=tuple((slot[0], slot[1]) for slot in state["served_slots"]),  # type: ignore[union-attr, index]
        failed_slots=tuple((slot[0], slot[1]) for slot in state["failed_slots"]),  # type: ignore[union-attr, index]
    )


def _refuse_if_cap_reached(key: str) -> None:
    """Die with the cap message when ``key``'s review count has reached the cap.

    The cap is checked *before* dispatching the backend, so a run that has
    already had MAX_ROUNDS successful reviews cannot start another. The refusal
    message never names ``--allow-extra-round`` (see :data:`_ROUND_CAP_MESSAGE`).
    """
    _ensure_runs_dir()
    path = _run_state_path(key)
    state = _load_state_for_key(path, key)
    if would_exceed_cap(round_count_for(state)):
        die(_ROUND_CAP_MESSAGE, outcome=ReviewOutcome.ROUND_CAP)


def _write_round_state(
    key: str,
    *,
    backend: str | None,
    served_slot: tuple[str, str | None] | None = None,
    count: bool,
    failed: Sequence[str],
    failed_slots: Sequence[tuple[str, str | None]] = (),
) -> None:
    """Serialize one round's outcome into ``key``'s state file.

    The single writer behind :func:`_record_successful_review` and
    :func:`_record_failed_round`: the round counter, the ``served``/
    ``served_slots`` history and the ``failed``/``failed_slots`` demotion
    history are merged here and nowhere else. Both failure views merge in
    first-seen order without duplicates — only membership matters to the
    ordering rule, so a long ``--allow-extra-round`` run must not grow the
    lists forever. ``served_slots`` keeps repeats, because recency is the last
    appearance. Creates the runs directory itself: an extra-round or
    no-critique call never ran :func:`_refuse_if_cap_reached`.
    """
    _ensure_runs_dir()
    path = _run_state_path(key)
    state = _load_state_for_key(path, key)
    if count:
        state = record_review(state)
    else:
        state = dict(state)
        state["updated"] = time.time()
    if backend is not None:
        state["served"] = [*state["served"], backend]
    if served_slot is not None:
        state["served_slots"] = [*state["served_slots"], list(served_slot)]
    state["failed"] = list(dict.fromkeys([*state["failed"], *failed]))
    merged_slots = [
        *(tuple(slot) for slot in state["failed_slots"]),  # type: ignore[arg-type]
        *failed_slots,
    ]
    state["failed_slots"] = [
        [backend_name, model] for backend_name, model in dict.fromkeys(merged_slots)
    ]
    state["key"] = key
    _save_run_state(path, state)
    _prune_stale_runs(_runs_dir())


def _record_successful_review(
    key: str,
    backend: str | None = None,
    *,
    count: bool = True,
    failed: Sequence[str] = (),
    served_slot: tuple[str, str | None] | None = None,
    failed_slots: Sequence[tuple[str, str | None]] = (),
) -> None:
    """Persist ``key``'s state after a critique was produced.

    Only successful reviews consume a round — a failed review (backend outage)
    does not, so a flaky backend can be retried without the override.
    ``backend``, when given, is appended to the run's ``served`` rotation
    history (a panel passes none: it is not a rotated loop), and
    ``served_slot`` is the ``(backend, model)`` pair slot rotation orders by.
    ``failed``/``failed_slots`` are the round's failures, which ride along on
    this same write (see :func:`_record_failed_round` for the rounds that
    produced no critique). ``count=False`` (an ``--allow-extra-round`` call)
    records the histories and refreshes ``updated`` without consuming a round.
    This is not the tampered-output path: that one records failures only,
    through :func:`_record_failed_round`, because the round it just ran is
    meant to be re-run rather than counted.
    """
    _write_round_state(
        key,
        backend=backend,
        served_slot=served_slot,
        count=count,
        failed=failed,
        failed_slots=failed_slots,
    )


def _record_failed_round(
    key: str,
    failed: Sequence[str],
    failed_slots: Sequence[tuple[str, str | None]] = (),
) -> None:
    """Persist demotion history after a round that produced no critique.

    A round in which every candidate failed spent no round and has no serving
    backend to record — but it still learned which backends and which pool
    models could not answer, and the skill's one retry of such a round should
    not re-pay them. The same holds for a tampered-output round, whose critique
    cannot be trusted and whose re-run would otherwise front the same failed
    attempts again.
    """
    _write_round_state(
        key, backend=None, count=False, failed=failed, failed_slots=failed_slots
    )


def _record_failures_best_effort(
    key: str | None,
    failed: Sequence[str],
    failed_slots: Sequence[tuple[str, str | None]] = (),
) -> None:
    """Record a round's failed backends and slots, warning (never dying) on a write error.

    Same contract as the critique path's own state write: a state-file failure
    must never cost the caller the round it just ran, so it is reported as a
    warning naming what was not recorded. An unkeyed review has no history to
    update and a round with no dispatch failures has nothing to say.
    """
    if key is None or (not failed and not failed_slots):
        return
    try:
        _record_failed_round(key, failed, failed_slots)
    except OSError as exc:
        print(
            failure_contract.redact_markers(
                f"[adversarial_review] warning: could not record this round's failed "
                f"backends ({exc}); a later round may front them again",
                "adversarial_review",
            ),
            file=sys.stderr,
        )


def _kill_active_process() -> None:
    """Kill the currently-running backend subprocess's entire process group, if any."""
    llm_backends._kill_active_process()


def _handle_termination(signum: int, frame: FrameType | None) -> NoReturn:
    """Signal handler: kill any active backend subprocess, then exit.

    Registered for SIGTERM/SIGINT so an interrupted `review` doesn't leave
    an orphaned backend process running in the background.
    """
    _kill_active_process()
    sys.exit(128 + signum)


def _run_command(
    cmd: list[str],
    timeout: int | None = None,
    *,
    retries: int = 0,
    stall_seconds: float | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> tuple[int, str, str]:
    """Run ``cmd`` as a subprocess, capturing its output.

    Thin wrapper around :func:`llm_backends._run_command` — kept local (rather
    than a bare re-export) so :data:`BACKEND_TIMEOUT_SECONDS` is read from
    *this* module's global at call time, matching pre-extraction behavior for
    anything that patches it. ``timeout`` defaults to
    :data:`BACKEND_TIMEOUT_SECONDS` when not given (``None``); callers with a
    resolved per-backend override pass their own value. ``retries``,
    ``stall_seconds``, and ``extra_env`` are passed straight through to
    :func:`llm_backends._run_command` — see its docstring (the opencode runner
    sets ``stall_seconds=90`` for output-stall detection).
    """
    return llm_backends._run_command(
        cmd,
        timeout if timeout is not None else BACKEND_TIMEOUT_SECONDS,
        retries=retries,
        stall_seconds=stall_seconds,
        **({"extra_env": extra_env} if extra_env else {}),
    )


def _filter_runner_kwargs(func: object, **kwargs: object) -> dict[str, object]:
    """Filter kwargs to those accepted by func's signature."""
    target = (
        getattr(func, "side_effect", None) or getattr(func, "_mock_wraps", None) or func
    )
    try:
        import inspect

        sig = inspect.signature(target)  # type: ignore[arg-type]
        has_varkw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if has_varkw:
            return {k: v for k, v in kwargs.items() if v is not None}
        return {
            k: v for k, v in kwargs.items() if v is not None and k in sig.parameters
        }
    except (TypeError, ValueError):
        return {k: v for k, v in kwargs.items() if v is not None}


DEFAULT_AGY_MODEL = "gemini-4-neon-high"

# codex reviews run with --ignore-user-config, so without an explicit effort
# they get the model's own default, which is low for the sol and terra models.
DEFAULT_CODEX_EFFORT = "high"


def run_codex(
    prompt: str,
    *,
    model_index: int | None = None,
    mode: str | None = None,
    target_dir: Path | None = None,
    images: list[str] | None = None,
) -> str:
    """Run the ``codex`` backend and return its critique text."""
    model = _resolve_pooled_model(
        "ADVERSARIAL_REVIEW_CODEX_MODEL_POOL",
        "ADVERSARIAL_REVIEW_CODEX_MODEL",
        model_index,
    )
    extra = _filter_runner_kwargs(
        llm_backends.run_codex,
        mode=mode,
        target_dir=target_dir,
        images=images,
        effort=_env_stripped("ADVERSARIAL_REVIEW_CODEX_EFFORT") or DEFAULT_CODEX_EFFORT,
    )
    return llm_backends.run_codex(
        prompt,
        model=model,
        timeout=_resolve_timeout(
            "ADVERSARIAL_REVIEW_CODEX_TIMEOUT_SECONDS",
            default=max(BACKEND_TIMEOUT_SECONDS, _CODEX_TIMEOUT_SECONDS),
        ),
        **extra,
    )


def run_agy(
    prompt: str,
    *,
    model_index: int | None = None,
    mode: str | None = None,
    target_dir: Path | None = None,
) -> str:
    """Run the ``agy`` backend and return its critique text.

    The model is resolved via :func:`_resolve_agy_model`: without
    ``--model-index``, ``ADVERSARIAL_REVIEW_AGY_MODEL`` if set, else
    :data:`DEFAULT_AGY_MODEL` (a configured agy pool does not change the
    default); with ``--model-index``, the indexed entry from
    ``ADVERSARIAL_REVIEW_AGY_MODEL_POOL`` (validated by
    :func:`_validate_model_index`, which dies on a missing pool or out-of-range
    index). ``model_index`` is no longer ignored — agy now shares the
    indexed-pool contract.
    """
    model = _resolve_agy_model(model_index)
    extra = _filter_runner_kwargs(
        llm_backends.run_agy, mode=mode, target_dir=target_dir
    )
    return llm_backends.run_agy(
        prompt,
        model=model,
        timeout=_resolve_timeout(
            "ADVERSARIAL_REVIEW_AGY_TIMEOUT_SECONDS",
            default=_default_timeout_for("agy", mode),
        ),
        **extra,
    )


def run_opencode(
    prompt: str,
    *,
    model_index: int | None = None,
    mode: str | None = None,
    target_dir: Path | None = None,
    images: list[str] | None = None,
) -> str:
    """Run the ``opencode`` backend's adversary agent and return its critique text.

    Not routed through :func:`llm_backends.run_opencode` (the generic
    variant): the adversary agent is adversarial_review-specific (``--agent
    adversary``), so this builds its own command but reuses the shared
    event-parsing helpers.

    The model is resolved via :func:`_resolve_pooled_model`:
    ``ADVERSARIAL_REVIEW_OPENCODE_MODEL``, if set, wins outright; otherwise
    ``model_index`` picks an entry from ``ADVERSARIAL_REVIEW_OPENCODE_MODEL_POOL``
    if that's set; otherwise unset/empty means the live opencode config's
    model.

    Retries once, but only after an *output stall* — not after a full timeout
    (``_run_command`` is passed ``stall_seconds=90``). A silent gateway stall
    produces no output, so the only useful action is a fast kill + retry, not
    waiting the whole ``timeout``; the 2026-09 efficiency analysis measured
    production-length retries (450s cap) succeeding 0 of 6.

    Each invocation logs one ``backend_calls.jsonl`` row via
    :func:`llm_backends._track_backend_call`, like the other runners — one row
    covers both attempts after a stall.

    opencode is always OS-contained, so ``images`` are staged into a unique
    read-only dir exposed via ``SB_EXPOSE_RO`` and removed after the run (see
    :func:`llm_backends.stage_images`).
    """
    model = _resolve_pooled_model(
        "ADVERSARIAL_REVIEW_OPENCODE_MODEL_POOL",
        "ADVERSARIAL_REVIEW_OPENCODE_MODEL",
        model_index,
    )
    llm_backends.check_prompt_size(prompt)
    extra = _filter_runner_kwargs(
        llm_backends.build_isolated_command, mode=mode, target_dir=target_dir
    )
    try:
        staged = llm_backends.stage_images(images) if images else None
    except OSError as exc:
        # A staging failure (unwritable HOME, copy error) is a backend
        # failure, not a crash: the candidate loop catches BackendError and
        # falls through to the next backend, which may not need staging.
        raise BackendError(f"opencode: image staging failed: {exc}") from exc
    try:
        if staged is not None:
            extra["images"] = [str(p) for p in staged.paths]
            extra["expose_ro_extra"] = [staged.expose_rel]
        cmd = llm_backends.build_isolated_command(
            "opencode", prompt, model=model, **extra
        )
        extra_env = llm_backends.isolated_command_env(
            "opencode", mode=mode or "text-only", target_dir=target_dir
        )
        # Builds its own command, so it enters the shared logging path here.
        # The budget is resolved once so the logged record names the value this
        # attempt actually runs with.
        timeout = _resolve_timeout(
            "ADVERSARIAL_REVIEW_OPENCODE_TIMEOUT_SECONDS",
            default=_default_timeout_for("opencode", mode),
        )
        with llm_backends._track_backend_call(
            "opencode",
            model,
            prompt,
            mode=mode or "text-only",
            timeout_seconds=timeout,
        ):
            _, stdout, stderr = _run_command(
                cmd,
                timeout=timeout,
                retries=1,
                # Stall, don't blind-retry: stream the child's stdout and kill it
                # the moment no byte arrives for ~90s (a silent gateway stall), then
                # retry once. The 2026-09 efficiency analysis measured
                # production-length retries (450s cap) succeeding 0 of 6 — waiting
                # the full timeout only fails slower. A slow-but-progressing run is
                # left to the overall timeout without a retry.
                stall_seconds=90,
                **({"extra_env": extra_env} if extra_env else {}),
            )
            events = _opencode_json_events(stdout)
            allowed = {"read", "grep", "glob"} if mode == "grounded" else None
            _raise_on_tool_use(events, context="adversary agent", allowed_tools=allowed)
            chunks = _opencode_text_chunks(events)
            if chunks:
                return _finalize_text_response(chunks, context="adversary agent")
            for e in events:
                if e.get("type") == "error":
                    message = _safe_get(e, "error", "data", "message")
                    raise BackendError(
                        f"adversary agent error: {message or e.get('error')}"
                    )
            raise _backend_failure("no text output", stderr=stderr, stdout=stdout)
    finally:
        if staged is not None:
            staged.cleanup()


def run_copilot(
    prompt: str,
    *,
    model_index: int | None = None,
    mode: str | None = None,
    target_dir: Path | None = None,
    images: list[str] | None = None,
) -> str:
    """Run the ``copilot`` backend and return its critique text.

    The model is resolved via :func:`_resolve_pooled_model`:
    ``ADVERSARIAL_REVIEW_COPILOT_MODEL``, if set, wins outright; otherwise
    ``model_index`` picks an entry from ``ADVERSARIAL_REVIEW_COPILOT_MODEL_POOL``
    if that's set; otherwise ``None`` (no ``--model`` flag — see
    :func:`llm_backends.run_copilot` for why that's the safe default).
    """
    extra = _filter_runner_kwargs(
        llm_backends.run_copilot, mode=mode, target_dir=target_dir, images=images
    )
    return llm_backends.run_copilot(
        prompt,
        model=_resolve_pooled_model(
            "ADVERSARIAL_REVIEW_COPILOT_MODEL_POOL",
            "ADVERSARIAL_REVIEW_COPILOT_MODEL",
            model_index,
        ),
        timeout=_resolve_timeout(
            "ADVERSARIAL_REVIEW_COPILOT_TIMEOUT_SECONDS",
            default=_default_timeout_for("copilot", mode),
        ),
        **extra,
    )


def run_pi(
    prompt: str,
    *,
    model_index: int | None = None,
    mode: str | None = None,
    target_dir: Path | None = None,
    images: list[str] | None = None,
) -> str:
    """Run the ``pi`` backend and return its critique text.

    The model is resolved via :func:`_resolve_pooled_model`:
    ``ADVERSARIAL_REVIEW_PI_MODEL``, if set, wins outright; otherwise
    ``model_index`` picks an entry from ``ADVERSARIAL_REVIEW_PI_MODEL_POOL`` if
    that's set; otherwise ``None`` (Pi's configured default model — see
    :func:`llm_backends.run_pi`).
    """
    extra = _filter_runner_kwargs(
        llm_backends.run_pi, mode=mode, target_dir=target_dir, images=images
    )
    return llm_backends.run_pi(
        prompt,
        model=_resolve_pooled_model(
            "ADVERSARIAL_REVIEW_PI_MODEL_POOL",
            "ADVERSARIAL_REVIEW_PI_MODEL",
            model_index,
        ),
        timeout=_resolve_timeout(
            "ADVERSARIAL_REVIEW_PI_TIMEOUT_SECONDS",
            default=_default_timeout_for("pi", mode),
        ),
        **extra,
    )


BACKEND_RUNNERS = {
    "codex": run_codex,
    "agy": run_agy,
    "pi": run_pi,
    "opencode": run_opencode,
    "copilot": run_copilot,
}
BACKEND_LABELS = {
    "codex": "Codex CLI",
    "agy": f"agy ({DEFAULT_AGY_MODEL})",
    "pi": "pi (configured default model)",
    "opencode": "opencode (adversary agent)",
    "copilot": "GitHub Copilot CLI",
}


def backend_label(
    backend: str,
    *,
    model_index: int | None = None,
    model: object = _UNSET,
) -> str:
    """Return ``backend``'s display label, appending the resolved model if any.

    For ``agy``, resolution goes through :func:`_resolve_agy_model`; for
    ``opencode``/``pi``/``copilot`` it goes through the same
    :func:`_resolve_pooled_model` the runner uses (single-override env var
    when no index, else pool + ``model_index``) — one source of truth, so
    the printed label always matches the model the runner actually used,
    pool or not.

    ``model`` (keyword-only) passes a captured model string straight
    through, skipping re-resolution. Callers that know the model that was
    actually attempted (e.g. a failure notice after quarantining that
    model) must pass it here: re-resolving after a quarantine change could
    name a different model than the one that failed — or surface an
    exhausted-pool error inside a diagnostic path — so the failure report
    always names the model that was attempted, not the one rotation picked
    next.
    """
    label = BACKEND_LABELS[backend]
    if model is _UNSET:
        if backend == "agy":
            model = _resolve_agy_model(model_index)
        else:
            pool_var, single_var = _POOL_ENV_VARS[backend]
            model = _resolve_pooled_model(pool_var, single_var, model_index)
    if backend == "agy":
        # agy's label text already names its default model, and a
        # non-default override replaces the whole label (matching the
        # pre-refactor shape).
        if model is None or model == DEFAULT_AGY_MODEL:
            return label
        return f"agy ({model})"
    if model:
        return f"{label} ({model})"
    return label


def cmd_detect(args: argparse.Namespace) -> None:
    """Handle ``detect``: print backend presence AND contract eligibility.

    Presence alone was misleading: an installed backend that cannot meet the
    isolation contract is never used, so reporting it as simply available
    invited the discovery to happen at the moment a critique was wanted rather
    than before. Each entry carries ``present``, ``eligible`` and, when
    ineligible, the ``reason`` (plus a typed ``cause`` when a caller may branch
    on it, such as ``no-sandbox``). ``--mode`` selects the contract view:
    ``text-only`` (default) or ``grounded`` (which also checks the per-mode
    read-reach override, so a backend that re-enables read tools under
    containment reports as unavailable for grounded mode when containment is
    unavailable, while staying eligible for text-only). A listening opencode
    service makes opencode ineligible for text-only, and for grounded too when
    XDG_DATA_HOME or XDG_STATE_HOME is set.

    The legacy boolean shape is preserved under each backend's ``present``
    key so existing callers keep a one-line migration.
    """
    mode = getattr(args, "mode", "text-only")
    print(json.dumps(llm_backends.eligibility_report(mode=mode), indent=2))


def _probe_one_model(
    backend: str, model_index: int | None
) -> tuple[str | None, str | None]:
    """Run one probe request for ``(backend, model_index)``; return (detail, latency).

    ``detail`` is ``None`` on success, else the redacted error text of the
    failure (or "empty output" for a silent-but-successful call). The text is
    bounded by :func:`cli_common.redacted_excerpt`, which keeps a head **and
    the tail** — a backend's failing line comes last, and this report is what
    a caller reads to diagnose a pool. A message that already came through
    :func:`llm_backends._backend_failure` is used as-is: it is already masked
    and bounded, and re-excerpting it would insert a second marker and drop
    the first head window. Never raises: every probe outcome is a report
    entry, not a failure.
    """
    start = time.monotonic()
    detail: str | None = None
    try:
        runner = BACKEND_RUNNERS[backend]
        runner_kwargs = _filter_runner_kwargs(
            runner, model_index=model_index, mode="text-only"
        )
        text = runner(PROBE_PROMPT, **runner_kwargs)
        if not text.strip():
            detail = "empty output (probe prompt, no usable text)"
    except llm_backends.BackendError as exc:
        detail = _bounded_detail(exc)
    return detail, round(time.monotonic() - start, 2)


def _bounded_detail(exc: BaseException) -> str:
    """``exc``'s text, masked and bounded — without a second excerpt.

    A :class:`llm_backends` backend failure already carries a masked,
    head+tail-bounded message (``_backend_failure`` did that). Anything else
    (a gateway payload embedded inline, a staged-image failure) is still raw,
    so it is masked and excerpted here.
    """
    if getattr(exc, "detail", None) is not None:
        return str(exc)
    return cli_common.redacted_excerpt(str(exc))


def _cli_version(binary: str) -> tuple[str | None, str | None]:
    """``(version, reason)`` for an installed backend binary.

    ``reason`` is ``None`` on success. A binary too old or too broken to print
    a readable version is reported, never raised: the probe result is about the
    *model*, so a version failure must not flip a row to unavailable. Takes the
    PATH-resolved binary rather than looking it up again — ``cmd_probe``
    already resolved it once.
    """
    try:
        version = cli_common.binary_version(binary)
    except cli_common.VersionLookupError as exc:
        return None, str(exc)
    if not version.strip():
        return None, "--version printed nothing"
    return version, None


_FAMILY_TOKEN_RE = re.compile(r"[a-z]+")


def _family_token(model: str) -> str | None:
    """A model id's family guess: the leading letters after any ``provider/``.

    A heuristic — there is deliberately no model-to-family table, which would
    rot with every release. ``opencode-go/kimi-k2.7-code`` -> ``kimi``,
    ``Gemini 3.8 Flash`` -> ``gemini``; ``None`` when the id does not start
    with a letter. Since 2026-12 it feeds *selection* as well as the
    shared-family warning (``--author-model`` exclusion), which is why
    :data:`FAMILY_ALIASES_ENV` exists: where the guess is wrong, the machine
    that owns the pools corrects it instead of this file carrying a table.
    """
    match = _FAMILY_TOKEN_RE.match(model.rsplit("/", 1)[-1].strip().lower())
    return match.group(0) if match else None


FAMILY_ALIASES_ENV = "ADVERSARIAL_REVIEW_FAMILY_ALIASES"
"""The name :func:`_family_aliases` reads; keep it identical to that literal."""
"""``token=family,...``: correct :func:`_family_token` where it guesses wrong.

Read by everything that resolves a family: ``review --author-model``
selection, ``probe``'s reported families, and the shared-family warning. It is
empty by default, and an entry that cannot be parsed is an error rather than
silently ignored — a family decision made from a mapping the caller did not
notice is wrong is exactly the failure mode this whole mechanism exists to
prevent.
"""


def _family_aliases(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Parse :data:`FAMILY_ALIASES_ENV` into ``{token: family}``.

    Entries are comma-separated ``token=family``; both sides are stripped
    *before* matching, so ``"o = gpt"`` yields key ``o`` (not ``"o "``, which
    would silently fail to match ``o3``). Both sides must be a lowercase-letter
    token — the only shape :func:`_family_token` produces. Resolution is one
    hop (:func:`_family_of` applies the map once), so a value that happens to
    name another key is used verbatim.

    Pure: reads ``env`` when given (a plain dict in tests) and ``os.environ``
    otherwise.

    Raises:
        ReviewError: any entry is empty, lacks ``=``, or has a non-token side.
    """
    # The literal (not the constant) is deliberate: gen_interfaces.py reads the
    # env-var inventory out of these calls, and it cannot resolve a module-level
    # string constant — with the constant here the variable would vanish from
    # INTERFACES.md's Environment list.
    raw = _env_stripped("ADVERSARIAL_REVIEW_FAMILY_ALIASES", env)
    if not raw:
        return {}
    aliases: dict[str, str] = {}
    for raw_entry in raw.split(","):
        entry = raw_entry.strip()
        key, sep, value = entry.partition("=")
        key, value = key.strip().lower(), value.strip().lower()
        if (
            not sep
            or _FAMILY_TOKEN_RE.fullmatch(key) is None
            or _FAMILY_TOKEN_RE.fullmatch(value) is None
        ):
            raise ReviewError(
                f"{FAMILY_ALIASES_ENV} entry {entry!r} is not 'token=family' "
                "(lowercase letters on both sides)"
            )
        aliases[key] = value
    return aliases


def _family_of(
    model: str | None, aliases: Mapping[str, str] | None = None
) -> str | None:
    """The resolved family of ``model``: :func:`_family_token` plus one alias hop.

    ``None`` when the model is unknown (a vendor default) or its id does not
    begin with a letter — never the same thing as a family, so callers can
    label an unresolvable reviewer instead of treating it as a match.
    """
    if not model:
        return None
    token = _family_token(model)
    if token is None:
        return None
    return (aliases or {}).get(token, token)


ROUTING_MODE_AUTHOR_TOKENS = frozenset({"auto"})
"""``--author-model`` values that name a routing mode, not a model id.

Copilot's ``--model auto`` is the only one (``copilot_author_model.AUTO``): its
session never *reports* it — that script prints the routed id, or nothing — so
a value reaching here is a caller passing its launch mode through. Nothing else
produces or accepts one, which is why this is a set of one rather than a table.

``--exclude-backend`` is unaffected: it names a harness, which ``auto`` is not.
"""


def _refuse_routing_mode_author(author_model: str | None) -> None:
    """Raise when ``author_model`` is a routing mode rather than a model id.

    Compared as the :func:`_family_token` the family side would resolve, so a
    provider prefix or a ``:``/``-``/``_`` suffix cannot smuggle ``auto``
    through, and never as a prefix — ``claude-auto-4`` and ``autoglm-9b`` are
    real ids and stay allowed.

    Deliberately *before* the alias hop (:data:`FAMILY_ALIASES_ENV`): machine
    config must not be able to turn a routing mode into a usable family, so an
    ``auto=<family>`` entry does not unmask it. The cost is that a real family
    whose token is ``auto`` (no such id exists today, e.g. a hypothetical
    ``auto-coder-7b``) cannot be rescued with an alias either.

    Raises:
        ReviewError: ``author_model`` names a routing mode. It would resolve to
            a family no reviewer has, so the exclusion would silently drop
            nobody while the header claimed one happened.
    """
    token = _family_token(author_model) if author_model else None
    if token not in ROUTING_MODE_AUTHOR_TOKENS:
        return
    raise ReviewError(
        f"--author-model {author_model.strip()!r} names a routing mode, not a "
        "model id, so no reviewer's family would have been excluded: pass the "
        "model this session actually runs as — for a Copilot `--model auto` "
        "session that is what ~/.agent-toolkit/scripts/copilot_author_model.py "
        "prints (and drop --author-model when it prints nothing)",
        outcome=ReviewOutcome.INVALID_REQUEST,
    )


def _family_failure_note(
    family_excluded: Sequence[str], author_family: str | None
) -> str | None:
    """The exhaustion line naming what ``--author-model`` excluded, or ``None``.

    Present in every exhaustion message that reaches a caller (the global
    payload-size branch and the generic all-failed one), so a family drop never
    reads as a plain outage — or, worse, as a size problem with an unrelated
    backend.
    """
    if not family_excluded:
        return None
    return (
        f"excluded by --author-model (author's family {author_family}): "
        + "; ".join(family_excluded)
    )


def _drop_author_family(
    attempts: Sequence[tuple[int | None, str | None]],
    author_family: str | None,
    aliases: Mapping[str, str] | None = None,
) -> tuple[list[tuple[int | None, str | None]], list[str | None]]:
    """Split ``attempts`` into ``(kept, dropped models)`` by the author's family.

    Operates on the attempt list :func:`_attempts_for` (or the dispatch loop's
    pool-skip extension) already produced, never on a re-derived model set —
    so the filtered list cannot disagree with what the runner would select, and
    a pool-less backend left on its single override or known default is filtered
    exactly like a pool entry.

    ``author_family`` ``None`` keeps everything.
    """
    if author_family is None:
        return list(attempts), []
    kept: list[tuple[int | None, str | None]] = []
    dropped: list[str | None] = []
    for index, model in attempts:
        if _family_of(model, aliases) == author_family:
            dropped.append(model)
        else:
            kept.append((index, model))
    return kept, dropped


def _family_label_suffix(
    author_family: str | None,
    reviewer_model: str | None,
    aliases: Mapping[str, str] | None = None,
) -> str:
    """The reviewer header's family suffix (see :func:`backend_label`).

    Always names the author side — ``author family <token>`` when one resolved,
    else ``author family unknown`` — because a wrong or missing self-report is
    only visible if the resolved answer is printed. Adds ``reviewer family
    unknown`` when the serving attempt's model cannot be resolved (a vendor
    default), which is also the only case where exclusion is best-effort.
    """
    suffix = f", author family {author_family or 'unknown'}"
    if _family_of(reviewer_model, aliases) is None:
        suffix += ", reviewer family unknown"
    return suffix


def _shared_family_warnings(env: Mapping[str, str] | None = None) -> list[str]:
    """One line per family token that two or more backends' models share.

    Selection is family-aware, so two backends offering the same family
    narrow the distinct families a rotated run can serve — and two models of
    one family share a blind spot whatever backend serves them. Per backend,
    the checked set is what an unindexed (rotated) review can use: its single
    override when set — the pool is then never consulted — else its whole pool
    (pool-skip can fall forward to any entry), else a known built-in default
    (only agy has one). A backend left at an unknown vendor default is
    invisible here. Pure: reads ``env`` when
    given (tests) and ``os.environ`` otherwise. A malformed
    :data:`FAMILY_ALIASES_ENV` is reported as its own warning line rather than
    raised — this is a diagnostic, and failing a whole review over it would be
    the wrong blast radius (``review --author-model`` and ``probe`` do raise).
    """
    warnings: list[str] = []
    try:
        aliases = _family_aliases(env)
    except ReviewError as exc:
        warnings.append(f"{exc} — the shared-family check ignores it")
        aliases = {}
    families: dict[str, list[str]] = {}
    for backend, (pool_var, single_var) in _POOL_ENV_VARS.items():
        single = _env_stripped(single_var, env)
        models = [single] if single else _parse_pool(pool_var, env)
        if not models and backend == "agy":
            models = [DEFAULT_AGY_MODEL]
        tokens: dict[str, list[str]] = {}
        for model in models:
            token = _family_of(model, aliases)
            if token is not None:
                tokens.setdefault(token, []).append(model)
        for token, named in tokens.items():
            families.setdefault(token, []).append(f"{backend} ({', '.join(named)})")
    warnings.extend(
        f"model family {token!r} appears in more than one backend: "
        + "; ".join(users)
        + " — keep the pools disjoint AND pass --author-model, so a review "
        "never comes from the author's own family whichever backend serves it"
        for token, users in families.items()
        if len(users) > 1
    )
    return warnings


def cmd_probe(args: argparse.Namespace) -> None:
    """Handle ``probe``: per-pool-model availability report as JSON.

    Probes every entry of each requested backend's model pool (or its single
    override / default model when no pool is configured) with one trivial,
    cheap, text-only request each, and prints ``{"probes": [...]}`` where
    each probed entry carries ``backend``, ``config`` ("pool"/"single"/
    "default"), ``pool_var``, ``index``, ``model``, ``family``, ``status``
    ("ok"/"unavailable"), redacted ``detail`` on failure, ``latency_seconds``,
    and ``cli_version`` —
    the installed CLI's own version, read once per distinct backend from
    ``--version``
    (``null`` when it cannot be read, which also prints a one-line stderr
    warning unless ``--quiet``; it never changes a row's ``status`` or the
    exit code). ``family`` is the model's resolved family
    (:func:`_family_of`, :data:`FAMILY_ALIASES_ENV` included) — ``null`` when
    the model is unknown, except that agy's row carries its known default's
    family even though ``model`` itself is ``null``. Attempts run serially
    through the review path's runners, so a backend's timeout budget applies
    per attempt: a fully hung gateway costs up to N times the effective
    per-attempt budget (the floor, or a per-backend override when one is set;
    e.g. 3 x 600s for pi) before the report prints, while healthy probes
    answer in seconds. A backend not on PATH
    yields a ``{"backend", "status": "not_installed"}`` entry and probes
    nothing. A malformed :data:`FAMILY_ALIASES_ENV` is a configuration error
    (exit 1) reported *before* the first paid probe call. Exit 1 when any
    probed model
    is unavailable (a ``not_installed`` entry does not affect the exit code);
    exit 0 when every probed model answered. Probe never rotates, never
    quarantines, and never mutates configuration — it reports; the pool itself
    is the user's to edit. Probe calls are logged to backend_calls.jsonl like
    any other backend call.

    The JSON report is a declared result: an unavailable model exits 1 with no
    footer. A configuration error (malformed family aliases) exits 1 with a
    ``reason=config-error`` footer.
    """
    try:
        aliases = _family_aliases()
    except ReviewError as exc:
        # A configuration error, not a traceback: this is the command the user
        # runs to diagnose a pool, so its own diagnostics must stay readable.
        die(str(exc), outcome=exc.outcome)
    if args.backend:
        backends = list(args.backend)
    else:
        backends = [b for b in available_backends() if b in BACKEND_RUNNERS]
    probes: list[dict[str, object]] = []
    healthy = True
    # One PATH lookup and one `--version` read per distinct backend: a
    # repeated name in `--backend a,a` must not repeat either. `found` holds
    # `(binary, version)` so an absent binary and a failed version lookup stay
    # distinguishable.
    found: dict[str, tuple[str | None, str | None]] = {}
    for backend in backends:
        if backend not in found:
            binary = shutil.which(backend)
            version, reason = _cli_version(binary) if binary else (None, None)
            found[backend] = (binary, version if reason is None else None)
            if binary and reason is not None and not getattr(args, "quiet", False):
                # One line, whatever the diagnostic's own shape: a vendor
                # banner carrying newlines must not break the report's tidy
                # stderr.
                flat = " ".join(reason.split())
                print(
                    failure_contract.redact_markers(
                        f"[adversarial_review] warning: cannot read {backend}'s CLI "
                        f"version ({flat}) — an outdated CLI can look like a "
                        f"model outage",
                        "adversarial_review",
                    ),
                    file=sys.stderr,
                )
        binary, version = found[backend]
        if not binary:
            probes.append({"backend": backend, "status": "not_installed"})
            continue
        config, pool_var, attempts = _probe_attempts(backend)
        for index, model in attempts:
            detail, latency = _probe_one_model(backend, index)
            family_model = model
            if family_model is None and backend == "agy":
                # A known built-in default resolves even though the row's own
                # `model` stays null (the runner resolves it itself).
                family_model = DEFAULT_AGY_MODEL
            entry: dict[str, object] = {
                "backend": backend,
                "config": config,
                "pool_var": pool_var,
                "index": index,
                "model": model,
                "family": _family_of(family_model, aliases),
                "status": "ok" if detail is None else "unavailable",
                "detail": detail,
                "latency_seconds": latency,
                "cli_version": version,
            }
            if detail is not None:
                healthy = False
            probes.append(entry)
    print(json.dumps({"probes": probes}, indent=2))
    if not getattr(args, "quiet", False):
        for warning in _shared_family_warnings():
            print(
                failure_contract.redact_markers(
                    f"[adversarial_review] warning: {warning}", "adversarial_review"
                ),
                file=sys.stderr,
            )
    if not healthy:
        raise failure_contract.DeclaredResult(1)


def rotation_order(
    candidates: list[str], history: Sequence[str], failed: Sequence[str] = ()
) -> list[str]:
    """Order ``candidates`` so the next round tries the healthiest backend first.

    Candidates that failed earlier in this run go last; of the rest,
    never-served ones come first in their incoming (priority) order, then
    served ones by their most recent appearance in ``history``, oldest first.
    Pure, so the result holds exactly ``candidates``' elements and names
    outside them are ignored. Demotion is what keeps a run from re-paying a
    known-bad backend's timeout every round: history alone would still prefer
    it, because it is "never served".

    The backend-name view of :func:`slot_rotation_order`: one slot
    ``(backend, None)`` per candidate, with the backend histories read as
    their slot equivalents. Kept as the documented entry point because it is
    the at-home case (one model family per backend) spelled out, and it is
    what that case must keep returning.
    """
    ordered = slot_rotation_order(
        [(b, None) for b in candidates],
        [(b, None) for b in history],
        [(b, None) for b in failed],
    )
    return [backend for backend, _model in ordered]


def slot_rotation_order(
    slots: Sequence[tuple[str, str | None]],
    served: Sequence[tuple[str, str | None]] = (),
    failed: Sequence[tuple[str, str | None]] = (),
    failed_backends: Sequence[str] = (),
    aliases: Mapping[str, str] | None = None,
) -> list[tuple[str, str | None]]:
    """Order ``(backend, model)`` slots for the next round of one run.

    The rotation unit is the slot, not the backend: a pool entry is a model of
    its own, so an unindexed keyed loop can walk a single backend's pool
    instead of re-hitting ``pool[0]`` every round. Order:

    1. Slots that failed earlier in this run last, and every slot of a
       backend in ``failed_backends`` behind the slots of healthy backends — a
       backend whose dispatch failed is demoted as a unit, exactly as
       :func:`rotation_order` demotes the backend, while inside that unit the
       slot that actually failed still goes after its untried siblings.
    2. Then by the least recently served *family*, so the round changes model
       family wherever the pool has another one. Families come from
       :func:`_family_of` (``_family_token`` plus ``aliases``), never a table;
       an unresolvable model has no family and never matches one.
    3. Then by the least recently served backend.
    4. Then by the least recently served slot.

    Never-served is ``-1``, i.e. first, and the sort is stable, so incoming
    order (priority order, then pool index) breaks full ties. Pure: the result
    holds exactly ``slots``' elements and anything outside them is ignored.
    With one model family per backend this reproduces
    :func:`rotation_order`'s backend order.
    """
    failed_slots = set(failed)
    failed_backend_set = set(failed_backends)
    # A slot whose model has no resolvable family is its own family, keyed by
    # the slot itself: keying it as "no family" would leave every such slot
    # permanently never-served at the family tier, so it would repeat forever.
    family_last: dict[object, int] = {}
    backend_last: dict[str, int] = {}
    slot_last: dict[tuple[str, str | None], int] = {}
    for pos, (backend, model) in enumerate(served):
        family = _family_of(model, aliases)
        family_last[family if family is not None else (backend, model)] = pos
        backend_last[backend] = pos
        slot_last[(backend, model)] = pos

    def key(slot: tuple[str, str | None]) -> tuple[bool, bool, int, int, int]:
        backend, model = slot
        family = _family_of(model, aliases)
        return (
            backend in failed_backend_set,
            slot in failed_slots,
            family_last.get(family if family is not None else slot, -1),
            backend_last.get(backend, -1),
            slot_last.get(slot, -1),
        )

    return sorted(slots, key=key)


def _rotated_attempts(
    candidates: Sequence[str],
    served_slots: Sequence[tuple[str, str | None]],
    failed_slots: Sequence[tuple[str, str | None]],
    failed_backends: Sequence[str],
    author_family: str | None,
    aliases: Mapping[str, str] | None,
) -> tuple[list[str], dict[str, list[tuple[int | None, str | None]]]]:
    """Order candidates and their attempts by slot recency for one round.

    Returns the candidate order and, per candidate, the same attempt list
    :func:`_attempts_for` produced — reordered by
    :func:`slot_rotation_order`, never re-derived, so the order cannot name a
    model the runner would not select. Only slots the author's family does not
    exclude are ranked: an excluded family was never servable, so letting its
    recency decide a candidate's position would repeat a family that did serve.
    The candidate's attempt list keeps the excluded entries; the dispatch loop
    drops them and records its own reason. A candidate whose every pool model
    is quarantined in this process is ranked as its backend's bare slot, so it
    keeps its incoming priority position and the loop still reports that
    reason where priority put it.
    """
    attempts = {backend: list(_attempts_for(backend, None)) for backend in candidates}
    eligible = {
        backend: _drop_author_family(attempts[backend], author_family, aliases)[0]
        for backend in candidates
    }
    ranked_slots: list[tuple[str, str | None]] = []
    excluded_only: list[str] = []
    for backend in candidates:
        if eligible[backend]:
            ranked_slots.extend((backend, model) for _index, model in eligible[backend])
        elif not attempts[backend]:
            # Every pool model is quarantined in this process: it keeps the
            # backend's own slot so the loop still reports that reason where
            # priority put it (and the fallback notice still names it).
            ranked_slots.append((backend, None))
        else:
            # Nothing this backend offers can serve: it ranks behind every
            # servable candidate, so it can neither front the round nor be
            # reported as the rotation's preference with no pass-over reason.
            excluded_only.append(backend)
    ranking = slot_rotation_order(
        # Deduplicated: a pool that lists one model twice would otherwise give
        # that slot two positions, and the last one would move a fresh run off
        # the pool's first entry.
        list(dict.fromkeys(ranked_slots)),
        served_slots,
        failed_slots,
        failed_backends,
        aliases,
    )
    positions = {slot: pos for pos, slot in enumerate(ranking)}
    ordered_candidates = [
        *dict.fromkeys(backend for backend, _model in ranking),
        *excluded_only,
    ]
    ordered_attempts = {
        backend: sorted(
            attempts[backend],
            # An excluded attempt has no rank; the loop drops it before any
            # dispatch, so parking it after the ranked ones is enough.
            key=lambda attempt, backend=backend: positions.get(
                (backend, attempt[1]), len(positions)
            ),
        )
        for backend in ordered_candidates
    }
    return ordered_candidates, ordered_attempts


def _run_backend_once(
    backend: str,
    prompt: str,
    *,
    model_index: int | None,
    mode: str,
    target_dir: Path,
    images: list[str] | None = None,
) -> str:
    """Run one backend's critique once and return its text, or raise.

    The single place a "run one backend" happens: the ``BACKEND_RUNNERS``
    dispatch plus the empty-output rejection. ``review_plan``'s serial
    candidate loop and the ``panel`` subcommand's parallel rounds both call
    this, so the panel reuses the existing runner path rather than adding a
    second one. ``model_index`` is preserved: ``review_plan`` passes the index
    its rotation chose, and the panel passes its slot's index (``None`` for a
    slot that left the model to the runner).

    Raises:
        llm_backends.BackendError: on empty output, or any backend failure the
            runner wrapper raises (timeout, nonzero exit, tool use, etc.).
    """
    runner = BACKEND_RUNNERS[backend]
    # Cleared before the dispatch: a backend that fails before its attempt
    # starts (image staging, command build) must not leave a follow-up skip
    # record naming the *previous* attempt's budget. `_track_backend_call`
    # fills it back in as soon as an attempt actually runs.
    llm_backends._last_attempt_timeout = None
    runner_kwargs = _filter_runner_kwargs(
        runner,
        model_index=model_index,
        mode=mode,
        target_dir=target_dir,
        images=images,
    )
    critique = runner(prompt, **runner_kwargs)
    if not critique.strip():
        prompt_bytes = len(prompt.encode("utf-8"))
        raise llm_backends.BackendError(
            f"empty output ({prompt_bytes}-byte prompt, no usable text)"
        )
    return critique


def review_plan(
    request: ReviewRequest, *, verbose: bool = False, quiet: bool = False
) -> ReviewResult:
    """Run one adversarial review of ``request.plan_text`` and return the result.

    The facade's only public entry point. Tries each candidate backend in
    priority order (or just the forced ``request.backend``, if given) until
    one succeeds. All subprocess/network effects stay delegated to the
    ``llm_backends``-backed runner wrappers in :data:`BACKEND_RUNNERS`; the
    facade prints nothing — stderr-bound diagnostics are collected in
    ``notices`` (emission order preserved) for the caller to print, and only
    when ``verbose``/not ``quiet`` says so. One exception, for the rename
    transition window only: reading a retired ``SECOND_OPINION_*`` variable
    prints :mod:`rename_transition`'s once-per-process deprecation line.

    Raises:
        NoBackendAvailableError: no backend installed and none forced.
        UnknownBackendError: the forced backend is not on PATH.
        ModelIndexConfigError: ``model_index`` needs a pool that is unset, or
            is out of range — raised on the first offending candidate, before
            any runner runs.
        AllBackendsFailedError: a ``BackendError`` subclass, raised when every
            candidate failed (or was payload-size-ruled-out); carries the
            original exceptions on ``errors`` and the pre-exhaustion
            diagnostics on ``notices``.
    """
    images = request.images
    # Author-family exclusion: resolved once, here, so every later decision
    # (candidate prefilter, pin refusal, attempt filtering, label) reads the
    # same answer. A routing mode (``auto``) is refused before anything is
    # parsed or probed: it is a static argument error, not a machine-config one.
    # A malformed alias mapping is a configuration error, so it is
    # parsed only when a family is actually needed: --author-model always needs
    # one, and so does a rotating review, whose order is by family recency (see
    # the `_family_aliases()` call below). An unkeyed or pinned review never
    # reads the mapping, so an unusable one cannot break it.
    family_aliases: dict[str, str] = {}
    author_family: str | None = None
    if request.author_model is not None:
        _refuse_routing_mode_author(request.author_model)
        family_aliases = _family_aliases()
        author_family = _family_of(request.author_model, family_aliases)
    if request.rotation_history is not None and request.model_index is not None:
        raise ReviewError(
            "backend rotation and --model-index are mutually exclusive: an "
            "index pins the pool entry, so it opts out of rotation",
            outcome=ReviewOutcome.INVALID_REQUEST,
        )
    if images and request.diff:
        raise ReviewError(
            "images and --diff are mutually exclusive: image review is "
            "text-only, a diff review is grounded code review",
            outcome=ReviewOutcome.INVALID_REQUEST,
        )
    mode = "text-only" if (request.text_only or images) else "grounded"

    resolved_images: tuple[str, ...] = ()
    if images:
        resolved_images = tuple(str(Path(p).expanduser().resolve()) for p in images)
        try:
            llm_backends.validate_images(list(resolved_images))
        except llm_backends.ImageValidationError as exc:
            raise ImageInputError(str(exc)) from exc

    image_capable = set(llm_backends.image_capable_backends()) if images else None

    if request.backend:
        candidates = _split_backend_list(request.backend)
        if images and len(candidates) == 1 and candidates[0] not in image_capable:
            # A forced single backend with no headless image flag is a static
            # capability fact, reported before (and regardless of) PATH state.
            raise ImageSupportError(
                f"{candidates[0]} cannot accept image input: no headless image flag"
            )
        if len(candidates) == 1 and not shutil.which(candidates[0]):
            # Single-name run: exactly today's contract — a strict pre-check,
            # no fallback. A multi-entry list skips a missing install lazily
            # (see the per-candidate check below).
            raise UnknownBackendError(f"{candidates[0]} not found on PATH")
    else:
        installed = [b for b in available_backends() if b in BACKEND_RUNNERS]
        candidates = [b for b in installed if b not in request.exclude_backends]
        if not candidates:
            excluded = (
                f" (excluded: {', '.join(request.exclude_backends)})"
                if request.exclude_backends
                else ""
            )
            raise NoBackendAvailableError(
                "no backend available"
                + excluded
                + " — install one of: "
                + ", ".join(BACKEND_PRIORITY),
                outcome=(
                    ReviewOutcome.EXCLUDED if installed else ReviewOutcome.NO_BACKEND
                ),
            )

    notices: list[str] = []
    target_dir = (request.target_dir or Path.cwd()).resolve()

    # Image-capability filter (before the isolation-eligibility filter, so a
    # forced single-name capability error already fired above and a list/
    # priority selection drops non-capable entries with a recorded reason).
    image_dropped: list[str] = []
    if images:
        pre_image = list(candidates)
        candidates = [b for b in candidates if b in image_capable]
        image_dropped = [b for b in pre_image if b not in image_capable]
        if not candidates:
            raise NoBackendAvailableError(
                "no image-capable backend available — "
                + "; ".join(f"{b}: no headless image flag" for b in image_dropped)
                + " (not falling back to text-only)",
                outcome=ReviewOutcome.IMAGE_CAPABILITY,
            )
        for b in image_dropped:
            notices.append(
                f"[adversarial_review] {b} cannot accept image input "
                "(no headless image flag) — skipped"
            )
    # Filter candidates against the per-mode eligibility view before dispatch.
    # Grounded mode can re-enable reach that text-only vendor flags remove;
    # either mode can depend on OS containment whose required binds may fail,
    # a listening vendor daemon, or backend credential constraints.
    # build_isolated_command raises IsolationError for those conditions, a
    # capability failure rather than a BackendError, so the attempt loop below
    # would let it escape instead of falling through.
    #
    # Keep missing installs in the list so the loop emits its existing
    # "not found on PATH" notice; only installed but ineligible backends drop.
    report = llm_backends.eligibility_report(
        mode=mode, target_dir=target_dir if mode == "grounded" else None
    )

    def _isolation_outcome(backends: list[str]) -> ReviewOutcome:
        """ISOLATION, or NO_SANDBOX for a grounded --diff review whose only
        dropped candidates lack a working OS sandbox (typed cause, not text)."""
        if (
            request.diff
            and mode == "grounded"
            and backends
            and all(
                report.get(b, {}).get("cause")
                is llm_backends.EligibilityCause.NO_SANDBOX
                for b in backends
            )
        ):
            return ReviewOutcome.NO_SANDBOX
        return ReviewOutcome.ISOLATION

    pre_filter = list(candidates)
    dropped = [
        b
        for b in candidates
        if report.get(b, {}).get("present") is True
        and report.get(b, {}).get("eligible") is False
    ]
    candidates = [b for b in candidates if b not in dropped]
    isolation_outcome = _isolation_outcome(dropped)
    if request.backend and len(pre_filter) == 1 and not candidates:
        # Strict single-name contract: a forced backend that cannot meet the
        # selected mode's isolation requirements fails with the reason.
        reason = report.get(pre_filter[0], {}).get("reason", "unknown")
        raise ReviewError(
            f"{pre_filter[0]} is not eligible for {mode} review — {reason}",
            outcome=isolation_outcome,
        )
    if not candidates:
        retry = (
            " — retry with --text-only"
            if mode == "grounded" and not request.diff
            else ""
        )
        reasons = [
            f"{b}: {report.get(b, {}).get('reason', 'unknown')}" for b in pre_filter
        ] + [f"{b}: no headless image flag" for b in image_dropped]
        raise NoBackendAvailableError(
            f"no backend is eligible for {mode} review — " + "; ".join(reasons) + retry,
            outcome=isolation_outcome,
        )
    for b in dropped:
        notices.append(
            f"[adversarial_review] {b} not eligible for {mode} review "
            f"({report.get(b, {}).get('reason', 'unknown')}) — skipped"
        )
    # Author-family exclusion is decided per candidate inside the dispatch
    # loop, at the same point the runner would select the model, and only for
    # priority-order selection: a --model-index pin runs the named model
    # unchanged.
    #
    # `family_excluded` collects the family-side reasons; they never enter
    # `passed_over`, `failed_backends` or `size_rule_outs`, and they enter
    # `failures` only as the `_family_failure_note` line, so the all-ruled-out-
    # by-payload-size comparison below keeps its meaning.
    family_excluded: list[str] = []
    rotating = request.rotation_history is not None and not request.backend
    attempts_by_backend: dict[str, list[tuple[int | None, str | None]]] = {}
    if rotating:
        if request.author_model is None:
            # Rotation orders by family recency, so the alias map can change
            # its decision with no --author-model in play: parse it here too,
            # rather than only where exclusion needs it.
            family_aliases = _family_aliases()
        candidates, attempts_by_backend = _rotated_attempts(
            candidates,
            request.rotation_served_slots,
            request.rotation_failed_slots,
            request.rotation_failed,
            author_family,
            family_aliases,
        )
    # One reason per backend the loop moves past, for the rotation fallback
    # report; `failures` also holds pool-model skips inside a backend that
    # went on to serve, so it is not reused verbatim.
    passed_over: list[str] = []
    # The backends a *dispatch* was attempted against and none answered, in
    # pass-over order — what the run's demotion history records. Candidates
    # skipped before any subprocess ran (payload-size rule-outs, an
    # all-quarantined pool, a missing install) are deliberately absent: they
    # cost nothing to re-check, and each is a fact about this prompt or this
    # process that a later round can outgrow. `round_failed_slots` is the same
    # fact one level finer, so a later round demotes one pool model rather
    # than a whole backend.
    failed_backends: list[str] = []
    round_failed_slots: list[tuple[str, str | None]] = []
    quota_cooled: list[str] = []
    # The two facts the final outcome needs that no list above records.
    dispatched = False
    pool_quarantined = False
    # Typed retry causes recorded per attempt; never derived from error text.
    saw_tool_denied = False
    saw_timeout = False
    saw_timeout_ceiling = False

    # A diff is code, not a plan: its context lines can look like the
    # review-debris headings sanitize_plan_text strips, so leave it whole.
    if request.diff:
        plan_text, bytes_saved = request.plan_text, 0
    else:
        plan_text, bytes_saved = sanitize_plan_text(request.plan_text)
    if bytes_saved > 0:
        notices.append(
            f"[adversarial_review] stripped inline review debris from plan ({bytes_saved} bytes saved)"
        )
    prompt = build_prompt(
        plan_text,
        request.focus_hints,
        grounded=(mode == "grounded"),
        diff=request.diff,
        images=resolved_images,
        spec_text=request.spec_text,
    )
    prompt_bytes = len(prompt.encode("utf-8"))
    failures: list[str] = []
    caught: list[BackendError] = []
    size_rule_outs: list[llm_backends.BackendPayloadSizeError] = []

    if prompt_bytes > llm_backends.GLOBAL_MAX_PROMPT_BYTES:
        for backend in candidates:
            exc = llm_backends.BackendPayloadSizeError(
                f"prompt size ({prompt_bytes} bytes) exceeds command-line argument limit "
                f"({llm_backends.GLOBAL_MAX_PROMPT_BYTES} bytes)"
            )
            size_rule_outs.append(exc)
            caught.append(exc)
            failures.append(f"{backend}: {exc}")
        for backend in dict.fromkeys(quota_cooled):
            reason = f"{backend}: quota cooldown"
            if reason not in failures:
                failures.append(reason)
        raise AllBackendsFailedError(
            f"all backends ruled out by payload size ({prompt_bytes} bytes) — "
            + "; ".join(failures),
            failures=tuple(failures),
            errors=tuple(caught),
            size_rule_out=True,
            outcome=ReviewOutcome.PAYLOAD_SIZE,
            prompt_bytes=prompt_bytes,
            notices=tuple(notices),
        )

    for candidate_index, backend in enumerate(candidates, 1):
        if request.backend and not shutil.which(backend):
            # (A single forced name was already checked above, so this is a list
            # even when the filters left one entry of it.) List-mode entry missing on PATH: a list is a fallback order,
            # so a missing install is a skipped candidate with a notice
            # naming it — not the strict single-name config error. Still
            # recorded as that candidate's failure so exhaustion reports
            # every entry, and a run with at least one installed entry
            # proceeds to it.
            skipped = UnknownBackendError(f"{backend} not found on PATH")
            caught.append(skipped)
            if verbose:
                notices.append(f"[adversarial_review] {skipped} — skipped")
            failures.append(f"{backend}: {skipped}")
            continue
        # Family exclusion is deliberately confined to priority-order
        # selection: --model-index (and a single-model override) names the
        # reviewer, and both keep their exact previous meaning. The header
        # still prints the author family, so the caller can see it.
        filter_family = author_family if request.model_index is None else None
        attempts_all = (
            list(attempts_by_backend[backend])
            if rotating
            else list(_attempts_for(backend, request.model_index))
        )
        attempts, family_dropped_models = _drop_author_family(
            attempts_all, filter_family, family_aliases
        )
        if request.model_index is not None:
            err = _validate_model_index(backend, request.model_index, os.environ)
            if err:
                raise ModelIndexConfigError(err)
        if not attempts_all:
            # Every pool model already quarantined in this process: name the
            # backend instead of passing over it silently.
            reason = f"{backend}: every pool model quarantined"
            failures.append(reason)
            passed_over.append(reason)
            pool_quarantined = True
            continue
        if not attempts:
            # Family exclusion emptied this candidate's list: nothing was
            # dispatched, so it is a configuration fact rather than a failure
            # among the backends that were tried.
            named = ", ".join(
                m or "the backend's default" for m in family_dropped_models
            )
            family_excluded.append(f"{backend} ({named})")
            continue
        remaining = llm_backends._quota_cooldown_remaining_seconds(backend)
        if remaining > 0:
            quota_cooled.append(backend)
            model = attempts[0][1] if attempts else None
            reason = f"{backend}: quota cooldown ({remaining}s remaining)"
            passed_over.append(reason)
            failures.append(reason)
            if verbose:
                notices.append(f"[adversarial_review] {reason}")
            _log_quota_cooldown_skip(
                backend,
                model,
                prompt_bytes,
                mode=mode,
            )
            continue
        if backend == "pi" and prompt_bytes > llm_backends.PI_MAX_PROMPT_BYTES:
            exc = llm_backends.BackendPayloadSizeError(
                f"prompt size ({prompt_bytes} bytes) exceeds pi limit "
                f"({llm_backends.PI_MAX_PROMPT_BYTES} bytes); pi's opencode-go gateway "
                f"has stalled on larger payloads (intermittently, as of 2026-11)"
            )
            size_rule_outs.append(exc)
            caught.append(exc)
            if verbose:
                notices.append(
                    f"[adversarial_review] "
                    f"{backend_label(backend, model=attempts[0][1])} skipped: {exc}"
                )
            failures.append(f"{backend}: {exc}")
            passed_over.append(f"{backend}: {exc}")
            continue

        attempt_pos = 0
        last_skip: BackendError | None = None
        while attempt_pos < len(attempts):
            model_index, model = attempts[attempt_pos]
            attempt_pos += 1
            choice_notice = _pool_choice_notice(backend, model_index)
            if verbose and choice_notice is not None:
                notices.append(choice_notice)
            if model_index is not None:
                err = _validate_model_index(backend, model_index, os.environ)
                if err:
                    raise ModelIndexConfigError(err)
            # Absent-config announcement (decided 2026-09-03): emitted at the
            # dispatch point — never inside the model-resolution helpers — so
            # --help, validation, and pre-flight paths stay silent, and only a
            # backend actually about to run can announce its default fallback.
            if not quiet and _absent_pool_config(backend):
                notices.append(_default_fallback_notice(backend))
            try:
                with cli_common.timing_span(
                    "backend", backend=backend, candidate=candidate_index
                ):
                    critique = _run_backend_once(
                        backend,
                        prompt,
                        model_index=model_index,
                        mode=mode,
                        target_dir=target_dir,
                        images=list(resolved_images) if resolved_images else None,
                    )
            except BackendError as exc:
                if not isinstance(exc, llm_backends.BackendPayloadSizeError):
                    dispatched = True
                if isinstance(exc, llm_backends.BackendQuotaError):
                    reason = f"{backend}: quota exhausted"
                    passed_over.append(reason)
                    caught.append(exc)
                    failures.append(reason)
                    if verbose:
                        notices.append(f"[adversarial_review] {reason}")
                    break
                # A timeout is a budget problem, not an outage: name the env
                # var that raises the budget and the hard ceiling, so the next
                # reader doesn't misdiagnose a slow backend as a dead one
                # (2026-09-03: exactly that misread cost a debugging session).
                hint = ""
                if isinstance(exc, llm_backends.BackendTimeoutError):
                    if exc.stalled:
                        # A silent output stall is a liveness failure, not a
                        # budget problem (the message already says "stalled ...
                        # with no output", and the opencode runner already
                        # retried): raising the budget would not help.
                        hint = " — a silent output stall, not a slow run"
                    else:
                        effective = _resolve_timeout(
                            f"ADVERSARIAL_REVIEW_{backend.upper()}_TIMEOUT_SECONDS",
                            default=_default_timeout_for(backend, mode),
                        )
                        if effective >= _MAX_BACKEND_TIMEOUT_SECONDS:
                            saw_timeout_ceiling = True
                            if mode == "grounded":
                                if request.diff:
                                    hint = (
                                        f" — timed out at the {_MAX_BACKEND_TIMEOUT_SECONDS}s "
                                        "ceiling; grounded reviews read the codebase — "
                                        "narrow the diff scope (--diff-path) rather than "
                                        "dropping to --text-only, which would unground "
                                        "the review"
                                    )
                                else:
                                    hint = (
                                        f" — timed out at the {_MAX_BACKEND_TIMEOUT_SECONDS}s "
                                        "ceiling; grounded reviews read the codebase — "
                                        "retry with --text-only or narrow the scope"
                                    )
                            else:
                                hint = (
                                    f" — timed out at the {_MAX_BACKEND_TIMEOUT_SECONDS}s "
                                    "ceiling — retry with a split or trimmed plan"
                                )
                        else:
                            saw_timeout = True
                            hint = (
                                f" — raise ADVERSARIAL_REVIEW_{backend.upper()}_TIMEOUT_SECONDS "
                                f"(currently {effective}s, hard ceiling "
                                f"{_MAX_BACKEND_TIMEOUT_SECONDS}s) to allow longer runs"
                            )
                            if mode == "grounded":
                                hint += " (a grounded, codebase-reading review)"
                if isinstance(exc, llm_backends.BackendToolPermissionDeniedError):
                    saw_tool_denied = True
                    # A grounded run whose tool use was auto-denied produced no
                    # output. llm_backends already stripped the backend's own
                    # dangerous --dangerously-skip-permissions hint (it would
                    # break this critic's read-only isolation); point the user
                    # at the safe alternative instead of loosening permissions.
                    hint = (
                        " — retry with --text-only (the grounded critique's tool "
                        "use was auto-denied; do not loosen permissions)"
                    )
                if _pool_skip_condition(backend, exc) and model_index is not None:
                    # A skip-to-next-model condition (tool-call-instead-of-text
                    # reply, or opencode's "Model access is disabled"): the
                    # round moves to the next pool model instead of failing,
                    # and the pair is quarantined for the process — a dead
                    # entry would be re-selected for the very next request
                    # otherwise. When the caller pinned the attempt with an
                    # explicit --model-index, the attempt list holds only that
                    # entry, so extend it with the pool entries after the pin
                    # (unseen, unquarantined) for the round to actually skip;
                    # an unpinned pool attempt already has its remaining
                    # entries listed. A single-model override never lands
                    # here: its attempt has model_index None, so the strict
                    # contract holds — the caller named the model.
                    if model is not None:
                        _UNFIT_MODELS.add((backend, model))
                    round_failed_slots.append((backend, model))
                    if request.model_index is not None:
                        pool_var, _ = _POOL_ENV_VARS[backend]
                        pool = _parse_pool(pool_var, os.environ)
                        seen = {m for _, m in attempts}
                        attempts.extend(
                            (i, m)
                            for i, m in enumerate(pool)
                            if i > model_index
                            and (backend, m) not in _UNFIT_MODELS
                            and m not in seen
                        )
                    caught.append(exc)
                    if verbose:
                        notices.append(
                            f"[adversarial_review] "
                            f"{backend_label(backend, model=model)} "
                            f"failed: {exc} — skipping to next pool model"
                        )
                    failures.append(f"{backend}: {exc} (skipped to next pool model)")
                    _log_pool_skip(backend, model, exc, prompt_bytes, mode=mode)
                    last_skip = exc
                    continue
                # A size rule-out is a fact about this prompt, not a backend
                # that has gone bad: it is reported and counted as a rule-out,
                # and deliberately left undemoted so a slimmed plan still
                # reaches that backend first next round.
                ruled_out = isinstance(exc, llm_backends.BackendPayloadSizeError)
                if ruled_out:
                    size_rule_outs.append(exc)
                caught.append(exc)
                if verbose:
                    notices.append(
                        f"[adversarial_review] "
                        f"{backend_label(backend, model=model)} "
                        f"failed: {exc}{hint}"
                    )
                failures.append(f"{backend}: {exc}{hint}")
                passed_over.append(f"{backend}: {exc}{hint}")
                if not ruled_out:
                    failed_backends.append(backend)
                    round_failed_slots.append((backend, model))
                break
            # A skip parked fallback_reason for the next attempt; on success
            # that attempt consumed it (real runners) or never got it (mocks)
            # — reset so a parked value can never leak past this candidate.
            llm_backends._pending_fallback_reason = None
            if rotating and backend != candidates[0] and not quiet:
                notices.append(
                    f"[adversarial_review] rotation preferred {candidates[0]}; "
                    f"served by {backend} after: " + "; ".join(passed_over)
                )
            return ReviewResult(
                backend_label=backend_label(backend, model=model)
                + _family_label_suffix(author_family, model, family_aliases),
                response_text=critique,
                bytes_saved=bytes_saved,
                notices=tuple(notices),
                backend=backend,
                failed_backends=tuple(failed_backends),
                served_slot=(backend, model),
                failed_slots=tuple(round_failed_slots),
            )
        else:
            # Every attempt was a pool-skip: the loop ran out without a
            # `break`, so the last skip is this backend's reason.
            if last_skip is not None:
                passed_over.append(f"{backend}: {last_skip}")
                # Every pool entry was dispatched and none produced a critique.
                failed_backends.append(backend)
        # The candidate's attempts ended (break or exhausted) with no further
        # call this chain: drop any parked skip reason before the next
        # candidate's first attempt inherits it as its own fallback cause.
        llm_backends._pending_fallback_reason = None

    if quota_cooled and len(quota_cooled) == len(candidates):
        raise AllBackendsFailedError(
            "all candidate backends are in quota cooldown — " + "; ".join(quota_cooled),
            failures=tuple(),
            errors=tuple(),
            notices=tuple(notices),
            failed_backends=tuple(),
            failed_slots=tuple(),
            outcome=ReviewOutcome.QUOTA_COOLDOWN,
        )

    # "No reviewer of another family exists" is its own condition, and it is
    # the one the acceptance criteria name: nothing was dispatched, nothing was
    # size-ruled-out, nothing was quarantined, and family exclusion accounts
    # for every candidate that was reached. Any other mix — a real failure, a
    # quarantine, a size rule-out — keeps the generic error below, whose
    # `_family_failure_note` line still names the family.
    if (
        author_family is not None
        and family_excluded
        and len(family_excluded) == len(candidates)
        and not caught
        and not failures
        and not size_rule_outs
    ):
        raise NoBackendAvailableError(
            f"every configured model is the author's family: {author_family} — "
            + "; ".join(family_excluded),
            outcome=ReviewOutcome.AUTHOR_FAMILY,
        )
    family_note = _family_failure_note(family_excluded, author_family)
    if family_note is not None:
        failures.append(family_note)
    # The denominator is the candidates that could actually be dispatched:
    # a candidate the author's family excluded never reaches the size check, so
    # counting it would hide the "everything left is too large" diagnostic that
    # tells a diff review to split the prompt.
    dispatchable = len(candidates) - len(family_excluded)
    if size_rule_outs and len(size_rule_outs) == dispatchable:
        raise AllBackendsFailedError(
            f"all backends ruled out by payload size ({prompt_bytes} bytes) — "
            + "; ".join(failures),
            failures=tuple(failures),
            errors=tuple(caught),
            size_rule_out=True,
            outcome=ReviewOutcome.PAYLOAD_SIZE,
            prompt_bytes=prompt_bytes,
            notices=tuple(notices),
        )
    # First match wins. A held-back candidate (the first three) outranks a real
    # failure elsewhere: it could still answer, so the caller must not fall back
    # yet. An ineligible one never could, so it explains the result only when
    # nothing was dispatched. With none of these, nothing was installed.
    outcome = next(
        (
            candidate_outcome
            for candidate_outcome, applies in (
                (ReviewOutcome.PAYLOAD_SIZE, size_rule_outs),
                (ReviewOutcome.QUOTA_COOLDOWN, quota_cooled),
                (ReviewOutcome.QUARANTINED, pool_quarantined),
                (ReviewOutcome.ELIGIBLE_EXHAUSTED, dispatched),
                (isolation_outcome, dropped),
                (ReviewOutcome.IMAGE_CAPABILITY, image_dropped),
                (ReviewOutcome.AUTHOR_FAMILY, family_excluded),
            )
            if applies
        ),
        ReviewOutcome.NO_BACKEND,
    )
    # A plan review that would otherwise be eligible-exhausted names the one
    # retry its recorded typed causes call for; a --diff review keeps the
    # fallback outcome review-diff relies on.
    if outcome is ReviewOutcome.ELIGIBLE_EXHAUSTED and not request.diff:
        if saw_tool_denied:
            outcome = ReviewOutcome.TOOL_DENIED
        elif saw_timeout:
            outcome = ReviewOutcome.TIMEOUT
        elif saw_timeout_ceiling:
            outcome = ReviewOutcome.TIMEOUT_CEILING
    raise AllBackendsFailedError(
        ("all backends failed — " if dispatched else "no backend could be tried — ")
        + "; ".join(failures),
        failures=tuple(failures),
        errors=tuple(caught),
        size_rule_out=False,
        prompt_bytes=prompt_bytes,
        notices=tuple(notices),
        failed_backends=tuple(failed_backends),
        failed_slots=tuple(round_failed_slots),
        outcome=outcome,
    )


_OUTPUT_LOCK_REFUSAL = (
    "another adversarial_review.py run is writing the same output file; the two "
    "outputs would overwrite each other — capture each call in its own file "
    "(mktemp), never a fixed name shared with other runs"
)

_OUTPUT_TAMPERED_WARNING = (
    "[adversarial_review] warning: another process wrote to this run's output file "
    "while it ran — the file is shared; capture each call in its own file (mktemp)"
)


def _lock_output_file(stream: TextIO) -> int | None:
    """Take an exclusive lock on ``stream`` when it is a regular file.

    Parallel callers that redirect ``review`` into one fixed file (``> r1.txt``)
    splice each other's critiques: each redirect truncates at open, every
    process writes at its own offset, and the last to finish overwrites only
    the head of a longer earlier critique. The shell's truncation happens
    before this process starts, so it cannot be prevented here — but a second
    live run on the same file can be refused before it reaches a backend.

    ``flock`` conflicts between separate open file descriptions of one inode
    (two shell redirects) and is released when the process exits. Returns the
    locked fd, or ``None`` when ``stream`` is not a regular file (a pipe, a
    tty, ``/dev/null``, or a stream with no fd at all). Dies when another
    process already holds the lock.
    """
    try:
        fd = stream.fileno()
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
    except (AttributeError, OSError, ValueError):
        # io.UnsupportedOperation (no fd) is an OSError and a ValueError.
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        die(_OUTPUT_LOCK_REFUSAL, outcome=ReviewOutcome.OUTPUT_LOCKED)
    except OSError:
        # A filesystem without flock support: no detection, same as before.
        return None
    return fd


def _warn_if_output_tampered(fd: int | None) -> bool:
    """Warn on stderr when another process changed this run's output file.

    Called just before the critique is printed. After flushing, this process's
    own write offset and the file's size agree unless something else
    truncated the file or wrote into it — e.g. a refused run's ``2>&1``
    refusal. A truncation of a still-empty file, or a write after this check,
    is not visible; per-call output files are the guarantee, this only flags
    a collision it can see. An append-mode fd (a shell ``>>``) is skipped: its
    offset starts at 0 on a non-empty file, and every write lands at the end
    anyway, so nothing can be spliced into the middle of it.

    Returns True when tampering was seen, so the caller can trim any foreign
    bytes left past its own output (:func:`_trim_foreign_tail`).
    """
    if fd is None:
        return False
    try:
        if fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_APPEND:
            return False
        sys.stdout.flush()
        sys.stderr.flush()
        tampered = os.fstat(fd).st_size != os.lseek(fd, 0, os.SEEK_CUR)
    except OSError:
        return False
    if tampered:
        print(_OUTPUT_TAMPERED_WARNING, file=sys.stderr)
        sys.stderr.flush()
    return tampered


def _trim_foreign_tail(fd: int) -> None:
    """Cut the output file at this run's own write offset.

    Only called after :func:`_warn_if_output_tampered` saw another writer: a
    refused run's refusal can be longer than this run's whole output, and
    without the trim its tail would survive past the critique — the splice
    this guard exists to stop. This run still holds the lock, so no other
    ``adversarial_review.py`` run is writing here.
    """
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        os.ftruncate(fd, os.lseek(fd, 0, os.SEEK_CUR))
    except OSError:
        return


def _run_review(args: argparse.Namespace) -> None:
    """Run ``review``: get one critique from the priority-selected backend,
    rotated per run key (see :func:`slot_rotation_order`).

    Thin argv adapter over :func:`review_plan`: resolves the plan and focus
    file, builds a :class:`ReviewRequest`, prints the facade's collected
    notices, the first successful critique, and returns. Exits nonzero only
    if the facade raises (configuration error, or every candidate failed), or
    when stdout is a file another live run is already writing (see
    :func:`_lock_output_file`).
    """
    if not getattr(args, "prompt_only", False):
        # rename-transition: remove after the clean-break renames
        _runs_dir()  # exits while the pre-release-8 run counters are unmoved
    output_lock = _lock_output_file(sys.stdout)
    diff = getattr(args, "diff", False)
    images = tuple(getattr(args, "image", None) or ())
    plan_arg = getattr(args, "plan", None)
    if diff and plan_arg is not None:
        die(
            "--diff reviews the staged diff; do not also pass a plan",
            outcome=ReviewOutcome.INVALID_REQUEST,
        )
    if not diff and plan_arg is None:
        die(
            "review needs a <plan-file-or-text> argument, or --diff",
            outcome=ReviewOutcome.INVALID_REQUEST,
        )
    exclude = tuple(getattr(args, "exclude_backend", None) or ())
    unknown = [b for b in exclude if b not in BACKEND_PRIORITY]
    if unknown:
        # A typo must not silently let the author's own harness review it.
        die(
            f"--exclude-backend: unknown backend {', '.join(unknown)} "
            f"(known: {', '.join(BACKEND_PRIORITY)})",
            outcome=ReviewOutcome.INVALID_REQUEST,
        )
    if exclude and args.backend:
        die(
            "--exclude-backend applies only to priority-order selection; drop --backend",
            outcome=ReviewOutcome.INVALID_REQUEST,
        )
    diff_paths = getattr(args, "diff_path", None)
    if diff_paths and not diff:
        die(
            "--diff-path only applies with --diff",
            outcome=ReviewOutcome.INVALID_REQUEST,
        )
    spec_arg = getattr(args, "spec", None)
    if spec_arg is not None and not diff:
        die("--spec only applies with --diff", outcome=ReviewOutcome.INVALID_REQUEST)
    with cli_common.timing_span("prepare"):
        if diff:
            target = getattr(args, "dir", None)
            plan_text = read_staged_diff((target or Path.cwd()).resolve(), diff_paths)
        else:
            plan_text = resolve_plan_text(plan_arg)
        spec_text = None
        if spec_arg is not None:
            spec_path = Path(spec_arg).expanduser()
            if not spec_path.is_file():
                die(
                    f"--spec not found: {spec_path}",
                    outcome=ReviewOutcome.INVALID_REQUEST,
                )
            try:
                spec_text = spec_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                die(
                    f"--spec unreadable: {spec_path}: {exc}",
                    outcome=ReviewOutcome.INVALID_REQUEST,
                )
            if not spec_text.strip():
                die(
                    f"--spec is empty: {spec_path}",
                    outcome=ReviewOutcome.INVALID_REQUEST,
                )
        focus_hints = None
        if args.focus_file:
            focus_path = Path(args.focus_file).expanduser()
            if not focus_path.is_file():
                die(
                    f"--focus-file not found: {focus_path}",
                    outcome=ReviewOutcome.INVALID_REQUEST,
                )
            raw_focus = focus_path.read_text(encoding="utf-8")
            raw_bytes = raw_focus.encode("utf-8")
            if len(raw_bytes) > MAX_FOCUS_FILE_BYTES:
                truncated = raw_bytes[:MAX_FOCUS_FILE_BYTES].decode(
                    "utf-8", errors="ignore"
                )
                actual_truncated_bytes = len(truncated.encode("utf-8"))
                print(
                    failure_contract.redact_markers(
                        f"[adversarial_review] warning: --focus-file '{args.focus_file}' "
                        f"exceeds {MAX_FOCUS_FILE_BYTES} bytes; truncated to "
                        f"{actual_truncated_bytes} bytes",
                        "adversarial_review",
                    ),
                    file=sys.stderr,
                )
                focus_hints = truncated
            else:
                focus_hints = raw_focus
    if getattr(args, "prompt_only", False):
        # Same prompt review_plan would send, for a caller's own reviewer
        # (e.g. a same-model subagent fallback). No backend, no round spent.
        # The facade's own diff+images check never runs on this path, so the
        # mutual exclusion is re-asserted here.
        if images and diff:
            die(
                "--image is a text-only visual review; do not combine it with --diff",
                outcome=ReviewOutcome.INVALID_REQUEST,
            )
        if not diff:
            plan_text, _ = sanitize_plan_text(plan_text)
        print(
            build_prompt(
                plan_text,
                focus_hints,
                grounded=not getattr(args, "text_only", False),
                diff=diff,
                images=images,
                spec_text=spec_text,
            ),
            end="",
        )
        return
    # Round-cap enforcement: the (MAX_ROUNDS+1)-th *successful* review for this
    # run is refused. Keyed by --run-id or the resolved plan-file path; the
    # --allow-extra-round flag lifts it. Failed reviews (backend outage) do not
    # consume a round, so a flaky backend can be retried without the override.
    key = _compute_round_key(args)
    allow_extra = getattr(args, "allow_extra_round", False)
    model_index = getattr(args, "model_index", None)
    # Backend rotation: the same run key carries which backends served earlier
    # rounds. Only priority-order selection rotates — --backend names the
    # backend and --model-index pins a pool entry, so either opts out.
    rotation_state = (
        _rotation_state_for(key)
        if key is not None and not args.backend and model_index is None
        else None
    )
    request = ReviewRequest(
        plan_text=plan_text,
        focus_hints=focus_hints,
        backend=(
            ",".join(args.backend) if isinstance(args.backend, list) else args.backend
        ),
        model_index=model_index,
        text_only=getattr(args, "text_only", False),
        target_dir=getattr(args, "dir", None),
        diff=diff,
        exclude_backends=exclude,
        images=images,
        spec_text=spec_text,
        rotation_history=rotation_state.served if rotation_state else None,
        rotation_failed=rotation_state.failed if rotation_state else (),
        rotation_served_slots=(rotation_state.served_slots if rotation_state else ()),
        rotation_failed_slots=(rotation_state.failed_slots if rotation_state else ()),
        author_model=getattr(args, "author_model", None),
    )
    if key is not None and not allow_extra:
        _refuse_if_cap_reached(key)
    verbose = getattr(args, "verbose", False)
    quiet = getattr(args, "quiet", False)
    try:
        result = review_plan(request, verbose=verbose, quiet=quiet)
    except AllBackendsFailedError as exc:
        for notice in exc.notices:
            print(
                failure_contract.redact_markers(notice, "adversarial_review"),
                file=sys.stderr,
            )
        # Every candidate failed, so no round is consumed and no backend is
        # recorded as serving — but the retry should not re-pay the backends
        # (or the pool models) that were actually dispatched and could not
        # answer.
        _record_failures_best_effort(key, exc.failed_backends, exc.failed_slots)
        die(str(exc), outcome=exc.outcome)
    except ReviewError as exc:
        die(str(exc), outcome=exc.outcome)
    # Record a successful review against the cap now that one was produced —
    # unless another process disturbed this run's output file: the warning
    # tells the caller to rerun the round, so it must not spend one. A
    # disturbed round still records its failed backends: the re-run would
    # otherwise front exactly the same ones again.
    tampered = _warn_if_output_tampered(output_lock)
    if key is not None and tampered:
        _record_failures_best_effort(key, result.failed_backends, result.failed_slots)
    elif key is not None:
        try:
            _record_successful_review(
                key,
                result.backend,
                count=not allow_extra,
                failed=result.failed_backends,
                served_slot=result.served_slot,
                failed_slots=result.failed_slots,
            )
        except OSError as exc:
            # The critique already came back: losing it to a state-write
            # failure would cost a real backend call. Say what was not
            # recorded and still print it.
            print(
                failure_contract.redact_markers(
                    f"[adversarial_review] warning: could not record this round "
                    f"({exc}); the round cap and backend rotation did not see it",
                    "adversarial_review",
                ),
                file=sys.stderr,
            )
    for notice in result.notices:
        print(
            failure_contract.redact_markers(notice, "adversarial_review"),
            file=sys.stderr,
        )
    print(f"Adversarial review via {result.backend_label}:")
    print(result.response_text)
    if tampered and output_lock is not None:
        _trim_foreign_tail(output_lock)


# ── panel mode ────────────────────────────────────────────────────────────

# Each panel backend runs in its own child process (see _spawn_worker): the
# child re-invokes this script's ``panel-worker`` subcommand, so every backend
# call goes through the same single-threaded runner llm_backends was built for
# — the panel never calls the runners from concurrent threads in one process.
_PANEL_SCRIPT = str(Path(__file__).resolve())

_PANEL_GROUNDED_TOOLS = (
    "You have read-only access to the codebase. Use your read/grep/find tools "
    "to inspect cited files and verify assumptions against real code before "
    "you answer. Never attempt to write or edit files." + "\n" + _GROUNDED_SANDBOX_NOTE
)

_PANEL_TEXT_ONLY_TOOLS = (
    "Respond in plain prose only: you have no tools, so never emit tool-call "
    "markup (XML like <tool_calls>, JSON tool-call blocks, or fenced tool "
    "invocations) — if you could not check something, say so."
)

PANEL_ROUND1_PROMPT = """\
You are one of {n} independent reviewers on a panel. Each of you receives the
same brief and answers independently before anyone sees the others' answers.

{tools}

Take a clear, specific position on the brief's questions, with reasoning. Say
"I don't know" where you don't. Do not restate the brief. Keep it under 600
words.
{focus_section}
{rejected_feedback_section}
---
{brief}
"""

PANEL_CROSS_PROMPT = """\
You are {me} on a panel. Below is your own round-1 position, then the other
reviewers' independent positions, anonymised (Reviewer A/B/…). You have not
seen their names, and they have not seen yours.

Respond in plain prose only: you have no tools. For each point where another
reviewer's position differs from or refines your own, say whether you agree,
disagree, or would refine it, and why. Where you now concede or hold, say so
explicitly. Do not restate the brief.
{rejected_feedback_section}
---
{brief}

{own}

{others}
"""

PANEL_SUMMARY_PROMPT = """\
You are the synthesizer of a panel of {n} reviewers. Below are the brief, every
reviewer's independent round-1 position, anonymised (Reviewer A/B/…), and any
round-2 cross-examination responses, in which the reviewers reacted to one
another's positions.

Respond in plain prose only: you have no tools. Produce a final summary with
exactly three sections, headed **Agreed**, **Disputed**, and **Open**:

- **Agreed** — points the reviewers converge on.
- **Disputed** — points where they diverge, and who holds which position.
- **Open** — points left unresolved or uncertain.

Where a round-2 response concedes, narrows, or withdraws that reviewer's
round-1 position, classify the point by that reviewer's latest explicit
stance: a concession can move it to **Agreed**, a withdrawal to uncertainty
can move it to **Open**, and a narrowed claim belongs under **Disputed** only
in its narrowed form. A new objection raised in a round-2 response counts as
that reviewer's position just as a round-1 point does. Where a reviewer has no
round-2 response, or is silent on a point, that reviewer's round-1 position
still stands — one reviewer conceding while another stays silent is not
agreement.

Do not restate the brief.
{rejected_feedback_section}
---
{brief}

## Round 1: independent positions

{answers}
{replies}
"""

_BACKEND_NAME_WORDS = ("codex", "agy", "pi", "opencode", "copilot")
_BACKEND_NAME_RE = re.compile(
    r"\b(" + "|".join(_BACKEND_NAME_WORDS) + r")\b", re.IGNORECASE
)


def cmd_review(args: argparse.Namespace) -> None:
    """Handle ``review``: run one review, classifying its failures.

    Failures classify via ``die`` (which raises
    ``failure_contract.FailureExit``); the CLI wrapper in :func:`main` prints
    the single footer. Anything not classified below it, including an
    unexpected exception, comes out as ``reason=unclassified`` so a caller can
    never read it as permission to fall back.
    """
    try:
        _run_review(args)
    except llm_backends.IsolationError as exc:
        die(str(exc), outcome=ReviewOutcome.ISOLATION)


def _redact_backend_identity(text: str) -> str:
    """Redact backend names (word-boundary, case-insensitive) from ``text``.

    Round-2 prompts embed round-1 answers; a backend that signs its answer
    "— Codex CLI" or quotes another backend by name must not have that
    identity forwarded to a different backend. Word-boundary replacement
    avoids corrupting ordinary words that merely contain the substring
    ("pipeline", "spigot").
    """
    return _BACKEND_NAME_RE.sub("[redacted]", text)


def _panel_letter(index: int) -> str:
    """Return the Reviewer letter for a panelist at ``index`` (A, B, C, …)."""
    return chr(ord("A") + index)


PanelSlot = tuple[str, int | None]
"""One panelist's dispatch target: ``(backend, model_index)``.

A panelist is a *slot*, not a backend, so one backend's pool can seat several
panelists — the only shape that gives a single-backend machine a multi-family
panel. ``model_index`` is the pool index :func:`_attempts_for` named, or
``None`` when the roster left the model to the runner (an explicit
``--backends`` roster, which keeps its pre-slot meaning: that backend's
configured model, pool[0] or its single-model override).
"""


def _uncooled_panel_backends(backends: Sequence[str]) -> list[str]:
    """Drop backends that are inside the shared quota cooldown."""
    return [
        backend
        for backend in dict.fromkeys(backends)
        if llm_backends._quota_cooldown_remaining_seconds(backend) <= 0
    ]


def _panel_slots(
    backends: Sequence[str],
    author_family: str | None,
    aliases: Mapping[str, str],
    *,
    one_per_backend: bool,
) -> list[PanelSlot]:
    """Build a panel roster from ``backends``, dropping the author's family.

    ``one_per_backend`` is the explicit ``--backends`` roster: one slot per
    named backend, on whatever model its runner would pick, which is what that
    flag has always meant — its models are still filtered, so a backend whose
    every configured model resolves to the author's family is dropped, while a
    pool holding one non-author family keeps the backend (the runner's
    attempt loop walks past the excluded entries, as ``review`` does).

    Otherwise the roster is one slot per distinct model family, in backend
    priority order then pool index, which is the whole point of seeding a
    panel from slots: several pool entries of one backend can each seat a
    reviewer when their families differ. A slot whose model resolves to no
    family is its own family, the same rule :func:`slot_rotation_order`
    applies, so such a slot still seats one panelist rather than vanishing —
    keyed by ``(backend, model)`` and not by index, so a pool that lists the
    same id twice seats one panelist rather than two seats of one model.

    Reuses :func:`_attempts_for` for the slot list and :func:`_drop_author_family`
    for the exclusion, so the roster can never name a model or a family
    decision those two disagree with.
    """
    slots: list[PanelSlot] = []
    seen_families: set[object] = set()
    for backend in backends:
        kept, _dropped = _drop_author_family(
            _attempts_for(backend, None), author_family, aliases
        )
        if not kept:
            continue
        if one_per_backend:
            # "Whatever this backend's runner would pick" — unless exclusion
            # moved that off pool[0], in which case the slot pins the first
            # kept model: an unpinned slot resolves pool[0] again and would
            # dispatch exactly the family that was just dropped.
            index = kept[0][0]
            slots.append((backend, index or None))
            continue
        for index, model in kept:
            family = _family_of(model, aliases)
            key: object = family if family is not None else (backend, model)
            if key in seen_families:
                continue
            seen_families.add(key)
            slots.append((backend, index))
    return slots


def _panel_slot_labels(slots: Sequence[PanelSlot]) -> dict[PanelSlot, str]:
    """Name each slot for messages: the backend, qualified when it repeats.

    A backend seating one panelist is named plainly, so every failure line and
    transcript heading keeps the shape it had when a panelist was a backend. A
    backend seating several is qualified with the slot's model, because two
    lines that both said ``copilot`` would be indistinguishable.
    """
    counts: dict[str, int] = {}
    for backend, _index in slots:
        counts[backend] = counts.get(backend, 0) + 1
    labels: dict[PanelSlot, str] = {}
    for slot in slots:
        backend, index = slot
        if counts[backend] == 1:
            labels[slot] = backend
            continue
        model = _resolved_model(backend, index) or "default model"
        labels[slot] = f"{backend} ({model})"
    return labels


def _panel_families(
    slots: Sequence[PanelSlot], aliases: Mapping[str, str]
) -> list[str]:
    """The distinct resolved families in ``slots``, in roster order, labelled.

    A slot with no resolvable family is reported by name instead of being
    silently folded into another family, so the "needs 2 distinct families"
    error can never claim a family the caller cannot see.
    """
    found: list[str] = []
    for backend, index in slots:
        model = _resolved_model(backend, index)
        family = _family_of(model, aliases)
        label = (
            f"{family} ({backend})" if family is not None else f"{backend} (no family)"
        )
        if label not in found:
            found.append(label)
    return found


def _panel_round1_prompt(
    brief: str, focus_hints: str | None, *, grounded: bool, n: int
) -> str:
    tools = _PANEL_GROUNDED_TOOLS if grounded else _PANEL_TEXT_ONLY_TOOLS
    focus_section = (
        FOCUS_SECTION.format(hints=focus_hints.strip()) if focus_hints else ""
    )
    return PANEL_ROUND1_PROMPT.format(
        n=n,
        tools=tools,
        focus_section=focus_section,
        rejected_feedback_section=_rejected_feedback_policy_section(brief),
        brief=brief,
    )


def _panel_cross_prompt(brief: str, own: str, others: str, me: str) -> str:
    return PANEL_CROSS_PROMPT.format(
        brief=brief,
        own=own,
        others=others,
        me=me,
        rejected_feedback_section=_rejected_feedback_policy_section(brief),
    )


def _panel_summary_prompt(
    brief: str, answers: str, n: int, *, replies: str = ""
) -> str:
    return PANEL_SUMMARY_PROMPT.format(
        brief=brief,
        answers=answers,
        n=n,
        replies=replies,
        rejected_feedback_section=_rejected_feedback_policy_section(brief),
    )


# Rendered in place of the round-2 replies that did not fit the synthesizer's
# payload limit. The drop order is Reviewer order (lowest letter first) and the
# marker names what went, so a degraded summary is never silently the stale
# round-1-only one. The trailing status sentence overrides
# PANEL_SUMMARY_PROMPT's "an absent round-2 response leaves the round-1 position
# standing" rule, which would otherwise read an elided concession as a current
# stance; that rule sits above the data section, so the override is explicit.
_PANEL_ELISION_MARKER = (
    "### Cross-examination replies omitted\n\n"
    "[… {omitted} of {total} round-2 replies omitted to fit the synthesizer's "
    "payload limit; the lowest-lettered reviewers were dropped first "
    "({letters}). Their latest stance is unknown here: do not treat their "
    "round-1 position as their current one — this overrides the round-1-stands "
    "rule above; classify any point that depends on their latest stance as "
    "Open. …]\n\n"
)


# Rendered in place of the round-1 positions that did not fit the synthesizer's
# payload limit. Same shape and placement as the round-2 marker above, with two
# deliberate differences: it overrides PANEL_SUMMARY_PROMPT's "below are the
# brief, every reviewer's independent round-1 position" premise, which elision
# makes false; and it defers to a round-2 reply only when that reply is still
# present, since phase 2 can elide the same reviewer's reply too (in which case
# the round-2 marker already says their latest stance is unknown).
_PANEL_ROUND1_ELISION_MARKER = (
    "### Round-1 positions omitted\n\n"
    "[… {omitted} of {total} round-1 positions omitted to fit the synthesizer's "
    "payload limit; the lowest-lettered eligible reviewers were dropped first "
    "({letters}). This overrides the \"every reviewer's independent round-1 "
    'position" premise above. Their independent round-1 position is '
    "unavailable here: do not infer one for them and do not treat their "
    "absence as agreement; where such a reviewer's round-2 reply is present "
    "below, that reply is their latest explicit stance, and any point that "
    "depends on the missing round-1 position belongs under Open. …]\n\n"
)


def _fit_with_elision(
    backend: str,
    render: Callable[[list[str]], str],
    evictable: Sequence[str],
    *,
    max_drop: int,
) -> tuple[str | None, list[str]]:
    """Fit ``render``'s prompt to ``backend`` by eliding ``evictable`` items.

    ``evictable`` holds the omission candidates as Reviewer letters, already in
    eviction order (lowest letter first). ``render(dropped)`` builds the whole
    candidate prompt *including* its elision marker, so the marker is part of
    what gets measured. Returns ``(prompt, dropped)`` for the smallest drop
    level that fits, and ``(None, dropped)`` when none does — the callers decide
    whether that is fatal (phase 1 raises :class:`PanelError`) or falls back
    (phase 2 reuses the already fitted round-1-only prompt).
    """
    prompt = render([])
    if _prompt_fits(backend, prompt):
        return prompt, []
    for drop in range(1, min(max_drop, len(evictable)) + 1):
        dropped = list(evictable[:drop])
        candidate = render(dropped)
        if _prompt_fits(backend, candidate):
            return candidate, dropped
    return None, list(evictable[:max_drop])


def _round1_answers(
    round1: Mapping[str, str],
    survivors: Sequence[str],
    letters: Mapping[str, str],
    dropped: Sequence[str],
) -> str:
    """Render the round-1 positions kept after eliding ``dropped`` letters.

    The same pure function feeds the fit callback and the block phase 2 reuses,
    so the accepted drop level and the positions actually sent can never
    diverge. ``dropped`` is empty for the unelided case, which renders exactly
    the block ``_answers_block`` always produced.
    """
    kept = {letters[b]: round1[b] for b in survivors if letters[b] not in set(dropped)}
    marker = (
        _PANEL_ROUND1_ELISION_MARKER.format(
            omitted=len(dropped),
            total=len(survivors),
            letters=", ".join(dropped),
        )
        if dropped
        else ""
    )
    return f"{marker}{_answers_block(kept)}"


def _elision_notice(
    synthesizer: str,
    phase: str,
    unit: str,
    dropped_letters: Sequence[str],
    total: int,
    summary_source: str,
) -> str:
    """Record an elision in the failure list, naming what went and why.

    One construction serves both phases: ``phase`` says what overflowed
    ("round-1 positions" / "round-2 replies") and ``unit`` the counted noun
    ("positions" / "replies"), so the round-2 wording stays identical to the
    one this replaced.
    """
    return (
        f"{synthesizer} — round 2 (synthesis): prompt exceeds payload limit "
        f"with {phase}; {len(dropped_letters)} of {total} {unit} omitted "
        f"({', '.join(f'Reviewer {letter}' for letter in dropped_letters)}); "
        f"{summary_source}"
    )


def _answers_block(
    answers: Mapping[str, str],
    *,
    exclude: str | None = None,
    heading_suffix: str = "",
) -> str:
    """Render anonymised answers as ``Reviewer A/B/…`` blocks.

    Each answer's backend-name occurrences are redacted so no backend identity
    leaks into the round-2 prompt. ``heading_suffix`` marks a block that is not
    a round-1 position (``", round 2"`` for a cross-examination reply).
    """
    parts: list[str] = []
    for letter, text in answers.items():
        if exclude is not None and letter == exclude:
            continue
        parts.append(
            f"### Reviewer {letter}{heading_suffix}\n\n"
            f"{_redact_backend_identity(text)}\n"
        )
    return "\n".join(parts)


def _open_transcript(path: Path) -> tuple[TextIO, int]:
    """Open ``path`` in append mode and lock it; die if the lock fails.

    The transcript contract is append-only with an exclusive lock taken before
    anything is written — a concurrent panel must never interleave into the
    same file, and a filesystem that cannot lock is a hard error, not a silent
    unlocked append.
    """
    try:
        stream = path.open("a", encoding="utf-8")
    except OSError as exc:
        die(
            f"cannot open transcript {path}: {exc}",
            outcome=ReviewOutcome.INVALID_REQUEST,
        )
    fd = _lock_output_file(stream)
    if fd is None:
        stream.close()
        die(
            f"cannot lock transcript {path}: not a regular file or flock unavailable",
            outcome=ReviewOutcome.INVALID_REQUEST,
        )
    return stream, fd


def _append_transcript(stream: TextIO, text: str) -> None:
    """Append one block to the transcript and flush, so ``tail -f`` sees it."""
    stream.write(text)
    stream.write("\n")
    stream.flush()


class PanelError(ReviewError):
    """Panel-level failure: fewer than 2 usable backends, or no synthesis."""

    outcome = ReviewOutcome.UNCLASSIFIED


def _spawn_worker(
    slot: PanelSlot,
    prompt: str,
    *,
    text_only: bool,
    target_dir: Path,
    prompt_dir: Path,
) -> subprocess.Popen[str]:
    """Write ``prompt`` to a temp file and spawn a ``panel-worker`` child.

    Each slot's call runs as its own child process re-invoking this script's
    ``panel-worker`` subcommand, so llm_backends' single-threaded process
    tracking is never shared across concurrent calls. The child is started in
    its own session (process group) so the panel can kill it on interrupt.
    ``--model-index`` is passed only when the slot pins one: an unpinned roster
    slot must keep the runner's own configured-model resolution, which is what
    ``panel-worker`` does with no index.
    """
    backend, model_index = slot
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".md", dir=prompt_dir, delete=False, encoding="utf-8"
    ) as handle:
        handle.write(prompt)
        prompt_file = Path(handle.name)
    cmd = [
        sys.executable,
        _PANEL_SCRIPT,
        "panel-worker",
        "--backend",
        backend,
        "--prompt-file",
        str(prompt_file),
    ]
    if model_index is not None:
        cmd.extend(["--model-index", str(model_index)])
    if text_only:
        cmd.append("--text-only")
    if target_dir is not None:
        cmd.extend(["--dir", str(target_dir)])
    return subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )


def _collect_children(
    pending: dict,
) -> Iterator[tuple[object, object, str, str]]:
    """Drain ``pending`` children, yielding ``(proc, meta, stdout, stderr)`` in
    completion order.

    Reads each child's pipes incrementally so a verbose child never blocks on a
    full pipe (the panel answers are small, but a backend can ignore the word
    cap). ``pending`` maps ``Popen`` -> caller metadata (backend, role).
    """
    import select

    bufs = {proc: [bytearray(), bytearray()] for proc in pending}
    remaining = {proc: 2 for proc in pending}
    fdmap: dict[int, tuple[object, int]] = {}
    for proc in pending:
        fdmap[proc.stdout.fileno()] = (proc, 0)
        fdmap[proc.stderr.fileno()] = (proc, 1)
    while fdmap:
        ready, _, _ = select.select(list(fdmap), [], [])
        for fd in ready:
            proc, idx = fdmap[fd]
            chunk = os.read(fd, 65536)
            if chunk:
                bufs[proc][idx].extend(chunk)
                continue
            del fdmap[fd]
            remaining[proc] -= 1
            if remaining[proc] == 0:
                proc.wait()
                out = bytes(bufs[proc][0]).decode("utf-8", "replace")
                err = bytes(bufs[proc][1]).decode("utf-8", "replace")
                yield proc, pending.pop(proc), out, err


def _prompt_limit(backend: str) -> int:
    """The payload limit for one backend's prompt (UTF-8 bytes).

    The same rule round 2 already applies: pi's own cap, everyone else's
    global cap. Measured in bytes, never characters — a plan file is mostly
    non-ASCII punctuation.
    """
    return (
        llm_backends.PI_MAX_PROMPT_BYTES
        if backend == "pi"
        else llm_backends.GLOBAL_MAX_PROMPT_BYTES
    )


def _prompt_fits(backend: str, prompt: str) -> bool:
    """True when ``prompt`` is within ``backend``'s payload limit."""
    return len(prompt.encode("utf-8")) <= _prompt_limit(backend)


# ── panel preflight: configured model vs. the backend's own catalogue ──────

_MODEL_LIST_TIMEOUT_SECONDS = 60

# backend -> argv for its model-catalogue subcommand. A backend absent here
# publishes no catalogue (codex, copilot), so a configured model there can only
# be reported as unverifiable — never silently presumed good.
_MODEL_LIST_COMMANDS: dict[str, list[str]] = {
    "agy": ["agy", "models"],
    # A plain `opencode models` starts opencode's background service, which
    # then makes text-only opencode reviews refuse.
    "opencode": ["opencode", "models", "--standalone"],
}


@dataclass(frozen=True, kw_only=True)
class _ModelCatalogue:
    """One backend's model listing, or why there is nothing to check against.

    Four outcomes in two fields plus one flag: populated ``entries`` (a
    readable catalogue), a ``detail`` with ``unrecognised`` set (the command
    ran and printed output this tool does not understand — the anomaly), a
    ``detail`` with ``unrecognised`` clear (the command could not be run, or
    printed nothing — a transient failure), and neither (the backend publishes
    no listing command at all: codex, copilot). The preflight rejects only the
    second; the third and fourth are reported as unverifiable and the panelist
    still runs, so a flaky network listing does not cost a healthy backend.
    """

    entries: frozenset[str] = frozenset()
    detail: str = ""
    unrecognised: bool = False
    thinking_levels: dict[str, frozenset[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.entries and self.detail:
            raise ValueError("a catalogue holds entries or a reason, never both")
        if self.unrecognised and not self.detail:
            raise ValueError("an unrecognised listing must say what it expected")

    @property
    def publishes(self) -> bool:
        """True when this backend's listing command is expected to exist."""
        return bool(self.entries) or bool(self.detail)


def _parse_model_catalogue(backend: str, output: str) -> _ModelCatalogue:
    """Parse one backend's listing output into matchable model identifiers.

    ``agy models`` prints ``id<TAB>Display Name`` and accepts either form as
    ``--model``; pi reads structured `~/.pi/agent/models-store.json` data and
    the runner pins its provider; ``opencode models`` prints fully qualified
    ``provider/model`` ids, which ``opencode run -m`` requires.

    Unrecognized text is ignored rather than read as a model: a status line
    (``No models available``, ``Fetching available models…``) must not become a
    catalogue entry, because a bogus catalogue flags a valid configured model as
    stale and drops that backend from the panel. For the same reason only the
    provider the pi runner pins contributes entries — an id the worker cannot
    reach is not "available".

    Nothing usable is an ``unrecognised`` result rather than an empty one, so
    the caller can tell "this listing does not parse" from "this backend
    publishes nothing", and the detail names the shape that was expected. A
    backend with no branch here raises rather than reporting a shape mismatch —
    a listing command added without a parser must fail loudly, not read as
    vendor drift.
    """
    lines = output.splitlines()
    if backend == "agy":
        try:
            catalogue = cli_common.parse_agy_model_catalogue(output)
        except cli_common.ModelCatalogueError as exc:
            return _ModelCatalogue(detail=str(exc), unrecognised=True)
        return _ModelCatalogue(entries=catalogue.entries)
    if backend == "pi":
        raise ValueError("pi uses cli_common.load_pi_model_catalogue, not table output")
    if backend == "opencode":
        entries = set()
        for line in lines:
            entry = line.strip()
            if not entry or "/" not in entry or any(c.isspace() for c in entry):
                continue
            entries.add(entry)
        if entries:
            return _ModelCatalogue(entries=frozenset(entries))
        return _ModelCatalogue(
            detail="no line matched the opencode `provider/model` listing this "
            "parser expects",
            unrecognised=True,
        )
    raise ValueError(f"no model-catalogue parser for backend {backend!r}")


def _available_models(
    backend: str,
    *,
    run_command: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> _ModelCatalogue:
    """Return ``backend``'s model catalogue, or why there is nothing to read.

    Never returns "no models are available": that would flag every configured
    model as stale. Only output that arrived and did not parse is marked
    ``unrecognised`` (the anomaly the preflight rejects). Everything else is a
    plain ``detail`` the preflight reports without rejecting the panelist — no
    listing command at all (codex, copilot), a missing binary, a nonzero exit,
    a timeout, or blank output. A transient `agy models` network failure must
    not cost a working backend its seat.

    ``detail`` names the symptom, not the command: the preflight's message
    already names the argv it tells the reader to run by hand.
    ``run_command`` is resolved at call time (default :func:`subprocess.run`) so
    a test can patch the boundary, the same shape
    :func:`cli_common.binary_version` uses.
    """
    if backend == "pi":
        try:
            pinned = str(
                llm_backends.BACKEND_ISOLATION.get("pi", {}).get("_provider") or ""
            )
            if not pinned:
                return _ModelCatalogue(
                    detail="pi has no pinned provider in the isolation descriptor",
                    unrecognised=True,
                )
            catalogue = cli_common.load_pi_model_catalogue(provider=pinned)
        except cli_common.ModelCatalogueError as exc:
            return _ModelCatalogue(detail=str(exc), unrecognised=True)
        return _ModelCatalogue(
            entries=catalogue.entries,
            thinking_levels=catalogue.thinking_levels,
        )
    cmd = _MODEL_LIST_COMMANDS.get(backend)
    if cmd is None:
        return _ModelCatalogue()
    runner = run_command if run_command is not None else subprocess.run
    try:
        result = runner(
            cmd,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=_MODEL_LIST_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return _ModelCatalogue(detail=f"the listing command failed: {exc}")
    if result.returncode != 0:
        return _ModelCatalogue(detail=f"the listing command exited {result.returncode}")
    output = result.stdout or ""
    if not output.strip():
        return _ModelCatalogue(detail="the listing command printed nothing")
    return _parse_model_catalogue(backend, output)


def _model_in_catalogue(
    model: str,
    catalogue: Set[str],
    *,
    thinking_suffix: bool = False,
    thinking_levels: Mapping[str, frozenset[str]] | None = None,
) -> bool:
    """True when ``model`` names an entry of ``catalogue``.

    Exact, case-folded match: a prefix or substring rule would let the failure
    mode this guards against pass silently (a stale ``gemini-3.1-pro-high``
    against ``gemini-3.1-pro-medium``), and would misfire on the 2026 pool ids
    (``gpt-5.6-luna`` vs ``gpt-6-luna``).

    ``thinking_suffix`` accepts the ``:<level>`` form as well, because pi honours
    one and its listing never shows it. It is off for every other backend, whose
    CLI would reject the suffixed id rather than ignore the suffix.
    """
    entry_set = frozenset(catalogue)
    shared_catalogue = cli_common.ModelCatalogue(
        entries=entry_set,
        thinking_levels=dict(thinking_levels or {}),
    )
    status, _base, _suffix = cli_common.match_model(
        model,
        shared_catalogue,
        thinking_suffix=thinking_suffix,
    )
    return status == "matched"


def _preflight_model_failures(
    slots: Sequence[PanelSlot], labels: Mapping[PanelSlot, str]
) -> list[tuple[PanelSlot, str]]:
    """Return ``(slot, reason)`` for each positively rejected panelist model.

    Each slot is checked on its *own* model, not on the backend's default: a
    family-selected panelist is a specific pool entry, so checking
    :func:`_resolved_model`'s unpinned answer would verify a model that
    panelist never dispatches. ``labels`` supplies the message name, so the
    stderr line and the returned failure line read identically. A backend's
    catalogue is listed once however many slots it seats.

    Every verdict — rejected or unverifiable — is printed to stderr the moment
    it is reached, so a slow listing later in the roster cannot hold back a
    finding already established (and round 1 has not started yet). Nothing
    here makes a model call: :func:`_probe_one_model` swallows the backend
    error this would need to classify, and a probe failure cannot distinguish
    a stale id from a timeout, a rate limit or an auth hiccup — failing a
    panel closed on those would drop healthy backends.

    Two kinds of absence, deliberately not one branch. A backend whose listing
    is unavailable — it publishes none (codex, copilot), or its command failed
    or printed nothing — is the steady-or-transient case: its model is
    unverifiable, it is reported with that reason, and it runs. A backend whose
    listing command *did* print output this tool cannot parse is an anomaly — a
    vendor format change — so it is rejected like a stale id, naming the
    catalogue that could not be read. Reading it as the first case would let a
    format change switch the stale-model guard off silently, which is the whole
    failure mode this check exists to avoid.
    """
    catalogues: dict[str, _ModelCatalogue] = {}
    rejected: list[tuple[PanelSlot, str]] = []
    for slot in slots:
        backend, index = slot
        model = _resolved_model(backend, index)
        if not model:
            continue  # nothing configured to name, so nothing to check
        label = labels[slot]
        if backend not in catalogues:
            catalogues[backend] = _available_models(backend)
        catalogue = catalogues[backend]
        if not catalogue.entries and not catalogue.unrecognised:
            unread = (
                f"the catalogue could not be read: {catalogue.detail}"
                if catalogue.detail
                else "no model catalogue is published"
            )
            print(
                failure_contract.redact_markers(
                    f"[adversarial_review] {label}: configured model {model!r} cannot "
                    f"be verified ({unread}) — run the probe action with "
                    f"backend={backend} to check it",
                    "adversarial_review",
                ),
                file=sys.stderr,
            )
            continue
        if not catalogue.entries:
            listing = _MODEL_LIST_COMMANDS.get(backend) or [backend]
            reason = (
                f"{backend}'s model catalogue could not be read "
                f"({catalogue.detail}) — configured model {model!r} is "
                f"unverified; run `{' '.join(listing)}` by hand"
            )
        elif not _model_in_catalogue(
            model,
            catalogue.entries,
            thinking_suffix=backend == "pi",
            thinking_levels=catalogue.thinking_levels,
        ):
            pool_var, single_var = _POOL_ENV_VARS[backend]
            pin_var = pool_var if index is not None else single_var
            reason = (
                f"configured model {model!r} is not in {backend}'s currently "
                f"available models — pin a current id with {pin_var}"
            )
        else:
            continue
        print(
            failure_contract.redact_markers(
                f"[adversarial_review] {label} — round 1 (position): {reason}",
                "adversarial_review",
            ),
            file=sys.stderr,
        )
        rejected.append((slot, reason))
    return rejected


# ── inlining brief-referenced grill artifacts ─────────────────────────────

# Candidate tokens start with a home/toolkit prefix or an absolute path
# anywhere in the brief — regex extraction rather than whitespace splitting, so
# a markdown-link destination and a file:// URI are found too.
_ARTIFACT_TOKEN_RE = re.compile(
    r"(?<![\w./~$-])"
    r"(?:\$AGENT_TOOLKIT_HOME|\$\{AGENT_TOOLKIT_HOME\}|\$HOME|\$\{HOME\}|file://|~|/)"
    r"[^\s\]\"'`<>]*"
)

_INLINE_HEADER = (
    "\n## Referenced artifacts (inlined by the tool)\n\n"
    "The brief cites these paths; backend sandboxes cannot read them, so their "
    "content is included below.\n"
)

_INLINE_TRIM_MARKER = (
    "\n[… trimmed to fit the smallest backend prompt limit; {omitted} bytes "
    "omitted …]\n"
)

# Below this much room a block carries no usable content, so it is skipped
# rather than emitted as a bare heading plus a marker.
_INLINE_MIN_CONTENT_BYTES = 256

_TRAILING_DELIMITERS = "`)]\"'>.,;:*"


def _grill_root() -> Path:
    """The resolved grill data root — the only directory this inlines from.

    Deliberately not the whole toolkit data root: that also holds verifier
    tokens (0600 plaintext secrets the tool never prints), multi-megabyte JSONL
    logs, and the backlog store, any of which would be a leak or a payload
    blow-up.
    """
    return _data_dir().resolve()


def _expand_artifact_token(token: str) -> str | None:
    """Expand a cited path's home/toolkit prefixes; ``None`` when emptiable.

    Only ``~``, ``$HOME`` and ``$AGENT_TOOLKIT_HOME`` are expanded (the last
    falling back to :func:`agent_toolkit_paths.toolkit_root`, which is where it
    points on a default install) — a blanket ``expandvars`` would expand any
    ``$VAR`` a plan happens to mention.
    """
    value = token
    value = value.removeprefix("file://")
    home = str(Path.home())
    try:
        toolkit = str(agent_toolkit_paths.toolkit_root())
    except agent_toolkit_paths.LayoutError:
        toolkit = os.path.join(home, ".agent-toolkit")
    for marker in ("${AGENT_TOOLKIT_HOME}", "$AGENT_TOOLKIT_HOME"):
        value = value.replace(marker, toolkit)
    for marker in ("${HOME}", "$HOME"):
        value = value.replace(marker, home)
    return value or None


def _artifact_path_variants(token: str) -> list[str]:
    """Candidate filesystem strings for one token, most literal first.

    A markdown line anchor (``file.md#L10``) or a ``file:42`` reference is
    stripped only as a fallback, so a filename that really contains ``#`` or
    ``:`` still resolves as written.
    """
    variants = [token]
    stripped = re.sub(r":\d+(-\d+)?$", "", token)
    if stripped and stripped not in variants:
        variants.append(stripped)
    for base in (token, stripped):
        head = base.split("#", 1)[0]
        if head and head not in variants:
            variants.append(head)
    return variants


def _resolve_cited_artifact(token: str, root: Path) -> Path | None:
    """Resolve one token to a readable file inside ``root``, or ``None``.

    Resolution happens before containment, so ``..`` and symlinks cannot pull
    in a file outside the root.
    """
    expanded = _expand_artifact_token(token)
    if expanded is None:
        return None
    for variant in _artifact_path_variants(expanded):
        try:
            path = Path(variant).expanduser()
            if not path.is_file():
                continue
            resolved = path.resolve()
        except (OSError, RuntimeError):
            continue
        if resolved.is_relative_to(root):
            return resolved
    return None


def _artifact_text(path: Path) -> str | None:
    """``path``'s decoded text, or ``None`` when unreadable or binary."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _collect_inlined_artifacts(brief: str, *, raw_brief: str) -> list[tuple[Path, str]]:
    """``(path, content)`` for each grill file ``brief`` cites, in order.

    Content is sanitized (:func:`sanitize_plan_text`) so a cited spec's own
    review-process scaffolding does not ride along. A file whose full text
    already appears in ``raw_brief`` is skipped — that is a brief citing
    itself, and inlining it would double the payload (the sanitized brief is
    not compared against, since sanitizing is exactly what stops a self-citing
    brief from matching its own file). Duplicates inline once.
    """
    root = _grill_root()
    seen: set[Path] = set()
    found: list[tuple[Path, str]] = []
    for match in _ARTIFACT_TOKEN_RE.finditer(brief):
        token = match.group(0).rstrip(_TRAILING_DELIMITERS)
        if not token:
            continue
        path = _resolve_cited_artifact(token, root)
        if path is None or path in seen:
            continue
        text = _artifact_text(path)
        if text is None or not text.strip():
            continue
        if text.strip() in raw_brief:
            continue
        seen.add(path)
        cleaned, _bytes_saved = sanitize_plan_text(text)
        found.append((path, cleaned.strip()))
    return found


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """``text`` cut to at most ``max_bytes`` UTF-8 bytes on a char boundary."""
    return text.encode("utf-8")[:max_bytes].decode("utf-8", "ignore")


def _inline_brief(
    brief: str, *, raw_brief: str, budget_bytes: int
) -> tuple[str, list[str]]:
    """Append cited grill artifacts to ``brief`` within ``budget_bytes``.

    Returns ``(round1_brief, notices)``. Nothing is inlined when the budget is
    not positive (the brief alone already exceeds the smallest selected
    backend's limit), and content that does not fit is trimmed with an explicit
    marker — never silently, and never leaving a backend out just because the
    cited file is large. ``notices`` are stderr lines describing any trim.
    """
    artifacts = _collect_inlined_artifacts(brief, raw_brief=raw_brief)
    if not artifacts:
        return brief, []
    if budget_bytes <= 0:
        notices: list[str] = []
        for path, content in artifacts:
            omitted = len(content.encode("utf-8"))
            notices.append(
                f"[adversarial_review] {path}: not inlined — {omitted} bytes omitted "
                "(no room left under the smallest panel backend's prompt limit)"
            )
        return brief, notices
    section = _INLINE_HEADER
    notices: list[str] = []
    for path, content in artifacts:
        block = f"\n### {path}\n\n{content}\n"
        if len((section + block).encode("utf-8")) <= budget_bytes:
            section += block
            continue
        remaining = budget_bytes - len(section.encode("utf-8"))
        head = f"\n### {path}\n\n"
        # Measure the marker at its widest so a long byte count cannot push the
        # prompt back over the limit it was just trimmed to fit.
        marker_width = len(_INLINE_TRIM_MARKER.format(omitted="9" * 12).encode())
        room = remaining - len(head.encode("utf-8")) - marker_width
        omitted = len(content.encode("utf-8"))
        if room < _INLINE_MIN_CONTENT_BYTES:
            # No usable room left: say so rather than drop the citation
            # silently (a marker with no content would only push the prompt
            # over the same limit).
            notices.append(
                f"[adversarial_review] {path}: not inlined — {omitted} bytes omitted "
                f"(no room left under the smallest panel backend's prompt limit)"
            )
            continue
        kept = _truncate_utf8(content, room)
        omitted = omitted - len(kept.encode("utf-8"))
        section += head + kept + _INLINE_TRIM_MARKER.format(omitted=omitted)
        notices.append(
            f"[adversarial_review] {path}: {omitted} bytes omitted from the inlined "
            f"copy to fit the smallest panel backend's prompt limit"
        )
    if section == _INLINE_HEADER:
        return brief, notices
    return brief.rstrip() + "\n" + section, notices


def _panel_inline_budget(
    smallest_limit: int,
    base_prompt: str,
    brief: str,
) -> int:
    """Reserve prompt budget for rejected-feedback policy that an artifact may add."""
    reserve = (
        0
        if _rejected_feedback_policy_section(brief)
        else len(REJECTED_FEEDBACK_POLICY_SECTION.encode("utf-8"))
    )
    return max(
        0,
        smallest_limit - len(base_prompt.encode("utf-8")) - reserve - 1,
    )


def run_panel(
    plan_text: str,
    backends: Sequence[str] | None,
    *,
    focus_hints: str | None,
    transcript_path: Path,
    target_dir: Path,
    text_only: bool,
    author_model: str | None = None,
) -> tuple[str, list[str]]:
    """Run the panel and return ``(summary_text, failure_lines)``.

    A panelist is a :data:`PanelSlot` — ``(backend, model_index)`` — not a
    backend, so one backend's pool can seat several reviewers. ``backends``
    of ``None`` means "choose the roster by family": one slot per distinct
    model family over the eligible backends' pools (:func:`_panel_slots`),
    which is what lets a single-backend machine with a multi-family pool run a
    panel at all. A named ``backends`` list keeps that flag's meaning — one
    panelist per backend, on the model its runner would pick — and only its
    ineligible backends are dropped. ``author_model`` resolves to a family
    dropped from either roster, exactly as ``review``'s flag does: from the
    family roster as a whole, and from a named list per backend (a backend
    whose every configured model is the author's family is dropped, the same
    rule ``review``'s candidate filter applies).

    Round 1 runs every panelist in parallel on the same brief; round 2 (the
    single cross-round) gives each survivor but the synthesizer the others'
    round-1 answers anonymised to cross-examine, and then, once that round has
    finished, the first survivor (the synthesizer) produces the final
    Agreed/Disputed/Open summary from the round-1 positions plus whatever
    replies arrived. Every reply is appended to ``transcript_path`` as it
    lands — including the synthesis, which therefore always lands last. ``failure_lines`` holds the
    deterministic "panelist — round N (role): reason" records.

    Before anything is spawned, a configured-model preflight
    (:func:`_preflight_model_failures`) records a panelist whose model is
    absent from its own backend's catalogue as a round-1 failure, exactly as it
    records one whose backend's listing printed output this tool does not
    recognise; a backend with no listing command, or one whose command failed
    or printed nothing, is merely noted as unverifiable. Neither verdict
    changes the roster or the Reviewer letters. Files the brief cites under the
    grill root are inlined
    into the round-1 prompt only (:func:`_inline_brief`), so round 2 — and its
    anonymisation contract — is exactly what it was.

    The synthesizer's payload limit is treated as a reason to elide evidence,
    never to abandon the panel. Round-1 positions are dropped lowest-letter
    first (the synthesizer's own position is pinned), keeping at least two,
    with a marker naming what went; the phase-2 replies are elided on top of
    whatever round-1 block survived, through the same
    :func:`_fit_with_elision` loop, and the fallback when not even that
    marker fits is the already fitted round-1-only prompt. Because round-1
    eviction is a lowest-letter prefix drop, the payload-limit cases are still
    fatal only when no permitted drop fits at the two-position floor — a pair
    some other eviction order would have kept does not.

    Raises :class:`PanelError` on a fatal panel shape — fewer than 2 usable
    panelists (or, for a family-chosen roster, fewer than 2 distinct model
    families), or the synthesizer produced nothing — never a silent
    single-model review. Two argument/config errors raise it as well: a
    routing-mode ``author_model`` (:func:`_refuse_routing_mode_author`, before
    the eligibility probe below, since it is a static argument error) and a
    malformed :data:`FAMILY_ALIASES_ENV` (parsed after that probe, because only
    a call that needs a family reads it).
    """
    mode = "text-only" if text_only else "grounded"

    # A routing mode (``auto``) is refused first: it is a static argument
    # error, so it must not pay for the eligibility probe below, and it must not
    # be masked by a malformed alias mapping parsed after it.
    try:
        _refuse_routing_mode_author(author_model)
    except ReviewError as exc:
        raise PanelError(str(exc), outcome=exc.outcome) from exc

    report = llm_backends.eligibility_report(
        mode=mode, target_dir=target_dir if mode == "grounded" else None
    )
    if mode == "grounded":
        # Round 2 runs text-only, so a panelist must be eligible for both modes
        # (grounded opencode is, text-only opencode is not, beside its service).
        for backend, entry in llm_backends.eligibility_report(mode="text-only").items():
            if not entry.get("eligible") and report.get(backend, {}).get("eligible"):
                report[backend] = entry
    failures: list[str] = []

    def _usable(backend: str) -> bool:
        entry = report.get(backend, {})
        return bool(entry.get("present") and entry.get("eligible"))

    try:
        aliases = _family_aliases()
    except ReviewError as exc:
        raise PanelError(str(exc), outcome=exc.outcome) from exc
    author_family = _family_of(author_model, aliases)

    if backends is None:
        # Family-chosen roster: the caller named no backends, so a backend that
        # is not installed is not a "failure" to report — it simply offers no
        # families. Only the distinct-family floor can fail this path.
        usable = [b for b in BACKEND_PRIORITY if _usable(b)]
        cooled: list[str] = []
        for backend in usable:
            if llm_backends._quota_cooldown_remaining_seconds(backend) > 0:
                cooled.append(backend)
                _log_quota_cooldown_skip(
                    backend,
                    _resolved_model(backend, None),
                    len(plan_text.encode("utf-8")),
                    mode="text-only" if text_only else "grounded",
                )
        candidates = [b for b in usable if b not in cooled]
        chosen = _panel_slots(candidates, author_family, aliases, one_per_backend=False)
        if len(chosen) < 2:
            present = [b for b in BACKEND_PRIORITY if report.get(b, {}).get("present")]
            all_usable_slots = _panel_slots(
                usable, None, aliases, one_per_backend=False
            )
            author_filtered_slots = _panel_slots(
                usable, author_family, aliases, one_per_backend=False
            )
            if not present:
                roster_outcome = ReviewOutcome.PANEL_NO_BACKEND
            elif (
                author_family is not None
                and len(all_usable_slots) >= 2
                and len(author_filtered_slots) < 2
            ):
                roster_outcome = ReviewOutcome.AUTHOR_FAMILY
            elif len(all_usable_slots) >= 2:
                roster_outcome = ReviewOutcome.QUOTA_COOLDOWN
            elif any(not _usable(b) for b in present):
                roster_outcome = ReviewOutcome.ISOLATION
            else:
                roster_outcome = ReviewOutcome.CONFIG_ERROR
            found = _panel_families(chosen, aliases)
            excluded = (
                f" after excluding the author's family {author_family!r}"
                if author_family is not None
                else ""
            )
            raise PanelError(
                "panel needs at least 2 distinct model families"
                f"{excluded} — found: "
                + (", ".join(found) if found else "none")
                + "; configure a multi-family pool (one or more of "
                + ", ".join(
                    _POOL_ENV_VARS[b][0]
                    for b in BACKEND_PRIORITY
                    if b in _POOL_ENV_VARS
                )
                + f") or correct the family guess with {FAMILY_ALIASES_ENV}",
                outcome=roster_outcome,
            )
        slots = chosen
    else:
        # The caller named the panelists, and that meaning is unchanged: one
        # panelist per named backend, on the model its runner would pick.
        # --author-model means here exactly what it means in `review`, though,
        # so a backend whose every configured model resolves to the author's
        # family is dropped rather than seated against the flag.
        cooled_backends: list[str] = []
        for backend in dict.fromkeys(backends):
            if llm_backends._quota_cooldown_remaining_seconds(backend) > 0:
                cooled_backends.append(backend)
                _log_quota_cooldown_skip(
                    backend,
                    _resolved_model(backend, None),
                    len(plan_text.encode("utf-8")),
                    mode="text-only" if text_only else "grounded",
                )
        named = [backend for backend in backends if backend not in cooled_backends]
        kept = _panel_slots(named, author_family, aliases, one_per_backend=True)
        if len(kept) < 2:
            dropped = [
                backend
                for backend in dict.fromkeys(named)
                if backend not in {slot[0] for slot in kept}
            ]
            uncooled_kept = _panel_slots(
                backends, author_family, aliases, one_per_backend=True
            )
            kept_without_author = _panel_slots(
                backends, None, aliases, one_per_backend=True
            )
            quarantined_any = any(
                not _attempts_for(backend, None) for backend in dict.fromkeys(backends)
            )
            author_caused = author_family is not None and len(kept_without_author) >= 2
            if len(dict.fromkeys(backends)) < 2:
                roster_outcome = ReviewOutcome.INVALID_REQUEST
            elif cooled_backends and len(uncooled_kept) >= 2:
                roster_outcome = ReviewOutcome.QUOTA_COOLDOWN
            elif author_caused:
                roster_outcome = ReviewOutcome.AUTHOR_FAMILY
            elif cooled_backends:
                roster_outcome = ReviewOutcome.QUOTA_COOLDOWN
            elif quarantined_any:
                roster_outcome = ReviewOutcome.QUARANTINED
            else:
                roster_outcome = ReviewOutcome.INVALID_REQUEST
            reason = (
                f" --author-model excluded {', '.join(dropped)} (family "
                f"{author_family!r})"
                if dropped
                else ""
            )
            if cooled_backends:
                reason += (
                    ("; " if reason else " -- ")
                    + "quota-cooled: "
                    + ", ".join(cooled_backends)
                )
            raise PanelError(
                "panel needs at least 2 panelists — " + (reason or "no panelists left"),
                outcome=roster_outcome,
            )
        slots = kept
    labels = _panel_slot_labels(slots)

    eligible: list[PanelSlot] = []
    ineligible_present = False
    not_installed = False
    for slot in slots:
        if llm_backends._quota_cooldown_remaining_seconds(slot[0]) > 0:
            failures.append(f"{labels[slot]} — round 1 (position): quota cooldown")
            continue
        if _usable(slot[0]):
            eligible.append(slot)
        else:
            entry = report.get(slot[0], {})
            if entry.get("present"):
                ineligible_present = True
            else:
                not_installed = True
            failures.append(
                f"{labels[slot]} — round 1 (position): not eligible — "
                f"{entry.get('reason', 'unknown')}"
            )
    if len(eligible) < 2:
        if ineligible_present:
            usable_outcome = ReviewOutcome.ISOLATION
        elif not_installed:
            usable_outcome = ReviewOutcome.PANEL_NO_BACKEND
        else:
            usable_outcome = ReviewOutcome.QUOTA_COOLDOWN
        raise PanelError(
            "panel needs at least 2 usable panelists — " + "; ".join(failures),
            outcome=usable_outcome,
        )

    brief, _bytes_saved = sanitize_plan_text(plan_text)
    letters = {slot: _panel_letter(i) for i, slot in enumerate(eligible)}

    # Preflight before anything is spawned: a panelist whose model is not in its
    # own backend's catalogue is a round-1 failure, exactly as if it had failed
    # during the round — the roster, the letters and the transcript shape stay
    # what the eligibility gate produced.
    rejected = _preflight_model_failures(eligible, labels)
    rejected_reasons = dict(rejected)
    for slot, reason in rejected:
        failures.append(f"{labels[slot]} — round 1 (position): {reason}")

    spawnable = [slot for slot in eligible if slot not in rejected_reasons]
    base_prompt = _panel_round1_prompt(
        brief, focus_hints, grounded=(mode == "grounded"), n=len(eligible)
    )
    # Budget the inlined artifacts against the smallest spawnable panelist's
    # limit, so citing a file can never knock that panelist out of the round.
    # One byte is reserved for the newline joining the section to the brief.
    inline_budget = (
        _panel_inline_budget(
            min(_prompt_limit(slot[0]) for slot in spawnable),
            base_prompt,
            brief,
        )
        if spawnable
        else 0
    )
    round1_brief, inline_notices = _inline_brief(
        brief, raw_brief=plan_text, budget_bytes=inline_budget
    )
    for notice in inline_notices:
        print(
            failure_contract.redact_markers(notice, "adversarial_review"),
            file=sys.stderr,
        )
    round1_prompt = _panel_round1_prompt(
        round1_brief, focus_hints, grounded=(mode == "grounded"), n=len(eligible)
    )

    stream, _fd = _open_transcript(transcript_path)
    prompt_dir = Path(tempfile.mkdtemp(prefix="panel-prompts-"))
    children: list[subprocess.Popen[str]] = []

    def _terminate(signum: int, frame: FrameType | None) -> NoReturn:
        for proc in children:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        sys.exit(128 + signum)

    old_int = signal.signal(signal.SIGINT, _terminate)
    old_term = signal.signal(signal.SIGTERM, _terminate)
    try:
        _append_transcript(
            stream,
            "# Panel transcript\n\nPanelists: "
            + ", ".join(f"{letters[slot]} = {labels[slot]}" for slot in eligible)
            + "\n",
        )
        _append_transcript(stream, "## Round 1: independent positions\n")

        round1: dict[PanelSlot, str] = {}
        pending: dict = {}
        ready: list[PanelSlot] = []
        for slot in eligible:
            reason = rejected_reasons.get(slot)
            if reason is None and not _prompt_fits(slot[0], round1_prompt):
                reason = "prompt exceeds payload limit"
                failures.append(f"{labels[slot]} — round 1 (position): {reason}")
            if reason is not None:
                _append_transcript(
                    stream, f"### Panelist {letters[slot]}\n\n[failed] {reason}\n"
                )
                continue
            ready.append(slot)
        if len(ready) < 2:
            ready_outcome = (
                ReviewOutcome.CONFIG_ERROR
                if rejected_reasons
                else ReviewOutcome.PAYLOAD_SIZE
            )
            raise PanelError(
                "fewer than 2 panelists can run round 1 — " + "; ".join(failures),
                outcome=ready_outcome,
            )
        for slot in ready:
            proc = _spawn_worker(
                slot,
                round1_prompt,
                text_only=text_only,
                target_dir=target_dir,
                prompt_dir=prompt_dir,
            )
            children.append(proc)
            pending[proc] = (slot, "position")
        for proc, (slot, role), out, err in _collect_children(pending):
            if proc.returncode == 0 and out.strip():
                round1[slot] = out.strip()
                _append_transcript(
                    stream, f"### Panelist {letters[slot]}\n\n{out.strip()}\n"
                )
            else:
                reason = err.strip() or f"exited {proc.returncode} with no output"
                failures.append(f"{labels[slot]} — round 1 ({role}): {reason}")
                _append_transcript(
                    stream, f"### Panelist {letters[slot]}\n\n[failed] {reason}\n"
                )

        survivors = [slot for slot in eligible if slot in round1]
        if len(survivors) < 2:
            raise PanelError(
                "fewer than 2 panelists produced a round-1 position — "
                + "; ".join(failures),
                outcome=ReviewOutcome.PANEL_FAILED,
            )

        _append_transcript(stream, "## Round 2: cross-examination\n")
        synthesizer = survivors[0]
        cross = survivors[1:]

        # Check the round-1-only synthesis budget before spending any round-2
        # call: an unfittable summary is fatal either way, and paying for the
        # cross-examination first would only delay the same error. It is not
        # fatal on the first overflow, though — elide the lowest-lettered
        # positions (the synthesizer's own is pinned) until the prompt fits,
        # and only fail when no permitted drop does.
        pinned_letter = letters[synthesizer]
        evictable_positions = [
            letters[slot] for slot in survivors if letters[slot] != pinned_letter
        ]

        def _render_round1(dropped: list[str]) -> str:
            return _panel_summary_prompt(
                brief,
                _round1_answers(round1, survivors, letters, dropped),
                n=len(survivors),
            )

        round1_only_prompt, round1_dropped = _fit_with_elision(
            synthesizer[0],
            _render_round1,
            evictable_positions,
            max_drop=len(survivors) - 2,
        )
        if round1_only_prompt is None:
            failures.append(
                f"{labels[synthesizer]} — round 2 (synthesis): prompt exceeds "
                "payload limit"
            )
            raise PanelError(
                "synthesizer prompt exceeds payload limit",
                outcome=ReviewOutcome.PAYLOAD_SIZE,
            )
        if round1_dropped:
            failures.append(
                _elision_notice(
                    labels[synthesizer],
                    "round-1 positions",
                    "positions",
                    round1_dropped,
                    len(survivors),
                    f"synthesis base built from "
                    f"{len(survivors) - len(round1_dropped)} of {len(survivors)} "
                    "round-1 positions",
                )
            )
        round1_block = _round1_answers(round1, survivors, letters, round1_dropped)

        # Phase 1: cross-examination, every panelist but the synthesizer, in
        # parallel.
        cross_tasks: list[tuple[PanelSlot, str]] = []
        for slot in cross:
            own = (
                f"### Your round-1 position (Reviewer {letters[slot]})\n\n"
                f"{_redact_backend_identity(round1[slot])}\n"
            )
            others = _answers_block(
                {letters[x]: round1[x] for x in survivors}, exclude=letters[slot]
            )
            prompt = _panel_cross_prompt(
                brief, own, others, f"Reviewer {letters[slot]}"
            )
            if not _prompt_fits(slot[0], prompt):
                failures.append(
                    f"{labels[slot]} — round 2 (cross-examination): prompt exceeds "
                    "payload limit"
                )
                continue
            cross_tasks.append((slot, prompt))

        round2_replies: dict[PanelSlot, str] = {}
        pending = {}
        for slot, prompt in cross_tasks:
            proc = _spawn_worker(
                slot,
                prompt,
                text_only=True,
                target_dir=target_dir,
                prompt_dir=prompt_dir,
            )
            children.append(proc)
            pending[proc] = (slot, "cross-examination")
        for proc, (slot, role), out, err in _collect_children(pending):
            if proc.returncode == 0 and out.strip():
                round2_replies[slot] = out.strip()
                _append_transcript(
                    stream,
                    f"### Panelist {letters[slot]}, round 2\n\n{out.strip()}\n",
                )
            else:
                reason = err.strip() or f"exited {proc.returncode} with no output"
                failures.append(f"{labels[slot]} — round 2 ({role}): {reason}")
                _append_transcript(
                    stream,
                    f"### Panelist {letters[slot]}, round 2\n\n[failed] {reason}\n",
                )

        # Phase 2: synthesis, now that every cross-examination reply has landed.
        # Iterate ``cross`` rather than the reply dict: replies arrive in
        # completion order, and the prompt must read in Reviewer order.
        present = [slot for slot in cross if slot in round2_replies]
        total = len(present)
        present_letters = [letters[slot] for slot in present]

        def _replies_section(dropped: list[str]) -> str:
            """Render the round-2 section, naming the replies it leaves out."""
            if not total:
                return ""
            marker = (
                _PANEL_ELISION_MARKER.format(
                    omitted=len(dropped),
                    total=total,
                    letters=", ".join(dropped),
                )
                if dropped
                else ""
            )
            # ``dropped`` is always a prefix of ``present`` (the fit helper only
            # ever evicts evictable[:n]), so slicing keeps Reviewer order.
            block = _answers_block(
                {
                    letters[slot]: round2_replies[slot]
                    for slot in present[len(dropped) :]
                },
                heading_suffix=", round 2",
            )
            return f"## Round 2: cross-examination\n\n{marker}{block}"

        def _overflow_notice(dropped_letters: list[str], summary_source: str) -> str:
            return _elision_notice(
                labels[synthesizer],
                "round-2 replies",
                "replies",
                dropped_letters,
                total,
                summary_source,
            )

        # Elide rather than discard: drop the lowest-lettered replies one at a
        # time and keep the rest, with the marker saying what went. The
        # round-1-only prompt is already known to fit, so a panel that can still
        # be summarised is never failed over this.
        syn_prompt, dropped_replies = _fit_with_elision(
            synthesizer[0],
            lambda dropped: _panel_summary_prompt(
                brief,
                round1_block,
                n=len(survivors),
                replies=_replies_section(dropped),
            ),
            present_letters,
            max_drop=total,
        )
        if syn_prompt is None:
            # Not even the marker fits. Say that too, rather than leave a caller
            # to guess why an overflow produced a round-1-only summary.
            aside = "the omission marker did not fit either"
            failures.append(
                _overflow_notice(
                    present_letters,
                    f"{aside}, so the summary is built from round-1 positions only",
                )
            )
            syn_prompt = round1_only_prompt
        elif dropped_replies:
            failures.append(
                _overflow_notice(
                    dropped_replies,
                    f"summary built from {total - len(dropped_replies)} of {total} "
                    "replies plus round-1 positions",
                )
            )

        summary: str | None = None
        pending = {}
        proc = _spawn_worker(
            synthesizer,
            syn_prompt,
            text_only=True,
            target_dir=target_dir,
            prompt_dir=prompt_dir,
        )
        children.append(proc)
        pending[proc] = (synthesizer, "synthesis")
        for proc, (slot, role), out, err in _collect_children(pending):
            if proc.returncode == 0 and out.strip():
                summary = out.strip()
                _append_transcript(stream, f"### Final summary\n\n{out.strip()}\n")
            else:
                reason = err.strip() or f"exited {proc.returncode} with no output"
                failures.append(f"{labels[slot]} — round 2 ({role}): {reason}")
                _append_transcript(stream, f"### Final summary\n\n[failed] {reason}\n")

        if summary is None:
            failures.append(
                f"{labels[synthesizer]} — round 2 (synthesis): no summary produced"
            )
            raise PanelError(
                "no synthesis produced", outcome=ReviewOutcome.PANEL_FAILED
            )

        if failures:
            _append_transcript(
                stream,
                "<!-- adversarial_review.panel (tool-written) -->\n## Failures\n"
                + "".join(f"- {line}\n" for line in failures)
                + "<!-- /adversarial_review.panel (tool-written) -->\n",
            )
        return summary, failures
    finally:
        signal.signal(signal.SIGINT, old_int)
        signal.signal(signal.SIGTERM, old_term)
        # An exception mid-spawn or mid-collect can leave a child running (and
        # billing a backend call) after the panel exits; terminate and reap any
        # child that never completed. Already-collected children report
        # poll() != None and are skipped.
        for proc in children:
            if proc.poll() is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                with contextlib.suppress(Exception):
                    proc.wait()
        stream.close()
        shutil.rmtree(prompt_dir, ignore_errors=True)


def cmd_panel(args: argparse.Namespace) -> None:
    """Handle ``panel``: thin argv adapter over :func:`run_panel`.

    Argument and panel failures classify through ``die`` and end in the
    script's one failure footer; a successful panel prints the summary and any
    redacted failure diagnostics without a footer.
    """
    # rename-transition: remove after the clean-break renames
    _runs_dir()  # exits while the pre-release-8 run counters are unmoved
    plan_arg = getattr(args, "plan", None)
    if plan_arg is None:
        die(
            "panel needs a <plan-file-or-text> argument",
            outcome=ReviewOutcome.INVALID_REQUEST,
        )
    backends = list(getattr(args, "backends", None) or [])
    seen: set[str] = set()
    unique: list[str] = []
    for b in backends:
        if b not in seen:
            seen.add(b)
            unique.append(b)
    unknown = [b for b in unique if b not in BACKEND_PRIORITY]
    if unknown:
        die(
            f"--backends: unknown backend {', '.join(unknown)} "
            f"(known: {', '.join(BACKEND_PRIORITY)})",
            outcome=ReviewOutcome.INVALID_REQUEST,
        )
    # An explicit --backends list keeps its pre-slot meaning: those backends,
    # each on its own configured model, one panelist each. Only the default
    # (no --backends) roster is chosen by family, so the distinct-family floor
    # is checked where that choice is made — inside run_panel, against the
    # eligible backends and after the author-family drop.
    if unique and len(unique) < 2:
        die(
            "--backends needs at least 2 distinct backends; omit it entirely to "
            "seat one panelist per distinct model family instead",
            outcome=ReviewOutcome.INVALID_REQUEST,
        )
    roster: list[str] | None = unique or None
    plan_text = resolve_plan_text(plan_arg)
    focus_hints = None
    if getattr(args, "focus_file", None):
        focus_path = Path(args.focus_file).expanduser()
        if not focus_path.is_file():
            die(
                f"--focus-file not found: {focus_path}",
                outcome=ReviewOutcome.INVALID_REQUEST,
            )
        focus_hints = focus_path.read_text(encoding="utf-8")
    target_dir = (getattr(args, "dir", None) or Path.cwd()).resolve()
    transcript_arg = getattr(args, "transcript", None)
    if transcript_arg:
        transcript_path = Path(transcript_arg).expanduser()
    else:
        transcript_path = _data_dir() / (
            "panel-" + time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}.md"
        )
    key = _compute_round_key(args)
    allow_extra = getattr(args, "allow_extra_round", False)
    if key is not None and not allow_extra:
        _refuse_if_cap_reached(key)
    print(
        "transcript: "
        + failure_contract.redact_markers(str(transcript_path), "adversarial_review")
    )
    try:
        summary, failures = run_panel(
            plan_text,
            roster,
            focus_hints=focus_hints,
            transcript_path=transcript_path,
            target_dir=target_dir,
            text_only=getattr(args, "text_only", False),
            author_model=getattr(args, "author_model", None),
        )
    except PanelError as exc:
        die(str(exc), outcome=exc.outcome)
    if key is not None and not allow_extra:
        _record_successful_review(key)
    print(summary)
    if failures:
        print("\nFailures:")
        for line in failures:
            print("- " + failure_contract.redact_markers(line, "adversarial_review"))
    for line in failures:
        print(
            failure_contract.redact_markers(
                f"[adversarial_review] {line}", "adversarial_review"
            ),
            file=sys.stderr,
        )


def cmd_panel_worker(args: argparse.Namespace) -> None:
    """Internal: run one backend on one prompt; print the answer, exit 0/1.

    Spawned by :func:`run_panel` so each slot's call runs in its own process
    (the same single-threaded runner every ``review`` call uses). Not for
    direct human use. Prints only the backend's answer on stdout, so the parent
    reads it verbatim; failures go to stderr and exit 1.
    """
    prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    mode = "text-only" if getattr(args, "text_only", False) else "grounded"
    target_dir = (getattr(args, "dir", None) or Path.cwd()).resolve()
    if llm_backends._quota_cooldown_remaining_seconds(args.backend) > 0:
        model = _resolved_model(
            args.backend,
            getattr(args, "model_index", None),
        )
        _log_quota_cooldown_skip(
            args.backend,
            model,
            len(prompt.encode("utf-8")),
            mode=mode,
        )
        print(
            f"{args.backend}: quota cooldown",
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        answer = _run_backend_once(
            args.backend,
            prompt,
            model_index=getattr(args, "model_index", None),
            mode=mode,
            target_dir=target_dir,
        )
    except Exception as exc:  # noqa: BLE001 — the parent records the failure
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    sys.stdout.write(answer)


def _non_negative_int(value: str) -> int:
    """argparse ``type=`` for ``--model-index``: reject negatives with a clean error.

    A plain ``type=int`` would accept ``-1`` (this parser has no option
    strings that look like negative numbers, so argparse's own heuristic
    lets ``-1`` through as a value rather than an unrecognized flag) and
    hand it to :func:`_resolve_pooled_model`'s modulo, silently wrapping
    instead of rejecting. There's no legitimate rotation use case for a
    negative index, so reject it here where argparse reports it cleanly.
    """
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError(f"must be non-negative, got {parsed}")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    """Build the full argument parser for every subcommand.

    Extracted from :func:`main` so tests can exercise parsing (e.g.
    --model-index validation) without going through sys.argv.
    """
    parser = failure_contract.ContractArgumentParser(
        script="adversarial_review",
        description="one-shot adversarial critique of a plan from a non-Claude backend",
    )
    # --quiet/-v are defined once, on every leaf subcommand parser only
    # (via this shared `parents=` parser) -- never on `parser` itself. See
    # work_tracker_impl.py's build_parser() for the full rationale.
    verbosity_parent = argparse.ArgumentParser(add_help=False)
    cli_common.add_verbosity_args(verbosity_parent)
    sub = parser.add_subparsers(
        dest="cmd", metavar="{detect,review,probe,panel,bind-notes,check-notes}"
    )

    detect_parser = sub.add_parser(
        "detect", help="list available backends as JSON", parents=[verbosity_parent]
    )
    detect_parser.add_argument(
        "--mode",
        choices=("text-only", "grounded"),
        default="text-only",
        help="contract view to report: text-only (default) or grounded "
        "(checks the per-mode read-reach override, so a containment-dependent "
        "backend reports as unavailable for grounded mode when containment is "
        "unavailable)",
    )

    p = sub.add_parser(
        "probe",
        help=(
            "probe each backend's model pool and report per-model availability "
            "and the installed CLI version as JSON"
        ),
        parents=[verbosity_parent],
    )
    p.add_argument(
        "--backend",
        type=_backend_list_arg,
        default=None,
        metavar="NAME[,NAME...]",
        help="probe only these backend(s) (comma-separated list allowed) "
        "instead of every installed backend in priority order; an entry not "
        "installed is reported as not_installed, not an error",
    )

    p = sub.add_parser(
        "review",
        help="get one critique from the priority-selected (per-run rotated) backend",
        parents=[verbosity_parent],
    )
    p.add_argument("plan", metavar="<plan-file-or-text>", nargs="?", default=None)
    p.add_argument(
        "--diff",
        action="store_true",
        default=False,
        help="review the staged diff (git diff --cached in --dir) for bugs "
        "instead of critiquing a plan; do not also pass a plan",
    )
    p.add_argument(
        "--image",
        action="append",
        default=None,
        metavar="PATH",
        help="attach an image file to the review (repeatable), sending the "
        "images plus the rubric to a vision-capable backend; the review then "
        "runs text-only, and is mutually exclusive with --diff. Images are "
        "size/count/format limited, and a backend without a headless image "
        "flag (agy) is skipped or fails explicitly, never a silent text-only "
        "fallback",
    )
    p.add_argument(
        "--backend",
        type=_backend_list_arg,
        default=None,
        metavar="NAME[,NAME...]",
        help="force backend(s) in order, first success wins "
        "(comma-separated list allowed) instead of priority-order fallback; "
        "a single name keeps the strict one-backend-only contract, while a "
        "list skips an entry that is not installed with a notice. Turns "
        "backend rotation off: every round uses the named backend(s)",
    )
    p.add_argument(
        "--dir",
        type=Path,
        default=None,
        help="root directory of the codebase to inspect in grounded review "
        "(defaults to current working directory)",
    )
    p.add_argument(
        "--text-only",
        action="store_true",
        default=False,
        help="disable codebase exploration and run ungrounded text-only critique",
    )
    p.add_argument(
        "--spec",
        default=None,
        metavar="FILE",
        help="with --diff, the spec the change implements: the reviewer adds "
        "a separate Spec: section of missing, unrequested, or wrongly "
        "implemented requirements, each quoting the spec line, plus any parse "
        "of display text or compiled internals its Source line does not justify",
    )
    p.add_argument(
        "--focus-file",
        default=None,
        help="path to a file of plan-specific risk hints, appended to the "
        "critique prompt as areas to scrutinize (supplements, not replaces, "
        "the generic adversarial mandate)",
    )
    p.add_argument(
        "--model-index",
        type=_non_negative_int,
        default=None,
        metavar="N",
        help="0-based index into the selected backend's model pool "
        "(ADVERSARIAL_REVIEW_{CODEX,AGY,PI,OPENCODE,COPILOT}_MODEL_POOL) for this "
        "call, for manually pinning one pool entry. Turns backend rotation "
        "off (a pool-skip can still advance within the backend). An explicit "
        "index selects the pool even when a single-model override is set, "
        "and is a hard error if the pool is unset/empty or the index is out "
        "of range. Usually paired with --backend.",
    )
    p.add_argument(
        "--exclude-backend",
        action="append",
        default=None,
        metavar="NAME",
        help="skip this backend in priority-order selection (repeatable) — "
        "blunter than --author-model: it drops a whole harness, so on a "
        "single-backend machine it drops everything; cannot be combined with "
        "--backend",
    )
    p.add_argument(
        "--author-model",
        default=None,
        metavar="ID",
        help="the model id of the session asking for the review: every "
        "candidate whose model resolves to that id's family is dropped from "
        "priority-order selection, so the reviewer is not the author's own "
        "model family (set ADVERSARIAL_REVIEW_FAMILY_ALIASES where the family "
        "guess needs correcting: a provider-prefixed id such as "
        "anthropic.claude-sonnet resolves to its provider, so it needs "
        "anthropic=claude). Omitted: nothing is excluded and the header says "
        "so. A routing mode, not a model id, is refused before any family is "
        "resolved: 'auto' (and its provider-prefixed or suffixed spellings) "
        "would exclude nobody while the header said otherwise — a Copilot "
        "`--model auto` session gets its real id from "
        "~/.agent-toolkit/scripts/copilot_author_model.py. Exclusion is "
        "priority-order only: with --model-index (or a "
        "single-model override) the named model runs unchanged and the header "
        "still prints the author family",
    )
    p.add_argument(
        "--diff-path",
        action="append",
        default=None,
        metavar="PATHSPEC",
        help="with --diff, limit the staged diff to this git pathspec "
        "(repeatable; ':!<glob>' excludes) — for splitting a diff too large "
        "for one review",
    )
    p.add_argument(
        "--prompt-only",
        action="store_true",
        default=False,
        help="print the prompt this review would send and exit, calling no "
        "backend and spending no round (for a caller's own reviewer)",
    )
    p.add_argument(
        "--run-id",
        default=None,
        metavar="ID",
        help="stable id for one iterative critique session; the per-round cap is "
        "enforced by counting reviews per run-id (or per plan file when omitted), "
        "and the same key's history rotates priority-order selection so each "
        "round prefers the model family that served least recently (then the "
        "backend, then the pool entry) and demotes one that failed earlier in "
        "the run. The adversarial-review skill passes one for the whole loop.",
    )
    p.add_argument(
        "--allow-extra-round",
        action="store_true",
        default=False,
        help="permit review calls beyond the per-run cap (for a user who "
        "deliberately wants another round); an extra round still records "
        "which slot served and which failed, so rotation continues",
    )

    p = sub.add_parser(
        "panel",
        help="run a multi-model panel discussion (round 1 parallel, one "
        "cross-round, synthesis)",
        parents=[verbosity_parent],
    )
    p.add_argument("plan", metavar="<plan-file-or-text>", nargs="?", default=None)
    p.add_argument(
        "--backends",
        type=_backend_list_arg,
        required=False,
        default=None,
        metavar="NAME[,NAME...]",
        help="the panelists as backends (comma-separated, at least 2 "
        "distinct), each a known backend name (run the `detect` action to "
        "see which are installed). Omitted: one panelist per distinct model "
        "family over every eligible backend's model pool, which is what a "
        "single-backend machine with a multi-family pool needs to run a "
        "panel at all",
    )
    p.add_argument(
        "--author-model",
        default=None,
        metavar="ID",
        help="the model id of the session asking for the panel: every "
        "panelist whose model resolves to that id's family is dropped from "
        "the roster, so no reviewer is the author's own model family (set "
        "ADVERSARIAL_REVIEW_FAMILY_ALIASES where the family guess needs "
        "correcting). Omitted: nothing is excluded. A routing mode, not a "
        "model id, is refused before any family is resolved or any panelist "
        "is probed: 'auto' (and its provider-prefixed or suffixed spellings) "
        "would exclude nobody while looking like it did — a Copilot "
        "`--model auto` session gets its real id from "
        "~/.agent-toolkit/scripts/copilot_author_model.py. Applied to an "
        "explicit --backends roster too, which otherwise keeps its meaning "
        "(one panelist per named backend)",
    )
    p.add_argument(
        "--transcript",
        default=None,
        metavar="PATH",
        help="transcript file (append-only, never truncated); default a "
        "unique timestamped file under the data dir. Printed at start.",
    )
    p.add_argument(
        "--dir",
        type=Path,
        default=None,
        help="root directory of the codebase to inspect in the grounded "
        "round 1 (defaults to current working directory)",
    )
    p.add_argument(
        "--text-only",
        action="store_true",
        default=False,
        help="disable codebase exploration for round 1 (round 2 is always text-only)",
    )
    p.add_argument(
        "--focus-file",
        default=None,
        help="path to a file of plan-specific risk hints, appended to the "
        "round-1 brief",
    )
    p.add_argument(
        "--run-id",
        default=None,
        metavar="ID",
        help="stable id for the per-run round cap (one panel consumes one "
        "round, keyed by --run-id or the plan-file path)",
    )
    p.add_argument(
        "--allow-extra-round",
        action="store_true",
        default=False,
        help="permit panel runs beyond the per-run cap",
    )

    p = sub.add_parser(
        "panel-worker",
        help=argparse.SUPPRESS,
        parents=[verbosity_parent],
    )
    p.add_argument("--backend", required=True, metavar="NAME")
    p.add_argument("--prompt-file", required=True, metavar="PATH")
    p.add_argument(
        "--model-index",
        type=_non_negative_int,
        default=None,
        metavar="N",
        help="pool index this panelist pins, as the parent's slot named it"
        " (omitted: the runner's own configured-model resolution)",
    )
    p.add_argument("--dir", type=Path, default=None)
    p.add_argument("--text-only", action="store_true", default=False)

    p = sub.add_parser(
        "bind-notes",
        help="stamp <artifact>'s critique-notes companion with the artifact's "
        "content hash",
        parents=[verbosity_parent],
    )
    p.add_argument("artifact", metavar="<artifact>")
    p = sub.add_parser(
        "check-notes",
        help="print whether <artifact>'s critique-notes binding is current, "
        "stale, unbound, missing, or no-artifact (returned statuses exit 0; "
        "read errors are unclassified exit 1)",
        parents=[verbosity_parent],
    )
    p.add_argument("artifact", metavar="<artifact>")

    return parser


# The first line of a critique-notes file that binds it to the exact bytes of
# the plan/spec it critiqued. See bind_notes / notes_status.
_NOTES_MARKER_RE = re.compile(r"<!-- critiqued-sha256: ([0-9a-f]{64}) -->")


def critique_notes_path(artifact: Path) -> Path:
    """Return the ``<artifact without suffix>-critique-notes.md`` companion."""
    return artifact.with_name(f"{artifact.with_suffix('').name}-critique-notes.md")


def artifact_digest(artifact: Path) -> str:
    """Return the SHA-256 hex digest of the artifact's raw bytes."""
    return hashlib.sha256(artifact.read_bytes()).hexdigest()


def bind_notes(artifact: Path) -> Path:
    """Stamp the artifact's digest as the notes file's first line.

    Every well-formed marker already in the file is removed first, so a
    rebind leaves exactly one. Raises FileNotFoundError when the artifact or
    its notes file is missing — there is nothing to bind.
    """
    notes = critique_notes_path(artifact)
    if not artifact.is_file():
        raise FileNotFoundError(f"artifact not found: {artifact}")
    if not notes.is_file():
        raise FileNotFoundError(f"critique-notes file not found: {notes}")
    digest = artifact_digest(artifact)
    # surrogateescape round-trips any non-UTF-8 bytes in the notes untouched.
    text = notes.read_text(encoding="utf-8", errors="surrogateescape")
    kept = [
        line
        for line in text.splitlines(keepends=True)
        if not _NOTES_MARKER_RE.fullmatch(line.rstrip("\r\n"))
    ]
    notes.write_text(
        f"<!-- critiqued-sha256: {digest} -->\n" + "".join(kept),
        encoding="utf-8",
        errors="surrogateescape",
    )
    return notes


def notes_status(artifact: Path) -> str:
    """Classify the artifact's critique-notes binding (see check-notes)."""
    if not artifact.is_file():
        return "no-artifact"
    notes = critique_notes_path(artifact)
    if not notes.is_file():
        return "missing"
    lines = notes.read_text(encoding="utf-8", errors="replace").splitlines()
    match = _NOTES_MARKER_RE.fullmatch(lines[0]) if lines else None
    if match is None:
        return "unbound"
    return "current" if match.group(1) == artifact_digest(artifact) else "stale"


def cmd_bind_notes(args: argparse.Namespace) -> None:
    """Handle ``bind-notes``: stamp the notes file, print its path.

    A missing artifact or critique-notes file classifies as ``notes-missing``
    (exit 1 with the failure footer).
    """
    try:
        notes = bind_notes(Path(args.artifact).expanduser())
    except FileNotFoundError as exc:
        die(f"bind-notes: {exc}", outcome=ReviewOutcome.NOTES_MISSING)
    print(notes)


def cmd_check_notes(args: argparse.Namespace) -> None:
    """Handle ``check-notes``: print the binding status; returned statuses exit 0.

    An unexpected file read failure is handled by the CLI wrapper as
    ``unclassified`` (exit 1) instead.
    """
    print(notes_status(Path(args.artifact).expanduser()))


def ensure_data_dir() -> None:
    """Create the shared artifact directory if it is missing.

    This script only reads from the directory — a ``--focus-file`` an agent
    wrote. It creates it anyway because it is one of the two entry points
    that own the directory, so agents can rely on it existing after either
    one runs instead of running ``mkdir -p`` first.

    An existing directory needs no write, so it takes no migration scope:
    a critique run must not be refused while a migration holds the lock.
    """
    if _data_dir().is_dir():
        return
    with migration_lock.shared("decisions"):
        _data_dir().mkdir(parents=True, exist_ok=True)


def _run_cli() -> None:
    """Parse argv and dispatch with per-subcommand call attribution."""
    parser = build_parser()
    args = parser.parse_args()
    # Every backend call this invocation makes is attributed to its subcommand
    # (and its run id, on the keyed subcommands) at the single write site.
    # Scoped, not set: a later in-process call must not inherit this one's
    # caller. Entered before the notes early return so no entry path is
    # unattributed by accident; the notes commands call no backend.
    with llm_backends.call_attribution(
        f"adversarial_review:{args.cmd}", getattr(args, "run_id", None)
    ):
        _dispatch_command(parser, args)


@cli_common.timing_span("script", script="adversarial_review")
def main() -> None:
    """Register termination handlers, parse argv, and dispatch to a subcommand."""
    try:
        if sys.argv[1:2] == ["panel-worker"]:
            # Internal child: its parent reads stderr verbatim, so it bypasses
            # the footer wrapper (the pre-existing migration-lock footer is the
            # one exception). Parsing, attribution and dispatch still run.
            _run_cli()
        else:
            failure_contract.run_command(
                "adversarial_review",
                _run_cli,
                advice=_OUTCOME_ADVICE,
                fallback_states=FALLBACK_OUTCOMES,
                passthrough=(migration_lock.MigrationLockBusy,),
            )
    except migration_lock.MigrationLockBusy as exc:
        failure_contract.print_migration_lock_refusal(
            "adversarial_review", str(exc), state=exc.state
        )


def _dispatch_command(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    """Run the parsed subcommand (notes commands included)."""
    # The notes subcommands only touch the named artifact and its companion,
    # so they skip the data-dir setup (and its migration lock) entirely.
    notes_dispatch = {"bind-notes": cmd_bind_notes, "check-notes": cmd_check_notes}
    if args.cmd in notes_dispatch:
        with cli_common.timing_span(
            "command", script="adversarial_review", command=args.cmd
        ):
            notes_dispatch[args.cmd](args)
        return

    ensure_data_dir()
    signal.signal(signal.SIGTERM, _handle_termination)
    signal.signal(signal.SIGINT, _handle_termination)

    dispatch = {
        "detect": cmd_detect,
        "review": cmd_review,
        "probe": cmd_probe,
        "panel": cmd_panel,
        "panel-worker": cmd_panel_worker,
    }
    if args.cmd in dispatch:
        with cli_common.timing_span(
            "command", script="adversarial_review", command=args.cmd
        ):
            dispatch[args.cmd](args)
    else:
        parser.print_help()
        raise failure_contract.FailureExit(1, failure_contract.SharedState.USAGE)


if __name__ == "__main__":
    main()
