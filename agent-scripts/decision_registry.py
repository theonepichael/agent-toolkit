#!/usr/bin/env python3
"""decision_registry.py — promote settled grill decisions into the decision registry.

Classifies each closed decision in a set of grill sessions into AUTO_PROMOTE /
NEEDS_REVIEW / PENDING_VERIFICATION / SCHEMA_ANOMALY, and — on the write path —
promotes AUTO_PROMOTE decisions out as registry records. A supersede pass keeps
previously-promoted registry records honest against the session data's current
state: a promoted decision that got removed, reopened, revised, or that no
longer classifies as AUTO_PROMOTE has its registry record flipped to "superseded"
(never deleted) so a fresh promotion can replace it.

This is a mechanical, rerunnable pass — no cross-session contradiction
detection, no curation. The CLI is dry-run by default; pass --apply to write.

Also supports --search <query> to look up already-promoted registry records by
keyword without loading the whole store, so a caller (e.g. grill-me's own
pre-step) can check for already-settled facts cheaply. A keyword matches its
literal text or a former script name for the current name it spells (the
clean-break renames recorded in CHANGELOG.md), as a case-insensitive substring
match.

Flags
  --quiet, -q             suppress non-essential output
  --verbose, -v           emit extra diagnostic messages to stderr
  --search <query>        search registry records for QUERY and exit
  --backlog-slug <slug>   with --search, also search <slug>.json
  --include-superseded    with --search, also match superseded records
  --json                  with --search, emit JSON instead of plain text

Files read/written
  The store lives under ``decision_registry/`` in the grill store
  (``~/.agent-toolkit/data/grill/decision_registry``): a ``_global.json``
  plus one ``<backlog_slug>.json`` per scope — today 7 real files. Each file
  is a top-level JSON list of registry records (REGISTRY_SCHEMA_VERSION == 1). A list item is a JSON object (a RegistryRecord); that is the whole of
  the version-1 shape. load_registry_file enforces this container shape and
  raises RegistrySchemaError on anything else: an unreadable or non-UTF-8 file,
  invalid JSON, a list with a non-object item, a JSON object (with or without a
  ``schema`` key), or any scalar. Any later schema is a JSON object carrying an
  integer ``schema`` key; a ``schema`` that is not an integer, or an integer
  other than 1, is an unsupported schema. Only the container shape and version
  are checked — field-level validation of each record is out of scope. No file
  is rewritten by this ticket; the writer is unchanged and today's 7 files stay
  exactly as they are on disk.

  (rename-transition: remove after the clean-break renames.) Until release-7
  the store lived under ``vitals/``; install.sh moves it. While
  the old directory is still present (code updated by ``git pull`` before the
  install ran), or when both directories exist, every CLI mode refuses with a
  classified Error line and footer instead of reading an empty store or
  starting a second one.

Service API
  Beyond argv, the module splits its effects by function name — there is no
  ``apply`` flag below the CLI, and none may be added to ``promote``:

    ``search_registry(registry_dir, keywords, include_superseded, backlog_slug=None)``
      read-only lookup over ``_global.json`` plus at most one backlog file.
    ``classify(sessions, *, registry_dir)``
      read-only pass; previews pending promotions *and* supersedes and never
      writes — it has no write call, not a disabled one.
    ``promote(sessions, *, registry_dir)``
      the only write path; always writes exactly the files the pass dirtied.

  ``registry_dir`` is required on both because a defaulted write target would
  silently mean the live ``~/.agent-toolkit/data/grill/decision_registry`` store. Both take a
  caller-supplied ``list[Session]`` (``grill.Session`` — this module reads
  grill's schema, it does not own it) and never mutate it: each call parses the
  store afresh, so a dry run followed by a write on the same list reports the
  same numbers as the write alone.

  Session completeness is the CLI adapter's job: ``main()`` classifies the
  store with ``grill.scan_sessions()`` and refuses to run when it reports any
  damaged session candidate, because a skipped session is indistinguishable
  from a deleted one to the supersede pass; non-session ``*.json`` files
  parked in the store (a probe-results list, say) are reported on stderr and
  ignored instead of blocking the run. A
  library caller passes its own list and owns that guarantee: hand it a partial
  list and you can supersede registry records whose source sessions are fine.
  The old-directory refusal above is likewise CLI-only; a library caller that
  writes owns it too.

Env vars: none.
Exit codes
  0 success (including a dry run and a search with no hits); 1 classified
  failure with a failure-contract footer on stderr (states: legacy-store,
  registry-path, registry-unreadable, session-damaged, usage); 2 argument
  errors (usage); 75 a write refused by the migration lock (migration-lock or
  lock-unusable).

Requires Python 3.12+.
"""

