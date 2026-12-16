#!/usr/bin/env python3
"""worker_run_metrics.py — read-only worker-run metrics report.

Joins the launch ledger to worker sessions and the backlog store and prints,
per model and harness, how worker runs actually behaved: items launched, items
landed, recorded send-back counts classified by fault (``SentBack`` and
``WorkerSB``/``UnknownSB``, with per-fault, unknown and malformed counts in
JSON; each renders ``unmeasured`` only when the journal is unreadable, and
``SentBack`` carries ``†`` when malformed events make classification
incomplete), first-pass landed items over landed (``FirstPass``), median time
and median spend to first write, and total spend per landed item. A send-back
event with an unparseable or missing timestamp, or with missing, non-string
or out-of-enum ``fault``/``reason`` tags, counts as malformed
(``sent_back_malformed``), never as a worker fault; legacy events with neither
tag read as unknown. Send-back events with no usable slug get one stderr
diagnostic line naming the count and first few journal line numbers.

Spend units differ by harness and stay native — never converted or summed
across harnesses: pi is the session's recorded native USD cost (``usage.cost
.total``), agy is distinct model calls, Copilot is native AI Credits from its
session usage events. Every spend column is labelled with its unit; an unmeasurable value
keeps its native unit with a completeness flag, and a harness whose unit is
unassignable renders ``unmeasured`` — never 0 and never USD.

Model labels use one rule: a pi session's label is its full
``provider/modelId:level`` form (from its model_change and thinking_level_change
records), so a worker launched with ``--model opencode-go/mimo-v2.6-pro:high``
and one launched without a flag share a row; the ``:level`` suffix is kept
because the mimo experiment compares thinking levels. The launch-time ``model``
is used only when the session has no model info (e.g. agy).

Flags:
  --json, -j     emit output as JSON (a list of row objects; [] when empty)
  --quiet, -q    suppress non-essential output
  --verbose, -v  emit extra diagnostic messages to stderr

Env vars: AGENT_TOOLKIT_HOME (toolkit root override; must be absolute).
Files read:
  <toolkit-root>/data/launch_log.jsonl
  <toolkit-root>/data/backlog/items.json
  <toolkit-root>/data/backlog/items-archive.json   (archived items; live wins)
  <toolkit-root>/data/backlog/journal.jsonl
  ~/.pi/agent/sessions/**/*.jsonl        (pi worker sessions)
  ~/.gemini/antigravity-cli/conversations/<id>.db   (agy worker sessions)
  ~/.copilot/session-state/<id>/events.jsonl (Copilot worker sessions)
Files written: none.
Exit codes: 0 success; 1 operational error (launch log unreadable); 2 bad usage.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TextIO

import agent_toolkit_paths
import analyze_sessions
import cli_common
import herdr_queue_runner
import work_tracker_types

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "reader"

_AGY_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)

# Native spend unit per worker harness. Copilot's AIC comes from its own
# session event log (``herdr_queue_runner.copilot_session_aic``).
_SPEND_UNITS: dict[str, str] = {
    "pi": "USD",
    "agy": "calls",
    "copilot": "AIC",
}


@dataclass
class Launch:
    """One resolved launch-log worker record."""

    order: int
    ts: datetime | None
    slug: str | None
    harness: str
    session_id: str | None
    launch_model: str | None
    agy_db: str | None = None
    pane: str | None = None


@dataclass(frozen=True)
class SendbackEvent:
    """One parsed ``sendback`` journal event and its classification.

    ``klass`` is ``worker``, ``brief``, ``foreman``, ``unknown`` (a legacy event
    with neither tag) or ``malformed`` (a producer contract error). ``ts`` stays
    the raw journal value.
    """

    slug: str
    ts: object
    klass: str
    line_no: int


@dataclass
class SessionInfo:
    """Measured data for one joined worker session."""

    harness: str
    session_model: str | None
    minutes_to_first_write: float | None
    spend_to_first_write: float | None
    first_write_complete: bool
    total_spend: float | None
    total_spend_complete: bool
    readable: bool
    # Whether this session's TTFW is a real reading (or a real "no write"
    # answer). None means this report does not measure TTFW from the
    # harness's source at all, which keeps the historical ``-`` rendering.
    first_write_minutes_complete: bool | None = None


def _classify_session(
    worker_session: object, worker_harness: object = None
) -> tuple[str, str | None, str | None]:
    """Resolve ``(harness, canonical_session_id, agy_db_path)`` for a launch.

    pi sessions are recorded as their JSONL path; agy sessions as a
    conversation UUID or a ``.db`` path. One agy conversation recorded once as
    a UUID and once as a ``.db`` path resolves to the same canonical id. The
    ``agy_db_path`` is the exact database file to open (the supplied ``.db``
    path, or the default conversations dir for a bare UUID) -- never re-derived
    by appending ``.db`` to a path. A declared harness takes precedence over
    guessing from session shape; absent one, the shape handles legacy rows.
    """
    value = worker_session.strip() if isinstance(worker_session, str) else ""
    declared = (
        worker_harness.strip()
        if isinstance(worker_harness, str) and worker_harness.strip()
        else None
    )
    if not value:
        inferred = ("unknown", None, None)
    elif value.endswith(".jsonl") and value.startswith("/"):
        inferred = ("pi", value, None)
    elif value.endswith(".db"):
        stem = Path(value).stem
        canonical = stem if _AGY_UUID_RE.match(stem) else value
        inferred = ("agy", canonical, value)
    elif _AGY_UUID_RE.match(value):
        db = analyze_sessions._agy_conversations_dir() / f"{value}.db"
        inferred = ("agy", value, str(db))
    else:
        inferred = ("unknown", None, None)
    if declared is None or declared == inferred[0]:
        return inferred
    if declared == "copilot":
        return "copilot", value or None, None
    return declared, None, None


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    """Read JSONL objects, skipping malformed lines.

    A missing file yields ``[]``. Any other ``OSError`` (file exists but cannot
    be read) propagates to the caller, which decides whether that is fatal.
    """
    out: list[dict[str, object]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    out.append(obj)
    except FileNotFoundError:
        return []
    return out


def _read_backlog(work: Path) -> dict[str, dict[str, object]]:
    """Archived and live backlog items as ``slug -> item``, live winning.

    A launch's item may have been archived since it landed; reading only the
    live store would count it as never landed. Live is read first: the
    archive command writes the archive before it drops items from the live
    store, so this order never misses an item that is mid-move.
    """
    live = _read_items(work / "items.json")
    return {**_read_items(work / "items-archive.json"), **live}


def _read_items(path: Path) -> dict[str, dict[str, object]]:
    """Read the backlog store's ``items.json`` as ``slug -> item``; {} on failure."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    items = raw.get("items")
    if not isinstance(items, list):
        return {}
    out: dict[str, dict[str, object]] = {}
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            out[item["id"]] = item
    return out


