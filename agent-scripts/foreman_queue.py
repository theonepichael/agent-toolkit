#!/usr/bin/env python3
"""Pick an unattended foreman run's next items, and keep its per-run ledger.

``herdr_queue_runner.py next|park|unpark|run-add|run-remove|run-status`` is the
CLI; this module holds the rules. ``next`` reads the READY bucket in-process
through ``work_tracker_impl.ready_records`` (the same computation
``work_tracker.py ready`` prints), keeps the items of one repository's main
checkout root, and returns the worker-safe ones that conflict with nothing
already running or already picked. It is re-run after every landing or park;
nothing is cached.

Two items conflict when they share a ``related_files`` path, a mapped test
file, or a ``resource_tags`` entry. The test mapping applies to ``.py`` files
inside a root that has a top-level ``test/`` directory: a module's tests are
``test/test_<module>*.py``, and with none, trailing ``_<segment>``s are
stripped until a stem matches (``work_tracker_impl`` maps to every
``test/test_work_tracker*.py``). The rule is conservative and incomplete: a
shared write no item lists surfaces as a rebase conflict, which parks the item.

The ledger (``<run>-parked.jsonl``) holds park/unpark and membership
add/remove events; ``members`` is in add order, ``all_members`` unions the
runs' ledgers, and a ledger line that cannot be read refuses. The coordinator
file (``<run>-coordinator.json``) names the session that last armed or launched
for the run; the latest write wins.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import cli_common
import migration_lock
from foreman_authority import foreman_dir, validate_run
from work_tracker_impl import (
    item_target_root,
    ready_records,
    resolve_cli_repo_path,
)
from worktree import resolve_backlog_item

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "writer"
TOOLKIT_DATA_VIA = ("foreman_authority",)

_LOCK_SITE = "foreman-park-ledger"
_EVENTS = ("park", "unpark", "add", "remove")


class QueueError(RuntimeError):
    """A pick or ledger request that cannot be answered with certainty."""


class LedgerError(QueueError):
    """A ledger that cannot be read or parsed."""


def ledger_path(run: str) -> Path:
    """Where ``run``'s park ledger lives."""
    return foreman_dir() / f"{validate_run(run)}-parked.jsonl"


def record_coordinator(run: str, session_id: str | None) -> None:
    """Make ``session_id`` the latest coordinator of ``run``, when known."""
    if not session_id:
        return
    with migration_lock.shared(_LOCK_SITE):
        cli_common.atomic_write_text(
            foreman_dir() / f"{validate_run(run)}-coordinator.json",
            json.dumps({"session_id": session_id}) + "\n",
            mode=0o600,
        )


def coordinated_runs(session_id: str) -> list[str]:
    """Runs whose coordinator is ``session_id``; unreadable files never hide a match."""
    runs: list[str] = []
    error: str | None = None
    for path in sorted(foreman_dir().glob("*-coordinator.json")):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            error = error or f"cannot read {path}: {exc}"
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get("session_id"), str):
            error = error or f"{path} is not a coordinator record"
            continue
        if entry["session_id"] == session_id:
            runs.append(path.name.removesuffix("-coordinator.json"))
    if not runs and error is not None:
        raise LedgerError(error)
    return runs


def _record_event(run: str, slug: str, event: str, reason: str | None) -> None:
    record: dict[str, object] = {
        "at": datetime.now(UTC).isoformat(),
        "slug": slug,
        "event": event,
    }
    if reason is not None:
        record["reason"] = reason
    with migration_lock.shared(_LOCK_SITE):
        cli_common.append_jsonl(ledger_path(run), record, on_error="raise", mode=0o600)


def park(run: str, slug: str, reason: str) -> None:
    """Record that ``slug`` is parked in ``run``, and why."""
    if not reason.strip():
        raise QueueError("a park needs a reason")
    _record_event(run, slug, "park", reason)


def unpark(run: str, slug: str) -> None:
    """Release a parked ``slug``; refuse when it is not parked."""
    if slug not in parked(run):
        raise QueueError(f"{slug} is not parked in run {run!r}")
    _record_event(run, slug, "unpark", None)


def parked(run: str) -> dict[str, str]:
    """Each slug currently parked in ``run``, with its park reason."""
    state: dict[str, str] = {}
    for slug, event, entry in _ledger_events(run):
        if event == "park":
            state[slug] = str(entry.get("reason", ""))
        elif event == "unpark":
            state.pop(slug, None)
    return state


def _ledger_events(run: str) -> list[tuple[str, str, dict[str, object]]]:
    path = ledger_path(run)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as exc:
        raise LedgerError(f"cannot read {path}: {exc}") from exc
    events: list[tuple[str, str, dict[str, object]]] = []
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            raise LedgerError(f"{path}:{number} is not JSON: {exc}") from exc
        slug = entry.get("slug") if isinstance(entry, dict) else None
        event = entry.get("event") if isinstance(entry, dict) else None
        if not isinstance(slug, str) or event not in _EVENTS:
            raise LedgerError(f"{path}:{number} is not a ledger entry")
        events.append((slug, event, entry))
    return events