import json
import os
import stat
import sys
from collections import Counter
from contextlib import ExitStack
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import NoReturn, TextIO, TypedDict, cast

import agent_toolkit_paths
import cli_common
import failure_contract
import grill
import migration_lock
from grill import Decision, Session, is_open

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "writer"


def _data_dir() -> Path:
    """The grill session store, resolved at each call (never cached)."""
    return agent_toolkit_paths.path_for("decisions")


REGISTRY_DIRNAME = "decision_registry"
# rename-transition: remove after the clean-break renames
LEGACY_DIRNAME = "vitals"


def _entry_kind(path: Path) -> str:
    """``"absent"``, ``"dir"`` (a real directory) or ``"other"``, from one
    ``lstat``, so a symlink, dangling or not, is ``"other"``."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return "absent"
    return "dir" if stat.S_ISDIR(mode) else "other"


def _registry_dir_or_exit(data_dir: Path) -> Path:
    """The registry directory under ``data_dir``, or raise FailureExit if unusable.

    rename-transition: remove after the clean-break renames. The store moved
    from ``vitals/`` at install time; code is live from ``git pull``, before
    the move, so refuse rather than read an empty store or start a second one.
    The target is inspected first, so an install's rename landing between the
    two checks reads as already moved.
    """
    new = data_dir / REGISTRY_DIRNAME
    old = data_dir / LEGACY_DIRNAME
    try:
        new_kind = _entry_kind(new)
        old_kind = _entry_kind(old)
    except OSError as exc:
        _fail(f"could not inspect {data_dir}: {exc}", RegistryState.REGISTRY_PATH)
    problem: str | None = None
    state = RegistryState.REGISTRY_PATH
    if old_kind == "absent":
        if new_kind == "other":
            problem = f"{new} exists but is not a directory"
    else:
        if new_kind != "absent":
            problem = f"both {old} and {new} exist"
        elif old_kind == "other":
            problem = f"{old} is not a directory"
        else:
            problem = f"the decision registry is still at {old}"
            state = RegistryState.LEGACY_STORE
    if problem is not None:
        _fail(problem, state)
    return new


VALID_SOURCES = {"user", "defaulted", "assumed", "tested"}
VALID_RESULTS = {"VERIFIED", "DISPUTED", "UNVERIFIABLE"}

# Version 1 is today's on-disk shape: a top-level JSON list whose items are all
# objects. Declared here so readers/CLI can name it; the writer is unchanged and
# no existing file is rewritten. Any later schema is a JSON object carrying an
# integer "schema" key (see load_registry_file).
REGISTRY_SCHEMA_VERSION = 1

AUTO_PROMOTE = "AUTO_PROMOTE"
NEEDS_REVIEW = "NEEDS_REVIEW"
PENDING_VERIFICATION = "PENDING_VERIFICATION"
SCHEMA_ANOMALY = "SCHEMA_ANOMALY"
BUCKETS = (AUTO_PROMOTE, NEEDS_REVIEW, PENDING_VERIFICATION, SCHEMA_ANOMALY)


# ── data model ───────────────────────────────────────────────────────────────
#
# Grill's session shape is imported above rather than restated here:
# ``grill.Session`` is the schema, and loading sessions through
# ``grill.scan_sessions()`` is what keeps this consumer from breaking when that
# schema evolves. ``RegistryRecord`` stays defined here because this module owns
# the decision registry format.


class RegistryRecord(TypedDict, total=False):
    text: str
    reasoning: str
    source_slug: str
    source_decision_id: str
    backlog_slug: str | None
    confidence: str
    promoted_at: str
    status: str
    superseded_at: str
    reason: str


class RegistrySchemaError(ValueError):
    """A decision registry file is unreadable, not the version-1 list shape, or a
    schema this pass doesn't understand.

    Names the offending file in ``path`` and says what is wrong in the message.
    The CLI turns it into a classified nonzero-exit refusal with a footer and
    no traceback, so a malformed store fails loudly instead of crashing on a
    downstream field.
    """

    path: Path

    def __init__(self, message: str, path: Path) -> None:
        super().__init__(message)
        self.path = path


class RegistryState(StrEnum):
    """The failure states ``decision_registry.py`` can name in its footer."""

    LEGACY_STORE = "legacy-store"
    REGISTRY_PATH = "registry-path"
    REGISTRY_UNREADABLE = "registry-unreadable"
    SESSION_DAMAGED = "session-damaged"


_ADVICE: dict[RegistryState | failure_contract.SharedState, str] = {
    RegistryState.LEGACY_STORE: (
        "report that the registry is still at the old location and ask the user "
        "to run install.sh, which moves it, then rerun"
    ),
    RegistryState.REGISTRY_PATH: (
        "report the path conflict named above to the user and ask how to resolve "
        "it, then rerun"
    ),
    RegistryState.REGISTRY_UNREADABLE: (
        "stop and report the registry file and error above; do not edit, "
        "recreate or restore the registry yourself"
    ),
    RegistryState.SESSION_DAMAGED: grill._ADVICE[grill.GrillState.SESSION_DAMAGED],
    failure_contract.SharedState.USAGE: (
        "run it with --help to see the flags, correct the arguments, then rerun"
    ),
    failure_contract.SharedState.INTERRUPTED: (
        "rerun the command unless it was you who interrupted it"
    ),
    failure_contract.SharedState.UNCLASSIFIED: "stop and report this unexpected error",
}


def _fail(
    message: str,
    state: RegistryState | failure_contract.SharedState,
) -> NoReturn:
    """Print a redacted ``Error:`` line and raise FailureExit carrying state."""
    print(
        failure_contract.redact_markers(f"Error: {message}", "decision_registry"),
        file=sys.stderr,
    )
    raise failure_contract.FailureExit(1, state)


DecisionKey = tuple[str, str]


# ── helpers ───────────────────────────────────────────────────────────────────


def now_iso() -> str:
    return datetime.now().isoformat()


def build_decision_lookup(sessions: list[Session]) -> dict[DecisionKey, Decision]:
    lookup: dict[DecisionKey, Decision] = {}
    for session in sessions:
        for decision in session["decisions"]:
            lookup[(session["slug"], decision["id"])] = decision
    return lookup


def load_registry_file(path: Path) -> list[RegistryRecord]:
    """Parse one registry file and enforce the version-1 container shape.

    Version 1 is today's on-disk shape: a top-level JSON list whose items are
    all objects. An unreadable or non-UTF-8 file, invalid JSON, a list with a
    non-object item, an object (with or without a ``schema`` key), or any other
    scalar all raise RegistrySchemaError naming ``path``. The writer is unchanged
    and no existing file is rewritten — only the reader gains this guard. Scope
    is the container shape and version only; field-level validation of each
    record is a non-goal of this module.
    """
    if not path.exists():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RegistrySchemaError(f"cannot read {path}: {exc}", path) from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RegistrySchemaError(f"invalid JSON in {path}: {exc}", path) from exc
    if isinstance(data, list):
        if all(isinstance(item, dict) for item in data):
            return cast(list[RegistryRecord], data)
        raise RegistrySchemaError(
            f"registry schema 1 is a list of objects, but {path} holds a "
            "non-object list item",
            path,
        )
    if isinstance(data, dict):
        if "schema" not in data:
            raise RegistrySchemaError(
                f"registry file {path} is a JSON object without a 'schema' key; "
                "version 1 is a top-level list",
                path,
            )
        schema = data.get("schema")
        if isinstance(schema, bool) or not isinstance(schema, int):
            raise RegistrySchemaError(
                f"invalid schema value {schema!r} in {path}: 'schema' must be an integer",
                path,
            )
        if schema == 1:
            raise RegistrySchemaError(
                f"registry schema 1 is a top-level JSON list, not an object, in {path}",
                path,
            )
        raise RegistrySchemaError(
            f"unsupported registry schema {schema} in {path}", path
        )
    raise RegistrySchemaError(
        f"registry file {path} must be a top-level JSON list (schema 1), not "
        f"{type(data).__name__}",
        path,
    )


def registry_path(registry_dir: Path, backlog_slug: str | None) -> Path:
    return registry_dir / f"{backlog_slug or '_global'}.json"


# ── search ────────────────────────────────────────────────────────────────────

# Former script names keyed by the current name, from the clean-break renames
# recorded in CHANGELOG.md. Stored registry records keep the old spellings, so
# this table is permanent historical-data compatibility (not transition code).
# Removed features (e.g. swarm) are not renames and get no row.
FORMER_SCRIPT_NAMES: dict[str, tuple[str, ...]] = {
    "uninstall_state": ("depart",),
    "uninstall": ("depart",),
    "guidance_audit": ("refresh_guidance",),
    "herdr_queue_runner": ("herdr_delegate",),
    "decision_registry": ("vitals", "vitals_promotion"),
    "adversarial_review": ("second_opinion",),
    "work_tracker": ("dev_status", "devstatus"),
}


def _former_spellings(keyword: str) -> list[str]:
    """``keyword`` with a current script name in it swapped for each former one."""
    name = keyword.lower().replace("-", "_")
    return [
        name.replace(current, former)
        for current, formers in FORMER_SCRIPT_NAMES.items()
        if current in name
        for former in formers
    ]


def matches_query(record: RegistryRecord, keywords: list[str]) -> bool:
    """True iff every keyword matches text or reasoning, literally or via a
    former script name (case-insensitive substring match).

    A keyword matches when the keyword itself or one of its former script
    names (FORMER_SCRIPT_NAMES, swapped into the keyword) is a substring of
    text or reasoning; former spellings compare against the haystack with
    separators normalized to underscores. No length filtering: substring
    matching can't distinguish a short stopword ("of", "is") from a short
    domain term ("ci", "cd", "ui", "db"), so every keyword is used as given.
    """
    if not keywords:
        raise ValueError("keywords must not be empty")
    haystack = f"{record.get('text', '')} {record.get('reasoning', '')}".lower()
    normalized = haystack.replace("-", "_")
    return all(
        keyword.lower() in haystack
        or any(former in normalized for former in _former_spellings(keyword))
        for keyword in keywords
    )


def search_registry(
    registry_dir: Path,
    keywords: list[str],
    include_superseded: bool,
    backlog_slug: str | None = None,
) -> list[RegistryRecord]:
    """Search _global.json (plus <backlog_slug>.json if given) for matches.

    Deliberately not a glob over every *.json in registry_dir: that would let
    a search from one project's session surface unrelated projects'
    decisions once other backlog-scoped files start existing. Global
    matches come first, then backlog-scoped matches, each in on-disk record
    order. `backlog_slug == "_global"` is a no-op, not a second load of the
    same file.

    The mirror-image decision lives in ``_plan()``'s supersede pass, which
    *does* glob the whole store -- it has to see every record to keep it
    honest. Those two loaders stay separate on purpose; sharing one would
    either make search leak across projects or make the supersede pass blind
    to backlog-scoped files.
    """
    if not keywords:
        raise ValueError("keywords must not be empty")
    paths = [registry_dir / "_global.json"]
    if backlog_slug and backlog_slug != "_global":
        paths.append(registry_dir / f"{backlog_slug}.json")

    results: list[RegistryRecord] = []
    for path in paths:
        for record in load_registry_file(path):
            if not include_superseded and record.get("status") != "active":
                continue
            if matches_query(record, keywords):
                results.append(record)
    return results


def print_search_results(
    results: list[RegistryRecord],
    as_json: bool,
    quiet: bool = False,
    file: TextIO | None = None,
) -> None:
    if as_json:
        cli_common.qprint(json.dumps(results, indent=2), quiet=quiet, file=file)
        return
    if not results:
        cli_common.qprint("no matching registry records", quiet=quiet, file=file)
        return
    blocks = []
    for record in results:
        backlog_slug = record.get("backlog_slug") or "global"
        blocks.append(
            f"[{record.get('source_slug')}] {record.get('source_decision_id')}  "
            f"(status: {record.get('status')}, backlog_slug: {backlog_slug})\n"
            f"text: {record.get('text', '')}\n"
            f"reasoning: {record.get('reasoning', '')}"
        )
    cli_common.qprint("\n\n".join(blocks), quiet=quiet, file=file)


# ── classification ───────────────────────────────────────────────────────────


def anomaly_reason(decision: Decision) -> str:
    reasons: list[str] = []
    source = decision.get("source")
    if source not in VALID_SOURCES:
        reasons.append(f"invalid source {source!r}")
    verdict = decision.get("verdict")
    if verdict is not None and verdict.get("result") not in VALID_RESULTS:
        reasons.append(f"invalid verdict.result {verdict.get('result')!r}")
    return "; ".join(reasons) or "unspecified anomaly"


def classify_decision(decision: Decision) -> str:
    """Classify one closed decision. Caller must have already filtered out open ones."""
    source = decision.get("source")
    verdict = decision.get("verdict")
    if source not in VALID_SOURCES:
        return SCHEMA_ANOMALY
    if verdict is not None and verdict.get("result") not in VALID_RESULTS:
        return SCHEMA_ANOMALY

    vresult = verdict.get("result") if verdict else None
    if source == "user" and vresult == "VERIFIED":
        return AUTO_PROMOTE
    if (
        source in ("assumed", "defaulted")
        or vresult in ("DISPUTED", "UNVERIFIABLE")
        or (source == "tested" and verdict is None)
    ):
        return NEEDS_REVIEW
    return PENDING_VERIFICATION


def needs_review_reason(decision: Decision) -> str:
    """Which NEEDS_REVIEW sub-condition fired, in priority order (for the breakdown)."""
    source = decision.get("source")
    verdict = decision.get("verdict")
    vresult = verdict.get("result") if verdict else None
    if vresult in ("DISPUTED", "UNVERIFIABLE"):
        return "disputed_unverifiable"
    if source in ("assumed", "defaulted"):
        return "assumed_defaulted"
    if source == "tested" and verdict is None:
        return "tested_no_verdict"
    return "unknown"  # unreachable given classify_decision's NEEDS_REVIEW condition


# ── supersede pass ───────────────────────────────────────────────────────────


def supersede_reason(
    record: RegistryRecord, lookup: dict[DecisionKey, Decision]
) -> str | None:
    """Return why ``record`` should be superseded, or None if it's still valid."""
    key = (record.get("source_slug", ""), record.get("source_decision_id", ""))
    current = lookup.get(key)
    if current is None:
        return "source decision no longer exists in session (removed)"
    if is_open(current):
        return "source decision is open again"
    bucket = classify_decision(current)
    if bucket != AUTO_PROMOTE:
        return f"source decision no longer meets auto-promote criteria (now {bucket})"
    if current.get("decision") != record.get("text") or current.get(
        "reasoning", ""
    ) != record.get("reasoning", ""):
        return "source decision text/reasoning revised post-promotion"
    return None