def _latest_done_ts(path: Path) -> dict[str, str]:
    """Latest journal ``approve``/``done`` event timestamp per slug; {} on failure.

    The journal is append-only, so the last matching line wins.
    """
    out: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return {}
    for line in lines:
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("to_status") != "done":
            continue
        if entry.get("cmd") not in ("approve", "done"):
            continue
        slug, ts = entry.get("slug"), entry.get("ts")
        if isinstance(slug, str) and isinstance(ts, str):
            out[slug] = ts
    return out


def _classify_sendback(entry: dict[str, object]) -> str:
    """Classify one parsed ``sendback`` event as a fault, unknown or malformed.

    A legacy event carries neither ``fault`` nor ``reason`` and reads as
    ``unknown``. Any other event must carry both tags as in-enum strings and a
    parseable ``ts``; a violation is a producer contract error (``malformed``).
    """
    has_fault = "fault" in entry
    has_reason = "reason" in entry
    if not has_fault and not has_reason:
        return "malformed" if _parse_ts(entry.get("ts")) is None else "unknown"
    if has_fault != has_reason:
        return "malformed"
    fault = entry.get("fault")
    reason = entry.get("reason")
    if not isinstance(fault, str) or fault not in work_tracker_types.SENDBACK_FAULTS:
        return "malformed"
    if not isinstance(reason, str) or reason not in work_tracker_types.SENDBACK_REASONS:
        return "malformed"
    if _parse_ts(entry.get("ts")) is None:
        return "malformed"
    return fault


