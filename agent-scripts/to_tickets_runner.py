#!/usr/bin/env python3
"""to_tickets_runner.py — create a linked batch of work_tracker.py backlog
items from a confirmed vertical-slice/tracer-bullet ticket breakdown.

Driven by the ``to-tickets`` skill (one instance per harness), which drafts
the ticket breakdown and gets user confirmation before ever invoking this
script. This script owns only the mechanical part: computing a safe
execution order from each ticket's ``blocked_by`` edges, creating the
backlog items in that order, and making a partial run safely resumable.

Imports ``work_tracker`` directly rather than shelling out to its CLI — no shell
string, no CLI output to parse; git runs only for the post-commit warning.

Usage
  to_tickets_runner.py run <batch-file.json>

Batch file schema
  A JSON array of ticket objects: ``{"id", "summary", "category",
  "context", "next_steps", "related_files", "blocked_by", "no_worker"}``. ``id`` and
  ``summary`` are required; the rest default to ``work_tracker.py add``'s own
  defaults. ``blocked_by`` may name any slug — another ticket in this same
  batch, or an already-existing backlog item — regardless of where in the
  array it's drafted; this script computes its own execution order from the
  edges, it never trusts array position.

State file
  Written next to the batch file as ``<batch file>.state.json`` (i.e. the
  batch file's ``.json`` suffix replaced with ``.state.json``), recording
  a SHA-256 hash of the batch file's bytes plus which of its tickets have
  already been created. Re-running against the same, unmodified batch file
  resumes from where a prior, interrupted run left off; the state file is
  deleted on a fully successful run. A batch file whose content changed
  since the state file was written is refused, not silently resumed
  against.

Files read/written
  Reads the batch file and its state file. Writes/reads the same
  ``work_tracker.py`` backlog store (``~/.agent-toolkit/data/backlog/``) that
  ``work_tracker.py`` itself uses, via
  ``work_tracker``'s own primitives (``backlog_lock``, ``load_items``,
  ``save_items``, ``append_journal_event``). Also creates
  ``~/.agent-toolkit/data/to-tickets/`` on every invocation (see
  ``ensure_data_dir``) — the directory the skill has agents write their batch
  files into.

Env vars: none.
Exit codes
  0 success. 1 classified failure with a failure-contract footer on stderr
  (states: batch-invalid, stale-state, slug-collision, store-unreadable);
  2 argument errors (usage); 3 machine-id refusal; 75 a write refused by the
  migration lock (migration-lock or lock-unusable).

Requires Python 3.12+, standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from enum import StrEnum
from pathlib import Path
from typing import NoReturn, NotRequired, TypedDict, cast

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_toolkit_paths  # noqa: E402 — must follow the sys.path.insert above
import cli_common  # noqa: E402
import failure_contract  # noqa: E402
import migration_lock  # noqa: E402
import work_tracker  # noqa: E402
import work_tracker_mutation  # noqa: E402
import work_tracker_storage  # noqa: E402

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "writer"


def _data_dir() -> Path:
    """The batch artifact directory, resolved at each call (never cached)."""
    return agent_toolkit_paths.path_for("ticket-batches")


def ensure_data_dir() -> None:
    """Create the batch artifact directory if it is missing.

    Called once per invocation, before any subcommand runs. It is shared
    artifact storage: the ``to-tickets`` skill has the agent write its batch
    ``.json`` file there with its own file tools, not through this script, and
    agents used to run ``mkdir -p`` defensively first. Guaranteeing it here is
    what lets the skill docs drop that step. Deliberately its own directory,
    never ``grill.py``'s — that one is globbed as a private session store and
    cannot tolerate a non-session file landing in it.
    """
    with migration_lock.shared("ticket-batches"):
        _data_dir().mkdir(parents=True, exist_ok=True)


class RunnerState(StrEnum):
    """The failure states ``to_tickets_runner.py`` can name in its footer."""

    BATCH_INVALID = "batch-invalid"
    STALE_STATE = "stale-state"
    SLUG_COLLISION = "slug-collision"
    MACHINE_ID = "machine-id"
    STORE_UNREADABLE = "store-unreadable"


_ADVICE: dict[RunnerState | failure_contract.SharedState, str] = {
    RunnerState.BATCH_INVALID: "correct the batch file named above and rerun",
    RunnerState.STALE_STATE: (
        "report the stale state and batch files named above to the user and ask "
        "before restoring the original batch bytes or removing the state file"
    ),
    RunnerState.SLUG_COLLISION: (
        "stop and report the colliding ticket id and batch file named above to "
        "the user and ask how to proceed"
    ),
    RunnerState.MACHINE_ID: work_tracker._ADVICE[work_tracker.TrackerState.MACHINE_ID],
    RunnerState.STORE_UNREADABLE: work_tracker._ADVICE[
        work_tracker.TrackerState.STORE_UNREADABLE
    ],
    failure_contract.SharedState.USAGE: (
        "run it with --help to see the arguments, then rerun with a corrected command"
    ),
    failure_contract.SharedState.INTERRUPTED: (
        "rerun unless you interrupted it deliberately"
    ),
    failure_contract.SharedState.UNCLASSIFIED: "stop and report this unexpected failure",
}


class Ticket(TypedDict):
    id: str
    summary: str
    category: str
    context: str
    next_steps: str
    related_files: list[dict[str, object]]
    blocked_by: list[str]
    acceptance: NotRequired[dict[str, object]]
    no_worker: bool | None


class BatchError(Exception):
    """A problem with the batch itself: bad schema, a cycle, an unknown slug."""


class StaleStateError(BatchError):
    """The batch file changed since its recorded state file was written."""


class SlugCollisionError(Exception):
    """A drafted slug collides with an unrelated, pre-existing item."""


def _fail(message: str, state: RunnerState) -> NoReturn:
    """Print a redacted message and raise FailureExit with exit code 1."""
    print(
        failure_contract.redact_markers(message, "to_tickets_runner"),
        file=sys.stderr,
    )
    raise failure_contract.FailureExit(1, state)


def _validate_batch_schema(data: object) -> list[Ticket]:
    """Validate and normalize the raw JSON payload into a list of tickets.

    Raises:
        BatchError: If the payload isn't a well-formed batch (wrong shape,
            missing/mistyped required fields, or a duplicate id).
    """
    if not isinstance(data, list) or not data:
        raise BatchError("batch file must contain a non-empty JSON array")

    tickets: list[Ticket] = []
    seen: set[str] = set()
    for i, entry in enumerate(data):
        if not isinstance(entry, dict):
            raise BatchError(f"batch entry {i} must be a JSON object")

        raw_id = entry.get("id")
        if not isinstance(raw_id, str) or not raw_id:
            raise BatchError(f"batch entry {i} missing required string field 'id'")
        slug_err = work_tracker.validate_slug(raw_id, "to-tickets")
        if slug_err:
            raise BatchError(slug_err)
        if raw_id in seen:
            raise BatchError(f"duplicate id '{raw_id}' within batch")
        seen.add(raw_id)

        summary = entry.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            raise BatchError(f"ticket '{raw_id}' missing required field 'summary'")

        blocked_by = entry.get("blocked_by", [])
        if not isinstance(blocked_by, list) or not all(
            isinstance(b, str) for b in blocked_by
        ):
            raise BatchError(
                f"ticket '{raw_id}' field 'blocked_by' must be a list of strings"
            )

        related_files = entry.get("related_files", [])
        if not isinstance(related_files, list):
            raise BatchError(f"ticket '{raw_id}' field 'related_files' must be a list")

        no_worker = entry.get("no_worker")
        if no_worker is not None and not isinstance(no_worker, bool):
            raise BatchError(f"ticket '{raw_id}' field 'no_worker' must be a boolean")

        acceptance = entry.get("acceptance")
        if acceptance is not None:
            if not isinstance(acceptance, dict):
                raise BatchError(
                    f"ticket '{raw_id}' field 'acceptance' must be an object"
                )
            problems = work_tracker_mutation._validate_acceptance_shape(
                cast(dict[str, object], acceptance)
            )
            if problems:
                raise BatchError(
                    f"ticket '{raw_id}' acceptance: " + "; ".join(problems)
                )

        tickets.append(
            {
                "id": raw_id,
                "summary": summary,
                "category": cast(str, entry.get("category", "feature")),
                "context": cast(str, entry.get("context", "")),
                "next_steps": cast(str, entry.get("next_steps", "")),
                "related_files": cast(list[dict[str, object]], related_files),
                "blocked_by": cast(list[str], blocked_by),
                "no_worker": no_worker,
            }
        )
        if acceptance is not None:
            tickets[-1]["acceptance"] = cast(dict[str, object], acceptance)
    return tickets


def load_batch(path: Path) -> list[Ticket]:
    """Load and validate the batch file at ``path``.

    Raises:
        BatchError: If the file is missing, isn't valid JSON, or fails
            schema validation.
    """
    if not path.exists():
        raise BatchError(f"batch file not found: {path}")
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
        raise BatchError(f"batch file is not valid JSON: {path} ({e})") from e
    return _validate_batch_schema(data)


def validate_batch(path: Path) -> list[Ticket]:
    """Validate and load the batch file at ``path``.

    Wraps :func:`load_batch`.
    """
    return load_batch(path)


def compute_order(tickets: list[Ticket], index: work_tracker.BacklogIndex) -> list[str]:
    """Compute a safe creation order for ``tickets`` from their ``blocked_by`` edges.

    A dependency naming an existing (non-batch) slug is checked against
    ``index`` and otherwise ignored for ordering purposes — it already
    exists, so it can never be part of a cycle with these tickets (an
    existing item's own ``blocked_by`` can only name slugs that already
    existed when *it* was added).

    Raises:
        BatchError: If a ``blocked_by`` entry names a slug that is neither
            in this batch nor in ``index``, or if the batch's own entries
            contain a dependency cycle.
    """
    batch_ids = {t["id"] for t in tickets}
    in_degree: dict[str, int] = dict.fromkeys(batch_ids, 0)
    dependents: dict[str, list[str]] = {tid: [] for tid in batch_ids}

    for ticket in tickets:
        tid = ticket["id"]
        for dep in ticket["blocked_by"]:
            if dep in batch_ids:
                dependents[dep].append(tid)
                in_degree[tid] += 1
            elif dep not in index:
                raise BatchError(
                    f"ticket '{tid}' depends on unknown slug '{dep}' — not in "
                    "this batch and not an existing backlog item"
                )

    queue = sorted(tid for tid in batch_ids if in_degree[tid] == 0)
    order: list[str] = []
    while queue:
        node = queue.pop(0)
        order.append(node)
        newly_ready = []
        for dependent in dependents[node]:
            in_degree[dependent] -= 1
            if in_degree[dependent] == 0:
                newly_ready.append(dependent)
        queue = sorted(queue + newly_ready)

    if len(order) != len(batch_ids):
        remaining = sorted(batch_ids - set(order))
        raise BatchError(f"batch contains a dependency cycle among: {remaining}")
    return order


def plan_order(
    tickets: list[Ticket], index: work_tracker_storage.BacklogIndex
) -> list[str]:
    """Compute a safe creation order for ``tickets`` given existing ``index``.

    Wraps :func:`compute_order`.
    """
    return compute_order(tickets, index)


def _state_path(batch_path: Path) -> Path:
    return batch_path.with_suffix(".state.json")


def _batch_hash(batch_path: Path) -> str:
    return hashlib.sha256(batch_path.read_bytes()).hexdigest()


def load_state(batch_path: Path) -> dict[str, object] | None:
    """Load the state file for ``batch_path``, or ``None`` if absent/unreadable."""
    state_path = _state_path(batch_path)
    if not state_path.exists():
        return None
    try:
        return cast(dict[str, object], json.loads(state_path.read_text()))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        return None


def write_state(batch_path: Path, state: dict[str, object]) -> None:
    """Atomically write ``state`` to ``batch_path``'s state file."""
    cli_common.atomic_write_text(
        _state_path(batch_path), json.dumps(state, indent=2), mode=0o600
    )