# ── report ───────────────────────────────────────────────────────────────────


class Report(TypedDict):
    sessions_scanned: int
    total_decisions: int
    open_decisions: int
    bucket_counts: dict[str, int]
    promoted_count: int
    superseded_count: int
    anomaly_entries: list[tuple[str, str, str]]  # (session_slug, decision_id, reason)
    dirty_registry_paths: list[Path]


Store = dict[Path, list[RegistryRecord]]


def _plan(sessions: list[Session], registry_dir: Path) -> tuple[Report, Store]:
    """Compute the whole promotion pass without writing anything.

    Returns the report plus the full post-pass store (every file the pass read
    or would write, keyed by path) so the caller can persist it. Reads are
    complete before this returns, so a malformed registry file aborts here --
    before any caller gets a chance to write a half-applied store.
    """
    lookup = build_decision_lookup(sessions)

    # supersede pass — load every existing registry file and re-check each
    # active record against current session state. This globs the whole store
    # on purpose (see search_registry' opposite choice).
    existing_paths = (
        sorted(registry_dir.glob("*.json")) if registry_dir.exists() else []
    )
    store: Store = {p: load_registry_file(p) for p in existing_paths}
    superseded_count = 0
    dirty_paths: set[Path] = set()
    for path, records in store.items():
        for record in records:
            if record.get("status") != "active":
                continue
            reason = supersede_reason(record, lookup)
            if reason is not None:
                record["status"] = "superseded"
                record["superseded_at"] = now_iso()
                record["reason"] = reason
                superseded_count += 1
                dirty_paths.add(path)

    # classify every closed decision
    bucket_counts: Counter[str] = Counter()
    open_decisions = 0
    total_decisions = 0
    auto_promote_items: list[tuple[Session, Decision]] = []
    anomaly_entries: list[tuple[str, str, str]] = []

    for session in sessions:
        for decision in session["decisions"]:
            total_decisions += 1
            if is_open(decision):
                open_decisions += 1
                continue
            bucket = classify_decision(decision)
            bucket_counts[bucket] += 1
            if bucket == AUTO_PROMOTE:
                auto_promote_items.append((session, decision))
            elif bucket == SCHEMA_ANOMALY:
                anomaly_entries.append(
                    (session["slug"], decision["id"], anomaly_reason(decision))
                )

    # promote pass — append a fresh registry record for each AUTO_PROMOTE
    # decision that doesn't already have a matching active record.
    promoted_count = 0
    for session, decision in auto_promote_items:
        path = registry_path(registry_dir, session.get("backlog_slug"))
        records = store.setdefault(path, [])
        already_promoted = any(
            r.get("status") == "active"
            and r.get("source_slug") == session["slug"]
            and r.get("source_decision_id") == decision["id"]
            and r.get("text") == decision["decision"]
            and r.get("reasoning", "") == decision.get("reasoning", "")
            for r in records
        )
        if already_promoted:
            continue
        records.append(
            {
                "text": cast(str, decision["decision"]),
                "reasoning": decision.get("reasoning", ""),
                "source_slug": session["slug"],
                "source_decision_id": decision["id"],
                "backlog_slug": session.get("backlog_slug"),
                "confidence": "verified",
                "promoted_at": now_iso(),
                "status": "active",
            }
        )
        promoted_count += 1
        dirty_paths.add(path)

    report: Report = {
        "sessions_scanned": len(sessions),
        "total_decisions": total_decisions,
        "open_decisions": open_decisions,
        "bucket_counts": {b: bucket_counts.get(b, 0) for b in BUCKETS},
        "promoted_count": promoted_count,
        "superseded_count": superseded_count,
        "anomaly_entries": anomaly_entries,
        "dirty_registry_paths": sorted(dirty_paths),
    }
    return report, store