def members(run: str) -> list[str]:
    """The items in ``run`` in add order (a remove then re-add moves it last)."""
    order: list[str] = []
    for slug, event, _entry in _ledger_events(run):
        if event == "add" and slug not in order:
            order.append(slug)
        elif event == "remove" and slug in order:
            order.remove(slug)
    return order


def add(run: str, slugs: Sequence[str]) -> list[str]:
    """Record ``slugs`` as members of ``run``, in order; return the membership."""
    current = members(run)
    for slug in slugs:
        if slug not in current:
            _record_event(run, slug, "add", None)
            current.append(slug)
    return current


def remove(run: str, slugs: Sequence[str]) -> list[str]:
    """Remove ``slugs`` from ``run`` and return the membership."""
    current = members(run)
    for slug in slugs:
        _record_event(run, slug, "remove", None)
        if slug in current:
            current.remove(slug)
    return current


def all_members() -> set[str]:
    """Every slug that is a member of any run's ledger."""
    out: set[str] = set()
    for path in sorted(foreman_dir().glob("*-parked.jsonl")):
        run = path.name.removesuffix("-parked.jsonl")
        out.update(members(run))
    return out


def mapped_test_files(root: Path, path: Path) -> set[Path]:
    """The test files a ``.py`` path under ``root`` maps to (see module doc)."""
    tests = root / "test"
    if path.suffix != ".py" or not tests.is_dir():
        return set()
    try:
        path.relative_to(root)
    except ValueError:
        return set()
    stem = path.stem
    while True:
        found = {candidate.resolve() for candidate in tests.glob(f"test_{stem}*.py")}
        if found or "_" not in stem:
            return found
        stem = stem.rsplit("_", 1)[0]


def conflict_keys(item: Mapping[str, object], root: Path) -> set[tuple[str, str]]:
    """What ``item`` would hold while running: paths, mapped tests, tags."""
    keys: set[tuple[str, str]] = set()
    related = item.get("related_files")
    for entry in related if isinstance(related, list) else []:
        raw = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(raw, str) or not raw:
            continue
        path = Path(raw).expanduser().resolve(strict=False)
        keys.add(("path", str(path)))
        keys.update(("path", str(test)) for test in mapped_test_files(root, path))
    tags = item.get("resource_tags")
    for tag in tags if isinstance(tags, list) else []:
        if isinstance(tag, str):
            keys.add(("tag", tag))
    return keys


def _running_keys(running: Iterable[str], root: Path) -> set[tuple[str, str]]:
    held: set[tuple[str, str]] = set()
    for slug in running:
        item = resolve_backlog_item(slug)
        if item is None:
            raise QueueError(f"--running names {slug!r}, which matches no backlog item")
        held |= conflict_keys(item, root)
    return held


def next_items(
    run: str, repo: str, running: Sequence[str], *, limit: int = 1
) -> dict[str, object]:
    """The next items to launch in ``run`` for ``repo``, and why others wait.

    Returns ``picks`` (at most ``limit``, each conflicting with nothing running
    or picked before it), ``deferred`` (eligible but conflicting now),
    ``skipped`` (READY items of this root no worker may take, with reasons) and
    ``parked`` (slugs parked in this run, with reasons), plus ``unresolved``
    (READY items whose target root cannot be resolved, with reasons).
    """
    if limit < 1:
        raise QueueError("--max must be at least 1")
    root, reason = resolve_cli_repo_path(repo)
    if root is None:
        raise QueueError(reason)
    parked_now = parked(run)
    held = _running_keys(running, root)
    rev, ready = ready_records()

    picks: list[dict[str, object]] = []
    deferred: list[str] = []
    skipped: list[dict[str, object]] = []
    unresolved: list[dict[str, object]] = []
    for item in ready:
        slug = str(item["id"])
        item_root, reason = item_target_root(item)
        if item_root is None:
            unresolved_item: dict[str, object] = {
                "id": slug,
                "target_resolution_reason": reason,
            }
            if item.get("worker_safety_reason"):
                unresolved_item["worker_safety_reason"] = item["worker_safety_reason"]
            unresolved.append(unresolved_item)
            continue
        if item_root != root:
            continue
        if item.get("worker_safe") is not True:
            skipped.append(
                {
                    "id": slug,
                    "worker_safety_reason": item.get(
                        "worker_safety_reason", "not worker-safe"
                    ),
                }
            )
            continue
        if slug in parked_now or slug in running:
            continue
        keys = conflict_keys(item, root)
        if keys & held or len(picks) >= limit:
            deferred.append(slug)
            continue
        picks.append({"id": slug, "summary": item.get("summary", "")})
        held |= keys
    return {
        "rev": rev,
        "repo": str(root),
        "picks": picks,
        "deferred": deferred,
        "skipped": skipped,
        "unresolved": unresolved,
        "parked": parked_now,
    }