def delete_state(batch_path: Path) -> None:
    """Remove ``batch_path``'s state file, if any."""
    _state_path(batch_path).unlink(missing_ok=True)


@contextmanager
def _warn_after_transaction(
    created: list[str], by_id: dict[str, Ticket]
) -> Iterator[None]:
    """Warn per created ticket once the enclosed transaction has been released."""
    try:
        yield
    finally:
        for slug in created:
            with suppress(Exception):
                if text := work_tracker.worker_target_warning(by_id[slug]):
                    print(f"[to-tickets] {slug}: warning — {text}", file=sys.stderr)


def run_batch(
    batch_path: Path,
    open_transaction: Callable[
        [], AbstractContextManager[work_tracker_mutation.BacklogTransaction]
    ] = work_tracker_mutation.mutation_transaction,
) -> list[str]:
    """Run :func:`_run_batch_unlocked` inside ONE migration scope.

    One scope covers the whole batch, from the backlog transaction through
    deleting the state file, so a migration cannot start between creating
    the tickets and cleaning up after them.
    """
    with migration_lock.shared("ticket-batches"):
        return _run_batch_unlocked(batch_path, open_transaction)


def _run_batch_unlocked(
    batch_path: Path,
    open_transaction: Callable[
        [], AbstractContextManager[work_tracker_mutation.BacklogTransaction]
    ] = work_tracker_mutation.mutation_transaction,
) -> list[str]:
    """Create every ticket in ``batch_path``'s batch, resuming if interrupted before.

    Returns:
        The created (or already-created, on resume) ticket slugs, in the
        order they were/are created.

    Raises:
        BatchError: Bad schema, unknown external slug, a dependency cycle,
            or a stale state file (batch content changed since it was
            written).
        SlugCollisionError: A ticket's slug already exists in the backlog
            (or pending) store, and the state file does not already record
            it as created by a prior run of this exact batch.
    """
    tickets = validate_batch(batch_path)
    by_id = {t["id"]: t for t in tickets}
    batch_hash = _batch_hash(batch_path)

    state = load_state(batch_path)
    if state is not None and state.get("batch_hash") != batch_hash:
        raise StaleStateError(
            f"stale state file for {batch_path}: the batch file has changed "
            f"since this state was recorded ({_state_path(batch_path)})"
        )
    added: dict[str, bool] = cast(
        dict[str, bool], (state or {}).get("added", {}) if state else {}
    )

    created: list[str] = []
    with _warn_after_transaction(created, by_id), open_transaction() as tx:
        index = tx.index()
        pending = tx.pending_items()

        order = plan_order(tickets, index)

        for slug in order:
            if added.get(slug):
                created.append(slug)
                continue

            if slug in index or any(p["id"] == slug for p in pending):
                raise SlugCollisionError(
                    f"batch file {batch_path}: slug '{slug}' already exists in "
                    "the backlog store, but this batch's state file does not "
                    "record it as created by this run — likely a naming "
                    "collision with an unrelated item, aborting rather than "
                    "silently linking later tickets to it"
                )

            ticket = by_id[slug]
            req = work_tracker_mutation.NewItemRequest(
                id=slug,
                summary=ticket["summary"],
                category=ticket["category"],
                context=ticket["context"],
                next_steps=ticket["next_steps"],
                related_files=tuple(ticket["related_files"]),
                blocked_by=tuple(ticket["blocked_by"]),
                acceptance=ticket.get("acceptance"),
                no_worker=ticket.get("no_worker"),
            )
            tx.add_item(req)

            added[slug] = True
            created.append(slug)
            write_state(batch_path, {"batch_hash": batch_hash, "added": added})

    delete_state(batch_path)
    return created