def classify(sessions: list[Session], *, registry_dir: Path) -> Report:
    """Run the whole pass read-only: report what it *would* promote and supersede.

    Read-only by construction, not by a flag -- there is no write call here, and
    it cannot create ``registry_dir`` (the parent ``mkdir`` lives in
    ``cli_common.atomic_write_text``, reached only from ``promote()``). Pass a
    complete session list: an incomplete one previews a bogus set of supersedes
    (the CLI guards this; see the Service API section of the module docstring).
    """
    report, _store = _plan(sessions, registry_dir)
    return report


def promote(sessions: list[Session], *, registry_dir: Path) -> Report:
    """Run the pass and write every file it dirtied. Always writes.

    The module's only mutating entry point. ``registry_dir`` is required so no
    call can write the live store by omission; a run with nothing dirty writes
    nothing, and the store directory is not created.
    """
    report, store = _plan(sessions, registry_dir)
    for path in report["dirty_registry_paths"]:
        # cli_common.atomic_write_text creates the parent directory, and this
        # is reached only from promote()'s write loop -- so a dry run cannot
        # create the store.
        cli_common.atomic_write_text(
            path, json.dumps(store[path], indent=2), mode=0o600
        )
    return report


def print_report(report: Report, apply: bool, quiet: bool = False) -> None:
    mode = "APPLIED" if apply else "DRY RUN (pass --apply to write)"
    cli_common.qprint(f"── decision-registry: {mode} ──", quiet=quiet)
    cli_common.qprint(f"sessions scanned:    {report['sessions_scanned']}", quiet=quiet)
    cli_common.qprint(f"total decisions:     {report['total_decisions']}", quiet=quiet)
    cli_common.qprint(f"open (skipped):      {report['open_decisions']}", quiet=quiet)
    cli_common.qprint("bucket counts (closed decisions):", quiet=quiet)
    for bucket in BUCKETS:
        cli_common.qprint(
            f"  {bucket:<20} {report['bucket_counts'][bucket]}", quiet=quiet
        )
    cli_common.qprint(f"promoted this run:   {report['promoted_count']}", quiet=quiet)
    cli_common.qprint(f"superseded this run: {report['superseded_count']}", quiet=quiet)
    cli_common.qprint(
        f"schema anomalies:    {len(report['anomaly_entries'])}", quiet=quiet
    )
    if report["anomaly_entries"]:
        for slug, decision_id, reason in report["anomaly_entries"]:
            cli_common.qprint(f"  ANOMALY {slug}:{decision_id} — {reason}", quiet=quiet)
    if apply:
        for path in report["dirty_registry_paths"]:
            cli_common.qprint(f"registry written: {path}", quiet=quiet)