def _sendback_events(path: Path) -> tuple[list[SendbackEvent], list[int]] | None:
    """Every parsed ``sendback`` journal event, classified; ``None`` if unreadable.

    Returns the events carrying a usable string ``slug`` and the 1-based line
    numbers of ``sendback`` events with no usable slug. Each send-back is an
    independent event, so all are returned in order (unlike
    :func:`_latest_done_ts`, which keeps only the last match). ``None`` -- not
    an empty list -- distinguishes an unreadable journal from a readable one
    with no send-backs, so the report renders ``unmeasured`` for the former
    and ``0`` for the latter.
    """
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return None
    out: list[SendbackEvent] = []
    no_slug_lines: list[int] = []
    for line_no, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("cmd") != "sendback":
            continue
        slug = entry.get("slug")
        if not isinstance(slug, str) or not slug.strip():
            no_slug_lines.append(line_no)
            continue
        out.append(
            SendbackEvent(
                slug=slug,
                ts=entry.get("ts"),
                klass=_classify_sendback(entry),
                line_no=line_no,
            )
        )
    return out, no_slug_lines


def _parse_ts(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        _, dt = analyze_sessions.normalize_timestamp(raw)
    except (ValueError, OverflowError):
        return None
    return dt


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    n = len(ordered)
    if n % 2:
        return ordered[n // 2]
    return (ordered[n // 2 - 1] + ordered[n // 2]) / 2.0


def _pi_model_label(path: Path) -> str | None:
    """The session's full model label ``provider/modelId:level``, else None.

    Built from the session's ``model_change`` (provider + modelId) and
    ``thinking_level_change`` (thinkingLevel) records, so a worker launched
    with ``--model opencode-go/mimo-v2.6-pro:high`` and one launched without a
    flag (whose session records the same provider/model/level) share one
    label -- the launch flag is not a separate row. The ``:level`` suffix is
    kept because the mimo experiment compares thinking levels.
    """
    provider: str | None = None
    model_id: str | None = None
    level: str | None = None
    for item in analyze_sessions._iter_jsonl(path, "pi"):
        if isinstance(item, analyze_sessions.SkippedRecord):
            continue
        t = item.get("type")
        if t == "model_change":
            if isinstance(item.get("provider"), str) and item["provider"].strip():
                provider = item["provider"].strip()
            if isinstance(item.get("modelId"), str) and item["modelId"].strip():
                model_id = item["modelId"].strip()
        elif t == "thinking_level_change":
            if (
                isinstance(item.get("thinkingLevel"), str)
                and item["thinkingLevel"].strip()
            ):
                level = item["thinkingLevel"].strip()
    if not model_id:
        return None
    label = f"{provider}/{model_id}" if provider else model_id
    if level:
        label = f"{label}:{level}"
    return label


def _pi_session_info(path: Path) -> SessionInfo:
    """Measure one pi session via the shared milestone scanner (one scan)."""
    session_id, _cwd, model, _start, events, skipped = (
        analyze_sessions._scan_pi_milestone(path)
    )
    io_skips = [s for s in skipped if getattr(s, "kind", None) == "io"]
    if io_skips:
        return SessionInfo(
            harness="pi",
            session_model=None,
            minutes_to_first_write=None,
            spend_to_first_write=None,
            first_write_complete=False,
            total_spend=None,
            total_spend_complete=False,
            readable=False,
            first_write_minutes_complete=False,
        )
    ms = analyze_sessions._milestone_finish(
        harness="pi",
        session_id=session_id,
        cwd=_cwd,
        model=model,
        start=_start,
        events=events,
        repo="/",
    )
    first_spend = ms.spend_to_first_write
    total_spend = ms.total_spend
    if first_spend is not None and not math.isfinite(first_spend):
        first_spend = None
    if total_spend is not None and not math.isfinite(total_spend):
        total_spend = None
    complete = not skipped
    return SessionInfo(
        harness="pi",
        session_model=_pi_model_label(path),
        minutes_to_first_write=ms.minutes_to_first_write,
        spend_to_first_write=first_spend,
        first_write_complete=complete
        and (ms.status != "ok" or ms.first_write_cost_origin == "native"),
        total_spend=total_spend,
        total_spend_complete=complete
        and ms.total_cost_origin not in ("partial", "unavailable"),
        readable=True,
        # pi's milestone owns what its skipped records mean; re-judging that
        # here would change pi's rendered coverage.
        first_write_minutes_complete=True,
    )


def _copilot_session_info(session_id: str) -> SessionInfo:
    """Measure one Copilot session's native AIC spend and time to first write."""
    measured = herdr_queue_runner.copilot_session_aic(session_id)
    first_write = herdr_queue_runner.copilot_first_write(session_id)
    return SessionInfo(
        harness="copilot",
        session_model=None,
        minutes_to_first_write=first_write.minutes,
        spend_to_first_write=None,
        # Spend completeness, not time completeness: the two questions are
        # separate signals (a log can fund a complete spend sum and still say
        # nothing about a write).
        first_write_complete=not measured.unreadable,
        total_spend=measured.aic,
        total_spend_complete=measured.complete,
        readable=not measured.unreadable,
        first_write_minutes_complete=first_write.complete,
    )


def _agy_session_info(db_path: str) -> SessionInfo:
    """Measure one agy conversation's distinct model calls, read-only."""
    measured = analyze_sessions.read_agy_session_calls(Path(db_path))
    readable = not measured.unreadable
    calls = measured.calls if measured.complete else None
    return SessionInfo(
        harness="agy",
        session_model=None,
        minutes_to_first_write=None,
        spend_to_first_write=None,
        first_write_complete=True,
        total_spend=calls,
        total_spend_complete=measured.complete,
        readable=readable,
        # agy's store carries no write tool call, so this report does not
        # measure TTFW for it at all -- not applicable, not "failed".
        first_write_minutes_complete=None,
    )


def _landing_ts(
    item: dict[str, object], done_ts: dict[str, str], slug: str
) -> datetime | None:
    for raw in (item.get("completed_at"), done_ts.get(slug)):
        dt = _parse_ts(raw)
        if dt is not None:
            return dt
    return None


# Harnesses whose TTFW this report measures from their own session source.
# Every other harness's row keeps the historical "-" (not applicable) cell.
_TTFW_HARNESSES = frozenset({"pi", "copilot"})


@dataclass
class Row:
    """Aggregate metrics for one (model, harness) group."""

    harness: str
    model: str
    launched: int = 0
    landed: int = 0
    sent_back_worker: int = 0
    sent_back_brief: int = 0
    sent_back_foreman: int = 0
    sent_back_unknown: int = 0
    sent_back_malformed: int = 0
    first_pass_landed: int = 0
    unjoined: int = 0
    first_write_minutes: list[float] = field(default_factory=list)
    # Measurement units (sessions, plus session-less launches standing in for
    # the session they never recorded) that yielded no TTFW reading.
    first_write_minutes_unmeasured: int = 0
    # Sessions that gave a real TTFW answer -- a reading or a real "no write".
    first_write_minutes_answered: int = 0
    first_write_spend: list[float] = field(default_factory=list)
    first_write_spend_complete: bool = True


def parse_launches(launch_records: list[dict[str, object]]) -> list[Launch]:
    """Resolve the launch log's worker records into :class:`Launch` objects."""
    launches: list[Launch] = []
    for order, rec in enumerate(launch_records):
        if rec.get("kind") != "worker":
            continue
        slug = rec.get("slug")
        slug = slug if isinstance(slug, str) and slug.strip() else None
        model = rec.get("model")
        launch_model = model if isinstance(model, str) and model.strip() else None
        pane = rec.get("pane")
        harness, session_id, agy_db = _classify_session(
            rec.get("worker_session"), rec.get("worker_harness")
        )
        _, ts = analyze_sessions.normalize_timestamp(rec.get("ts"))
        launches.append(
            Launch(
                order=order,
                ts=ts,
                slug=slug,
                harness=harness,
                session_id=session_id,
                launch_model=launch_model,
                agy_db=agy_db,
                pane=pane if isinstance(pane, str) and pane.strip() else None,
            )
        )
    return launches


def session_owners(launches: list[Launch]) -> dict[str, Launch]:
    """Canonical session id -> owning launch (the earliest one referencing it)."""
    owner: dict[str, Launch] = {}
    for launch in launches:
        if launch.session_id is None:
            continue
        existing = owner.get(launch.session_id)
        if existing is None:
            owner[launch.session_id] = launch
            continue
        if launch.ts is not None and (existing.ts is None or launch.ts < existing.ts):
            owner[launch.session_id] = launch
    return owner


def compute_report(
    launch_records: list[dict[str, object]],
    items: dict[str, dict[str, object]],
    done_ts: dict[str, str],
    sendbacks: list[SendbackEvent] | None = None,
) -> list[dict[str, object]]:
    """Pure aggregation: launch records + store data -> per-(model, harness) rows."""
    launches = parse_launches(launch_records)
    owner = session_owners(launches)

    # Session measurements, keyed by canonical session id.
    session_info: dict[str, SessionInfo] = {}
    for session_id in owner:
        if owner[session_id].harness == "pi":
            session_info[session_id] = _pi_session_info(Path(session_id))
        elif owner[session_id].harness == "agy":
            session_info[session_id] = _agy_session_info(owner[session_id].agy_db or "")
        elif owner[session_id].harness == "copilot":
            session_info[session_id] = _copilot_session_info(session_id)

    def launch_model_key(launch: Launch) -> str:
        # One rule, documented in the module docstring: the session's full
        # label (provider/modelId:level) wins for pi so a flagged launch and
        # an unflagged launch of the same model share a row; the launch flag
        # is only a fallback for sessions with no model info (e.g. agy).
        info = session_info.get(launch.session_id or "")
        if info is not None and info.session_model:
            return info.session_model
        if launch.launch_model:
            return launch.launch_model
        return "unknown"

    # Landing launch per landed slug: most recent launch at-or-before the
    # landing timestamp (falling back to the most recent launch).
    by_slug: dict[str, list[Launch]] = defaultdict(list)
    for launch in launches:
        if launch.slug:
            by_slug[launch.slug].append(launch)

    landing_launch: dict[str, Launch] = {}
    for slug, slug_launches in by_slug.items():
        item = items.get(slug)
        if item is None or item.get("status") != "done":
            continue
        land_ts = _landing_ts(item, done_ts, slug)
        eligible = [
            ln
            for ln in slug_launches
            if land_ts is None or ln.ts is None or ln.ts <= land_ts
        ]
        landing_launch[slug] = max(
            eligible or slug_launches,
            key=lambda ln: (ln.ts is not None, ln.ts or datetime.min, -ln.order),
        )

    rows_by_group: dict[tuple[str, str], Row] = {}

    def row_for(harness: str, model: str) -> Row:
        key = (harness, model)
        row = rows_by_group.get(key)
        if row is None:
            row = Row(harness=harness, model=model)
            rows_by_group[key] = row
        return row

    # launched (distinct slugs) + unjoined, per launch record's own group.
    launched_slugs: dict[tuple[str, str], set[str]] = defaultdict(set)
    for launch in launches:
        key = (launch.harness, launch_model_key(launch))
        if launch.slug:
            launched_slugs[key].add(launch.slug)
        joined = (
            launch.session_id is not None and session_info[launch.session_id].readable
        )
        item_ok = launch.slug is not None and launch.slug in items
        row = row_for(*key)
        if not joined:
            row.first_write_spend_complete = False
        if launch.session_id is None and launch.harness in _TTFW_HARNESSES:
            # No session recorded, so nothing can measure this launch's TTFW.
            row.first_write_minutes_unmeasured += 1
        if not joined or not item_ok:
            row.unjoined += 1

    for key, slugs in launched_slugs.items():
        row_for(*key).launched = len(slugs)

    # first-write + landed-spend, attributed to the session's owning group.
    # Per-item session accounting so completeness requires EVERY session of a
    # landed item to be measured (one measured + one missing is incomplete).
    item_account: dict[tuple[str, str], dict[str, list[tuple[float | None, bool]]]] = (
        defaultdict(lambda: defaultdict(list))
    )
    for session_id, info in session_info.items():
        own = owner[session_id]
        key = (own.harness, launch_model_key(own))
        row = row_for(*key)
        if info.readable:
            if info.minutes_to_first_write is not None:
                row.first_write_minutes.append(info.minutes_to_first_write)
            if info.first_write_minutes_complete is False:
                row.first_write_minutes_unmeasured += 1
            elif info.first_write_minutes_complete is True:
                row.first_write_minutes_answered += 1
            if info.spend_to_first_write is not None:
                row.first_write_spend.append(info.spend_to_first_write)
            if not info.first_write_complete:
                row.first_write_spend_complete = False
        else:
            row.first_write_spend_complete = False  # a skipped session
            # Keyed on the harness, not on the session's own flag: the two
            # readers open the log separately, so a spend read that failed
            # while the TTFW read succeeded must still count as unmeasured
            # rather than dropping the session between the two.
            if own.harness in _TTFW_HARNESSES:
                row.first_write_minutes_unmeasured += 1
        if own.slug is not None:
            landed = landing_launch.get(own.slug)
            if (
                landed is not None
                and landed.harness == own.harness
                and (launch_model_key(landed) == launch_model_key(own))
                and (own.ts is None or landed.ts is None or own.ts <= landed.ts)
            ):
                if info.readable:
                    item_account[key][own.slug].append(
                        (info.total_spend, info.total_spend_complete)
                    )
                else:
                    item_account[key][own.slug].append((None, False))

    for launch in launches:
        if launch.session_id is not None or launch.slug is None:
            continue
        landed = landing_launch.get(launch.slug)
        if (
            landed is not None
            and landed.harness == launch.harness
            and launch_model_key(landed) == launch_model_key(launch)
            and (launch.ts is None or landed.ts is None or launch.ts <= landed.ts)
        ):
            key = (launch.harness, launch_model_key(launch))
            item_account[key][launch.slug].append((None, False))

    # landed credit. FirstPass is an item outcome grouped by the landing
    # model: a landed item is first-pass when the journal holds no send-back
    # event at all for its slug, whatever the class or attribution (a
    # send-back can only be recorded while the item is in progress or in
    # review, so no landing timestamp is needed; a reopened item keeps its
    # earlier-cycle send-backs).
    sent_back_slugs = None if sendbacks is None else {event.slug for event in sendbacks}
    for slug, landed in landing_launch.items():
        row = row_for(landed.harness, launch_model_key(landed))
        row.landed += 1
        if sent_back_slugs is not None and slug not in sent_back_slugs:
            row.first_pass_landed += 1

    # send-back credit: each event goes to the launch active when it was
    # received (the most recent launch for the slug at-or-before the event).
    # An event with no such launch is left unattributed, never credited to a
    # future worker. A malformed event whose timestamp is unusable is credited
    # to the slug's most recent launch. ``sendbacks is None`` (unreadable
    # journal) leaves the counts unknown.
    if sendbacks is not None:
        for event in sendbacks:
            slug = event.slug
            slug_launches = by_slug.get(slug)
            if not slug_launches:
                continue
            ts = _parse_ts(event.ts)
            if ts is not None:
                eligible = [
                    ln for ln in slug_launches if ln.ts is not None and ln.ts <= ts
                ]
                if not eligible:
                    continue
                chosen = max(eligible, key=lambda ln: (ln.ts, -ln.order))
            else:
                chosen = max(
                    slug_launches,
                    key=lambda ln: (
                        ln.ts is not None,
                        ln.ts or datetime.min,
                        -ln.order,
                    ),
                )
            row = row_for(chosen.harness, launch_model_key(chosen))
            klass = (
                "malformed" if ts is None or event.klass == "malformed" else event.klass
            )
            if klass == "worker":
                row.sent_back_worker += 1
            elif klass == "brief":
                row.sent_back_brief += 1
            elif klass == "foreman":
                row.sent_back_foreman += 1
            elif klass == "unknown":
                row.sent_back_unknown += 1
            else:
                row.sent_back_malformed += 1

    # assemble output rows
    out: list[dict[str, object]] = []
    for (harness, model), row in sorted(rows_by_group.items()):
        unit = _SPEND_UNITS.get(harness, "unmeasured")
        landed = row.landed
        per_item = item_account.get((harness, model), {})
        measured_sum = 0.0
        covered_items = 0
        all_complete = True
        for sessions in per_item.values():
            item_measured = [s for s, _c in sessions if s is not None]
            if item_measured:
                covered_items += 1
            for value, complete in sessions:
                if value is None:
                    all_complete = False
                else:
                    measured_sum += value
                    if not complete:
                        all_complete = False
        spend_per_landed: dict[str, object] = {
            "value": None,
            "unit": unit,
            "complete": landed > 0 and all_complete and covered_items == landed,
            "covered": covered_items,
            "of": landed,
        }
        if covered_items and math.isfinite(measured_sum):
            spend_per_landed["value"] = measured_sum / covered_items
        median_minutes = _median(row.first_write_minutes)
        median_spend = _median(row.first_write_spend)
        unmeasured_minutes = row.first_write_minutes_unmeasured
        minutes_complete: bool | None = (
            unmeasured_minutes == 0
            if unmeasured_minutes or row.first_write_minutes_answered
            else None
        )
        out.append(
            {
                "harness": harness,
                "model": model,
                "launched": row.launched,
                "landed": landed,
                "sent_back": (
                    None
                    if sendbacks is None
                    else row.sent_back_worker
                    + row.sent_back_brief
                    + row.sent_back_foreman
                    + row.sent_back_unknown
                    + row.sent_back_malformed
                ),
                "sent_back_worker": (
                    None if sendbacks is None else row.sent_back_worker
                ),
                "sent_back_brief": (None if sendbacks is None else row.sent_back_brief),
                "sent_back_foreman": (
                    None if sendbacks is None else row.sent_back_foreman
                ),
                "sent_back_unknown": (
                    None if sendbacks is None else row.sent_back_unknown
                ),
                "sent_back_malformed": (
                    None if sendbacks is None else row.sent_back_malformed
                ),
                "first_pass_landed": (
                    None if sendbacks is None else row.first_pass_landed
                ),
                "unjoined": row.unjoined,
                "first_write": {
                    "median_minutes": median_minutes,
                    "minutes_complete": minutes_complete,
                    "minutes_measured_sessions": len(row.first_write_minutes),
                    "unmeasured_sessions": unmeasured_minutes,
                    "median_spend": median_spend,
                    "spend_unit": unit,
                    "spend_measured_sessions": len(row.first_write_spend),
                    "spend_complete": row.first_write_spend_complete,
                },
                "spend_per_landed": spend_per_landed,
            }
        )
    return out


def _fmt_number(value: object, unit: str, *, per_landed: bool = False) -> str:
    if value is None:
        return f"unmeasured ({unit})" if unit != "unmeasured" else "unmeasured"
    if unit == "USD":
        return f"${float(value):.4f}" + ("/landed" if per_landed else "")
    return f"{float(value):g} {unit}" + ("/landed" if per_landed else "")


def _render_text(rows: list[dict[str, object]], *, quiet: bool, file: TextIO) -> None:
    if not rows:
        cli_common.qprint("no launch records", quiet=quiet, file=file)
        return
    headers = [
        "Harness",
        "Model",
        "Launched",
        "Landed",
        "SentBack",
        "WorkerSB",
        "UnknownSB",
        "FirstPass",
        "Unjoined",
        "MedTTFW",
        "MedSpendTTFW",
        "SpendPerLanded",
    ]
    table: list[list[str]] = []
    any_incomplete = False
    any_partial_median = False
    any_malformed = False
    for r in rows:
        fw = r["first_write"]
        sp = r["spend_per_landed"]
        unmeasured = int(fw["unmeasured_sessions"])
        if fw["median_minutes"] is not None:
            med_ttfw = f"{float(fw['median_minutes']):.1f}m"
            if unmeasured:
                # A median of the measured subset, never presented as whole.
                med_ttfw += "*"
                any_partial_median = True
        elif unmeasured:
            med_ttfw = "unmeasured"
        else:
            med_ttfw = "-"
        med_spend = _fmt_number(fw["median_spend"], fw["spend_unit"])
        per_landed = _fmt_number(sp["value"], sp["unit"], per_landed=True)
        incomplete = not (fw["spend_complete"] and sp["complete"])
        any_incomplete = any_incomplete or incomplete
        if incomplete:
            per_landed += "*"
        sent_back_cell = "unmeasured" if r["sent_back"] is None else str(r["sent_back"])
        if r["sent_back_malformed"]:
            sent_back_cell += "†"
            any_malformed = True
        worker_cell = (
            "unmeasured"
            if r["sent_back_worker"] is None
            else str(r["sent_back_worker"])
        )
        unknown_cell = (
            "unmeasured"
            if r["sent_back_unknown"] is None
            else str(r["sent_back_unknown"])
        )
        first_pass_cell = (
            "unmeasured"
            if r["first_pass_landed"] is None
            else f"{r['first_pass_landed']}/{r['landed']}"
        )
        table.append(
            [
                str(r["harness"]),
                str(r["model"]),
                str(r["launched"]),
                str(r["landed"]),
                sent_back_cell,
                worker_cell,
                unknown_cell,
                first_pass_cell,
                str(r["unjoined"]),
                med_ttfw,
                med_spend,
                per_landed,
            ]
        )
    left_align = set(range(9))
    widths = [
        max(len(h), *(len(row[i]) for row in table)) for i, h in enumerate(headers)
    ]
    fmt = lambda row: "  ".join(  # noqa: E731
        f"{row[i]:<{widths[i]}}" if i in left_align else f"{row[i]:>{widths[i]}}"
        for i in range(len(row))
    )
    cli_common.qprint(fmt(headers), quiet=quiet, file=file)
    cli_common.qprint("  ".join("-" * w for w in widths), quiet=quiet, file=file)
    for row in table:
        cli_common.qprint(fmt(row), quiet=quiet, file=file)
    if any_incomplete or any_partial_median:
        cli_common.qprint(
            "* spend/first-write coverage incomplete (a session was skipped, "
            "partial, or unmeasurable)",
            quiet=quiet,
            file=file,
        )
    if any_malformed:
        cli_common.qprint(
            "† send-back classification incomplete: malformed events",
            quiet=quiet,
            file=file,
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="worker_run_metrics",
        description="Read-only per-model/harness worker-run metrics report.",
    )
    parser.add_argument(
        "--json",
        "-j",
        action="store_true",
        help="emit output as JSON (a list of row objects)",
    )
    cli_common.add_verbosity_args(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    quiet = bool(getattr(args, "quiet", False))
    verbose = bool(getattr(args, "verbose", False))

    launch_path = agent_toolkit_paths.path_for("launch-log")
    work = agent_toolkit_paths.path_for("work-items")

    try:
        launch_records = _read_jsonl(launch_path)
    except OSError as exc:
        print(f"worker_run_metrics: cannot read {launch_path}: {exc}", file=sys.stderr)
        return 1

    items = _read_backlog(work)
    journal_path = work / "journal.jsonl"
    done_ts = _latest_done_ts(journal_path)
    scan = _sendback_events(journal_path)
    if scan is None:
        sendbacks = None
    else:
        sendbacks, no_slug_lines = scan
        if no_slug_lines:
            shown = ", ".join(str(n) for n in no_slug_lines[:5])
            suffix = (
                f" (+{len(no_slug_lines) - 5} more)" if len(no_slug_lines) > 5 else ""
            )
            print(
                f"worker_run_metrics: {len(no_slug_lines)} send-back event(s) "
                f"with no usable slug (journal lines {shown}{suffix})",
                file=sys.stderr,
            )

    if verbose:
        cli_common.vprint(
            f"launch records: {len(launch_records)}; items: {len(items)}",
            verbose=verbose,
        )

    rows = compute_report(launch_records, items, done_ts, sendbacks)

    if args.json:
        print(json.dumps(rows, indent=2))
        return 0

    _render_text(rows, quiet=quiet, file=sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