def run(batch_path: Path) -> list[str]:
    """Create every ticket in ``batch_path``'s batch, resuming if interrupted before.

    Backward-compatible convenience wrapper delegating to :func:`run_batch`.
    """
    return run_batch(batch_path)


def cmd_run(args: argparse.Namespace) -> None:
    batch_path = Path(args.batch_file).expanduser()
    try:
        created = run_batch(batch_path)
    except work_tracker_storage.StoreLoadError as e:
        _fail(f"[to-tickets] {e}", RunnerState.STORE_UNREADABLE)
    except StaleStateError as e:
        _fail(f"[to-tickets] {e}", RunnerState.STALE_STATE)
    except SlugCollisionError as e:
        _fail(f"[to-tickets] {e}", RunnerState.SLUG_COLLISION)
    except work_tracker_mutation.DuplicateSlugError as e:
        _fail(f"[to-tickets] {batch_path}: {e}", RunnerState.SLUG_COLLISION)
    except (BatchError, work_tracker_mutation.BacklogMutationError) as e:
        _fail(f"[to-tickets] {batch_path}: {e}", RunnerState.BATCH_INVALID)
    except work_tracker_storage.MachineIdError as e:
        # Raised by the backlog lock before any ticket is created.
        print(
            failure_contract.redact_markers(
                f"[to-tickets] {e.plain_message} — no ticket was created",
                "to_tickets_runner",
            ),
            file=sys.stderr,
        )
        raise failure_contract.FailureExit(3, RunnerState.MACHINE_ID) from e

    print(f"Created {len(created)} ticket(s):")
    for slug in created:
        print(f"  {slug}")


def build_parser() -> argparse.ArgumentParser:
    parser = failure_contract.ContractArgumentParser(
        script="to_tickets_runner",
        prog="to_tickets_runner.py",
        description="Create a linked batch of work_tracker.py backlog items "
        "from a confirmed ticket breakdown.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("run", help="create every ticket in a batch file")
    p.add_argument("batch_file", help="path to the batch JSON file")
    p.set_defaults(func=cmd_run)
    return parser


def _main() -> None:
    ensure_data_dir()
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


def main() -> None:
    """Run the CLI; a write refused by the migration lock exits 75 with a footer
    naming ``migration-lock`` or ``lock-unusable``."""
    try:
        failure_contract.run_command(
            "to_tickets_runner",
            _main,
            advice=_ADVICE,
            passthrough=(migration_lock.MigrationLockBusy,),
        )
    except migration_lock.MigrationLockBusy as exc:
        failure_contract.print_migration_lock_refusal(
            "to_tickets_runner", str(exc), state=exc.state, prefix="to-tickets"
        )


if __name__ == "__main__":
    main()