def _main() -> None:
    # Literal, not ``__doc__``: argparse's description is also the text
    # ``gen_interfaces.py`` extracts for INTERFACES.md's ``CLI (argparse)`` line,
    # and its resolver reads only a string literal or a bare ``__doc__`` name --
    # an expression like ``__doc__.splitlines()[0]`` extracts as "no
    # ``description=`` set", silently dropping the description from the
    # inventory. A bare ``__doc__`` would work but dumps the whole docstring
    # (Flags and Service API sections included) into --help. Same tradeoff
    # grill.py already made. ``CliPassTests`` pins this string to the
    # docstring's first line so the two cannot drift.
    parser = failure_contract.ContractArgumentParser(
        script="decision_registry",
        description="decision_registry.py — promote settled grill decisions into the decision registry.",
    )
    cli_common.add_verbosity_args(parser)
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="grill session data directory (default: the toolkit data root's grill/)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write registry files (default: dry-run, prints only)",
    )
    parser.add_argument(
        "--search",
        metavar="QUERY",
        help="search registry records for QUERY (space-separated keywords, "
        "AND-combined; a keyword also matches a former script name as a "
        "substring) and exit",
    )
    parser.add_argument(
        "--backlog-slug",
        metavar="SLUG",
        help="with --search, also search <SLUG>.json (default: _global.json only)",
    )
    parser.add_argument(
        "--include-superseded",
        action="store_true",
        help="with --search, also match superseded records",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="with --search, emit matching records as a JSON list instead of "
        "plain text",
    )
    args = parser.parse_args()

    # --search reads only the decision registry, so it dispatches before sessions are
    # loaded: the strict-input guard below must never block a cheap lookup.
    if args.search is not None:
        keywords = args.search.split()
        if not keywords:
            _fail(
                "--search query must contain at least one keyword.",
                failure_contract.SharedState.USAGE,
            )
        try:
            data_dir = args.data_dir if args.data_dir is not None else _data_dir()
            results = search_registry(
                _registry_dir_or_exit(data_dir),
                keywords,
                args.include_superseded,
                args.backlog_slug,
            )
        except RegistrySchemaError as exc:
            _fail(str(exc), RegistryState.REGISTRY_UNREADABLE)
        print_search_results(results, args.json, quiet=getattr(args, "quiet", False))
        return

    # grill.scan_sessions() classifies each *.json entry in the store by name
    # and shape: readable sessions, damaged session candidates, and non-session
    # files (a probe-results list parked there). A damaged candidate looks
    # exactly like a deleted session to the supersede pass, so --apply would
    # flip still-valid records to "superseded" off a partial read; refuse both
    # modes rather than preview a misleading report. Non-sessions are warned
    # about and left out of the counts, so they never block the run. The scan
    # does not recurse into the decision_registry subdirectory.
    # --apply reads the sessions and the store and then writes the store, so
    # the whole operation runs inside one migration scope: nothing may move
    # between the read and the write. A dry run only reads and takes none.
    with ExitStack() as scope:
        if args.apply:
            scope.enter_context(migration_lock.shared("decision-registry"))
        data_dir = args.data_dir if args.data_dir is not None else _data_dir()
        # Inside the --apply lock scope, so it cannot race the install-time move.
        registry_dir = _registry_dir_or_exit(data_dir)
        scan = grill.scan_sessions(data_dir=data_dir)
        grill.warn_store_scan(scan, script="decision_registry")
        sessions = [session for _, session in scan["sessions"]]
        if scan["damaged"]:
            damaged = len(scan["damaged"])
            _fail(
                f"{damaged} of {damaged + len(sessions)} grill session "
                f"file(s) in {data_dir} could not be read; refusing to run.",
                RegistryState.SESSION_DAMAGED,
            )

        try:
            if args.apply:
                report = promote(sessions, registry_dir=registry_dir)
            else:
                report = classify(sessions, registry_dir=registry_dir)
        except RegistrySchemaError as exc:
            _fail(str(exc), RegistryState.REGISTRY_UNREADABLE)
    print_report(report, args.apply, quiet=getattr(args, "quiet", False))


def main() -> None:
    """Run the CLI; a write refused by the migration lock exits 75 with a footer
    naming ``migration-lock`` or ``lock-unusable``."""
    try:
        failure_contract.run_command(
            "decision_registry",
            _main,
            advice=_ADVICE,
            passthrough=(migration_lock.MigrationLockBusy,),
        )
    except migration_lock.MigrationLockBusy as exc:
        failure_contract.print_migration_lock_refusal(
            "decision_registry", str(exc), state=exc.state
        )


if __name__ == "__main__":
    main()
