#!/usr/bin/env python3
r"""Launch supported agents in herdr tabs to work backlog items; a worker launch
prints a `commit_approval` field with that harness's commit-gate transport.

Owns the launch recipe so no session has to re-derive it: one worker per
backlog item, which the foreman then watches, answers, and lands.

Three invariants, each a mistake that actually happened on 2026-09-03 while
doing this by hand:

* ``PI_AGENT_UNATTENDED=1`` goes on ``tab create``, never on ``agent start``.
  ``permission-gate.ts`` reads it at module load, before pi's first tool call,
  and fails closed on anything but exactly ``"1"``. Without it the agent stalls
  on a permission dialog while herdr still reports it as ``working``.
* ``--model`` reaches pi only after a bare ``--``. Handed to ``herdr agent
  start`` directly it is an unknown flag to herdr itself.
* An item no worker may take is refused: one that opted out (``no_worker``),
  whose ``related_files`` do not resolve to exactly one repository, or whose
  repository is listed in the backlog config's ``worker_unsafe_repos`` (the
  harness's own repo, for one: a worker cannot safely edit the code it is
  running).

That check is ``work_tracker``'s ``worker_safety``, imported rather than
repeated, so the two cannot drift. The slug is never consulted.

Known limitation this script cannot detect or route around: when the
calling session is a Claude Code session running in Auto Mode, every
``herdr agent start`` call this module makes -- any ``--kind`` -- can be
denied by Claude Code's own undocumented auto-mode classifier, a gate
independent of settings.json permission rules. See the foreman skill's
"Known limitation" section (``templates/foreman.md.tmpl``) for the
workaround.

A bare ``agent start`` timeout (herdr's own "timed out waiting for agent
startup") has been observed to be transient, so ``spawn_in_new_tab`` retries
it a bounded number of times -- each attempt against a brand new tab/pane,
never the one the timeout gave up on -- before treating it as a hard
failure. Any other failure still fails on the first attempt, unchanged.

``watch --cost-cap-agent``/``--cost-cap-total``/``--cost-cap-watched`` add spend
caps measured from pi's session JSONL -- pi's own price-table estimate, never
provider billing. ``--cost-cap-watched`` caps the summed cost of the watched
agents' sessions only, while ``--cost-cap-total`` keeps its day-wide meaning.
``watch --aic-cap-agent``/``--aic-cap-watched`` add separate native-AIC caps
for Copilot sessions read from their ``events.jsonl`` files.
``watch --call-cap-agent``/``--call-cap-total`` add call-count caps for agy
workers measured from distinct request IDs in gen_metadata SQLite tables.
They read the conversation the pane's launch recorded (its launch-log
``worker_session``), never a child ``agy -p`` session herdr may report for the
same pane; child-session calls are not counted toward the cap.
``watch --elapsed-cap-agent``/``--elapsed-cap-total`` provide elapsed-time
caps used strictly as fallback when an agy session database is unreadable.
With caps set, reports carry corresponding ``cost``, ``calls``, ``aic``, or
``elapsed`` objects, alerting on ``over_cap``, ``unmeasured``, or
``incomplete`` (fail closed). ``--ack-cost`` takes the alert's printed ``ack``
token. ``watch --planning-note-usd`` adds a report-only planning note for a
watched pi worker whose session spend reaches the threshold with no file
written yet (reusing ``analyze_sessions``' first-write detection); the note is
level-triggered and acked like a cost alert via the same ``--ack-cost``, so it
fires once per worker per session and never stops, prompts, or messages the
worker.

``watch`` also backfills each watched worker's session id into the launch
ledger the first time it observes the worker's session (keyed by pane, never
the truncated agent name; see ``_record_worker_session``), so the foreman no
longer copies agent-to-session links by hand.

For an agy worker, ``watch`` reads its own conversation database's
``steps.status`` rows: status 1 (queued) and 2 (running) are work in flight
and hold a ``done``/``idle`` settle back, while status 9 (waiting on agy's
permission prompt) reports ``blocked`` attention; any other unknown status
refuses. When herdr reports a different agy conversation id for the pane than
the launch recorded, these step reads and the call/elapsed caps measure the
recorded session, not the herdr-reported one.

A watched Copilot worker's turn failure is read from its own ``events.jsonl``:
a ``session.error`` after its last user turn makes the report carry a
``failed`` attention status plus an ``errors`` entry with the provider's
message (``errors`` is added to the report only when something is there). A
failed turn is never reported as a plain ``done`` -- herdr's pane status says
done/idle after the provider call failed, which is exactly the miss. An
``errors`` entry with ``"message": null`` and a ``problems`` list means the
log could not be read or classified (``unreadable``,
``unparseable-error@line:N``, ``unrecognised-error@line:N``): that is reported
fail-closed instead of counting as no error, and the pane status is left alone.
``--ack-error`` takes the entry's printed ``ack`` token; it silences a confirmed
error and that turn's own ``done``/``idle`` status, while a later user turn
clears the error by itself. A reading problem is not acked as a confirmed
failure. The session id comes from live agent metadata only (never the launch
ledger, whose newest row for a reused pane can name an older session).

A worker's fail-closed guard deny is read from the audit JSONL: a
``worker-guard-error`` row whose ``worker`` matches a watched member's launch
ledger slug reports ``attention.<name>.status`` ``failed`` even while the pane
says ``working``, with an ``errors`` entry acked through ``--ack-error``.
Reports carry the worker slug; names are resolved from the ledger at report
time. Rows older than that launch are ignored; a fresh cursor starts at EOF
and reads only the new tail, so a 21 MB shared log is not rescanned every
poll. Reporting never acknowledges: un-acked events are kept in watch state
and re-reported until acked, and a later deny reports again. One ``errors``
entry per agent: a guard deny replaces any Copilot entry, a guard problem
only fills an empty slot, and the oldest of several wins. An unreadable or
unparseable trail is a ``problems`` entry, not no errors; an absent trail is
empty.

AIC caps likewise fail closed when Copilot's event vocabulary drifts: an
active session with a renamed usage record reports ``unmeasured`` with
``unrecognised-usage@line:N`` in ``problems``, and one with assistant activity
in a closed turn and no usage record is ``incomplete`` with
``no-usage-record@line:N``. Live watch polls treat a positively identified,
still-open first turn as in flight rather than missing usage; historical and
direct-reader callers keep the fail-closed default. A markerless assistant
activity log also stays fail-closed; an empty or prompt-only log stays a real zero.
Prefixed user/error boundaries and mismatched turn ends revoke the live
exemption and also stay fail-closed.

``handoff`` answers "what did this worker hand off?" from the worker's own
session record rather than the pane alone — pi's session JSONL, Copilot's
per-session ``events.jsonl`` for the session id the launch assigned, or agy's
conversation transcript under ``~/.gemini/antigravity-cli/brain/`` — because a
pane whose view is not at its latest output (herdr's "Jump to latest message")
hides the ``FOREMAN-HANDOFF`` line entirely. The worker's harness is resolved
once, from live herdr metadata first and the launch ledger second, so a reused
pane's older row never answers for the launch running in it now; an agy
transcript that cannot be read or has an unrecognised shape, or a pi session
log with a malformed terminated line, is a refusal (exit 2), never a silent
pane fallback. ``answer`` never reads the pane: for pi it finds the open
``question`` call in the session log and hands the decision to the question
tool as a file (``<toolkit data>/question-answers/``), confirmed by the
call's ``toolResult``, and a malformed terminated line in that log is a
``record-unreadable`` refusal with nothing sent. A file the tool does not
take within
``--channel-timeout-s`` is withdrawn and the answer falls back to
esc-then-prompt. Both resolve the session from the live agent metadata first
and the launch ledger second, and both treat ``--expect-pane`` as an identity
check, not a lookup. For Copilot, ``answer`` picks the newest open ``ask_user``
call in ``events.jsonl``, cancels it, waits for completion and an unblocked
worker, then prompts with the operator's decision.

``answer``, ``handoff`` and ``gate`` print one JSON outcome whose ``state`` comes
from ``OutcomeState`` (success included), and each handler's docstring lists
its states and their next steps; the subcommand's ``--help`` renders that
list. ``progress`` prints a worker's live state as JSON from its own pi or
Copilot session record and its git worktree, read-only; other harnesses are
refused.

For a ``launch --slug`` with no ``--cwd``, a pi worker tab starts in the item's
repository main checkout, resolved from the item's ``related_files`` the same
way ``prepare_worker_worktree`` resolves it -- never the caller's
``os.getcwd()``: a worker launched from a throwaway directory (e.g. a session
scratchpad) records that directory as its cwd, and it is gone after a host
restart, stalling pi's resume on a missing cwd. An explicit ``--cwd`` still
wins for pi; if the item's repository cannot be resolved to exactly one
repository, launch refuses rather than falling back to the caller's cwd.
``agy``, ``codex`` and ``copilot`` workers instead resolve the item's worktree
with ``prepare_worker_worktree`` and start the tab there, so they refuse
``--cwd``. A ``copilot`` worker is also told that exact path in its prompt, so
it never rebuilds one from the slug.

An unattended foreman run uses more subcommands, whose rules live in sibling
modules. ``authority grant|check|show|revoke`` (``foreman_authority``)
manages the operator's written grant: one run, one repository's main checkout
root, the landing actions delegated, an expiry and a cost cap. ``check``
refuses (exit 1) unless the record is intact, mode 0600, at least 30 minutes
from expiry, the item targets that root, and every named action is granted.
``next`` (``foreman_queue``) prints the READY, worker-safe items of a root that
conflict with nothing running, picked, or parked; ``park``/``unpark`` keep the
run's park ledger. ``run-add``/``run-remove`` record membership in that same
ledger; ``run-status`` prints the run's live state as JSON only, failing the
whole command rather than omitting a row. A write the migration lock refuses
exits 75.

``launch`` without ``--kind`` uses the backlog config's
``default_worker_kind`` (else ``pi``), and without ``--model`` that kind's
``default_worker_model``; an unknown configured kind or an unreadable config
exits 2 before anything is created.

Failure contract. A failure ends stderr with exactly one footer
(``[herdr_queue_runner] next: …`` then ``[herdr_queue_runner] reason=<state>``)
so the calling agent gets the recovery step. Answer commands print no footer:
``answer``, ``handoff``, ``gate`` and ``progress`` (every exit) and a denied
``authority check`` (exit 1) are answers, not failures. Exit codes are unchanged:
0 success, 1 a refusal, 2 usage, a ``watch``/``answer``/``handoff``/``gate``/
``progress`` refusal, or a ``launch`` config error, 3/4/5 ``answer``/``handoff``/
``gate`` outcomes (``progress`` uses 3 for ``wrong-worker``), 75 a
migration-lock refusal, 124 a ``watch`` timeout.

Usage:
    herdr_queue_runner.py launch --slug <slug> [--run <run>] [--model <model>]
                             [--reasoning-effort <level>]
                             [--kind {pi,copilot,agy,codex}] [--handoff]
                             [--launch-budget <n>]
    herdr_queue_runner.py watch <agent>... [--prefix <prefix>]
                             (--state <file> | --run <run>)
                             [--ack <name>=<seq>]... [--ack-gone <name>]...
                             [--ack-error <token>]...
                             [--grace-s <n>] [--timeout-s <n>] [--poll-s <n>]
                             [--strict]
                             [--cost-cap-agent <usd>] [--cost-cap-total <usd>]
                             [--cost-cap-watched <usd>]
                             [--aic-cap-agent <aic>] [--aic-cap-watched <aic>]
                             [--aic-cost-step <aic>]
                             [--cost-step <usd>] [--cost-remind-s <n>]
                             [--call-cap-agent <calls>] [--call-cap-total <calls>]
                             [--elapsed-cap-agent <seconds>] [--elapsed-cap-total <seconds>]
                             [--planning-note-usd <usd>] [--compact]
                             [--ack-cost <token>]...
    herdr_queue_runner.py answer <agent> --expect-pane <pane>
                             (--option <label> | --index <n> | --other --text <text>)
                             [--settle-s <n>] [--channel-timeout-s <n>]
    herdr_queue_runner.py handoff <agent> --expect-pane <pane>
    herdr_queue_runner.py gate <agent> --expect-pane <pane>
    herdr_queue_runner.py progress <agent> --expect-pane <pane> [--last <n>]
    herdr_queue_runner.py probe --kind {pi,copilot,agy,codex} [--model <model>]
                            [--cwd <cwd>]
    herdr_queue_runner.py authority grant --run <run> --repo <path>
                            --actions <action>[,<action>...] --expires <iso>
                            --cost-cap-total <usd>
    herdr_queue_runner.py authority check --run <run> --slug <slug>
                            --action <action>...
    herdr_queue_runner.py authority show --run <run>
    herdr_queue_runner.py authority revoke --run <run>
    herdr_queue_runner.py next --run <run> --repo <path> [--running <slug>...]
                            [--max <n>]
    herdr_queue_runner.py park --run <run> --slug <slug> --reason <text>
    herdr_queue_runner.py unpark --run <run> --slug <slug>
    herdr_queue_runner.py run-status --run <run>
    herdr_queue_runner.py run-add <run> <slug>...
    herdr_queue_runner.py run-remove <run> <slug>...
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import inspect
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from datetime import time as dt_time
from enum import StrEnum
from pathlib import Path
from typing import NoReturn

# Deliberately NOT .resolve()'d: work_tracker.py and this script may live in
# different repos' checkouts, so resolving the symlink back to its own
# (work_tracker.py-less) agent-scripts/ would break the import. Path(__file__).parent stays
# at the LIVE installed directory (~/.agent-toolkit/scripts/) instead, where both
# files are siblings regardless of which repo's checkout each one symlinks
# back to -- Python's import machinery follows a module's symlink itself,
# same as any other file open.
sys.path.insert(0, str(Path(__file__).parent))

import agent_toolkit_paths  # noqa: E402
import agy_workspace_trust  # noqa: E402
import analyze_sessions  # noqa: E402
import ci_status  # noqa: E402
import cli_common  # noqa: E402
import failure_contract  # noqa: E402
import foreman_authority  # noqa: E402
import foreman_queue  # noqa: E402
import guard_rails  # noqa: E402
import llm_backends  # noqa: E402
import migration_lock  # noqa: E402
import work_tracker_storage  # noqa: E402
import worker_policy  # noqa: E402
import worktree_provenance  # noqa: E402
from work_tracker_impl import (  # noqa: E402
    BacklogConfigError,
    load_backlog_config,
    worker_safety,
)
from work_tracker_types import TERMINAL_STATUSES, blocker_resolved  # noqa: E402
from worktree import (  # noqa: E402
    WorktreeError,
    resolve_backlog_item,
    resolve_item_repos,
    resolve_worktree_config,
)

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
# Reader for the backlog store (via work_tracker_storage); writer of its own
# launch ledger (see _append_launch_record, _record_worker_session).
TOOLKIT_DATA = "writer"
TOOLKIT_DATA_VIA = ("work_tracker_storage",)

UNATTENDED_ENV = "PI_AGENT_UNATTENDED=1"
"""Set on the tab so it is in pi's environment before pi starts."""

WORKER_MARKED_KINDS = ("pi", "agy", "copilot")
"""Kinds whose worker tab carries the worker-policy marker and no gh or push
credentials. codex is left out: it self-lands, pushing its own merge."""


def worker_gh_config_dir() -> Path:
    """An empty ``GH_CONFIG_DIR`` for worker tabs, so ``gh`` and the
    ``gh auth git-credential`` push helper find no hosts."""
    return cli_common.state_dir() / "agent-toolkit" / "worker-gh-empty"


def worker_git_config_path() -> Path:
    """The worker git config, beside the empty ``GH_CONFIG_DIR``.

    A sibling keeps the gh dir literally empty while git still sees the
    user's non-credential settings and a helper that refuses to prompt.
    """
    return worker_gh_config_dir().with_name("worker-gitconfig")


def _quoted_config_path(path: str) -> str:
    """Double-quote a git config path so ``#``, ``;`` and spaces stay literal."""
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def reset_worker_gh_config_dir() -> None:
    """Recreate the worker ``GH_CONFIG_DIR`` empty and publish its git config.

    No ``hosts.yml`` or stale config reaches the next worker. The config
    includes the user's real global files (identity, hooks path, signing),
    clears every inherited credential helper, then adds one answering
    ``quit=1`` so git fails before askpass or the terminal can prompt.
    """
    directory = worker_gh_config_dir()
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    xdg_home = os.environ.get("XDG_CONFIG_HOME")
    if not xdg_home or not Path(xdg_home).is_absolute():
        xdg_home = str(Path.home() / ".config")
    worker_config = worker_git_config_path()
    included: list[str] = []
    inherited = os.environ.get("GIT_CONFIG_GLOBAL")
    if (
        inherited
        and Path(inherited).is_absolute()
        and os.path.abspath(inherited) != os.path.abspath(str(worker_config))
    ):
        included.append(inherited)
    included += [
        str(Path(xdg_home) / "git" / "config"),
        str(Path.home() / ".gitconfig"),
    ]
    content = "[include]\n" + "".join(
        f"\tpath = {_quoted_config_path(path)}\n" for path in included
    )
    # Git ends an unquoted config value at `;`, so the helper must be quoted.
    content += '[credential]\n\thelper =\n\thelper = "!f() { echo quit=1; }; f"\n'
    cli_common.atomic_write_text(
        worker_config, content, mode=0o600, follow_symlinks=False
    )


def worker_env_pairs(slug: str, cwd: str) -> list[str]:
    """The env pairs that mark a worker tab for the guard's worker policy and
    strip its gh and push credentials (see ``worker_policy``)."""
    return [
        f"{worker_policy.WORKER_ENV}={slug}",
        f"{worker_policy.WORKER_ROOT_ENV}={cwd}",
        f"GH_CONFIG_DIR={worker_gh_config_dir()}",
        f"GIT_CONFIG_GLOBAL={worker_git_config_path()}",
        # gh prefers these to its config files; empty reads as unset.
        "GH_TOKEN=",
        "GITHUB_TOKEN=",
        "GH_ENTERPRISE_TOKEN=",
        "GITHUB_ENTERPRISE_TOKEN=",
        "GIT_TERMINAL_PROMPT=0",
    ]


def copilot_worker_path() -> str:
    """Put the installed toolkit scripts first for Copilot worker commands."""
    scripts = str(Path.home() / ".agent-toolkit" / "scripts")
    inherited = os.environ.get("PATH", "")
    entries = [
        entry for entry in inherited.split(os.pathsep) if entry and entry != scripts
    ]
    return os.pathsep.join([scripts, *entries])


COPILOT_REASONING_EFFORTS = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
COPILOT_DEFAULT_REASONING_EFFORT = "high"


def _foreman_capture_dir() -> Path:
    """The directory holding workers' digest capture files."""
    return foreman_authority.foreman_dir()


def foreman_capture_file(slug: str) -> Path:
    """The worker's digest-capture file for a handoff launch."""
    return _foreman_capture_dir() / f"{slug}-digest.json"


def _clear_foreman_capture(slug: str) -> None:
    """Delete the previous run's digest capture file for ``slug``.

    A handoff worker writes this file at its commit gate and writes nothing at
    all when it queued no offers, so a relaunch that leaves the old file behind
    has it relayed as though it were this run's. Refuses rather than launching
    on top of a file it cannot clear: that file is precisely the stale relay.
    The path is derived from a caller-supplied slug, so a slug that is not a
    single plain name component is refused instead of resolving outside the
    foreman directory.
    """
    if slug in ("", ".", "..") or any(c in slug for c in ("/", "\\", "\0")):
        raise RefusedError(
            f"--handoff slug {slug!r} is not a plain item name; refusing to "
            "derive a digest capture path from it"
        )
    capture = foreman_capture_file(slug)
    if capture.parent != _foreman_capture_dir():
        raise RefusedError(f"refusing to clear {capture}: outside the foreman dir")
    try:
        capture.unlink(missing_ok=True)
    except OSError as exc:
        raise RefusedError(
            f"cannot clear the previous run's digest capture file {capture} "
            f"({exc}); it would be relayed as this run's offers"
        ) from exc


def foreman_capture_env(slug: str) -> str:
    """The env pair that points a handoff worker at its capture file."""
    return f"PI_WORKER_CAPTURE_FILE={foreman_capture_file(slug)}"


def launch_log_file() -> Path:
    """The launch ledger: one JSONL record per completed launch."""
    return agent_toolkit_paths.path_for("launch-log")


def _launch_identity() -> tuple[str | None, str | None]:
    """The launching session's (harness, id); Copilot before inherited Claude."""
    if "COPILOT_AGENT_SESSION_ID" in os.environ:
        value = os.environ["COPILOT_AGENT_SESSION_ID"]
        return ("copilot", value) if value else (None, None)
    for env_var, harness in (
        ("CLAUDE_CODE_SESSION_ID", "claude"),
        ("PI_SESSION_ID", "pi"),
    ):
        value = os.environ.get(env_var)
        if value:
            return harness, value
    return None, None


def _record_coordinator_for_run(run: str) -> None:
    """Record the coordinator only for harnesses that have a Stop hook."""
    harness, session = _launch_identity()
    if harness in ("claude", "copilot"):
        _foreman_call(lambda: foreman_queue.record_coordinator(run, session))


def _append_launch_record(
    *,
    kind: str,
    slug: str | None,
    model: str | None,
    agent: str,
    pane: str,
    tab: str,
    worker_session: str | None = None,
    worker_harness: str | None = None,
    cwd: str | None = None,
) -> None:
    """Append one record to the launch ledger; never raises.

    Identifiers and timestamps only — never prompt or message content. ``kind``
    is the record category (``"worker"``), which ``worker_run_metrics`` filters
    on; ``worker_harness`` is the launched agent's harness (``pi``, ``copilot``,
    …), so a reader can tell whose session ``worker_session`` names. The append
    is telemetry: it runs under the migration scope and is skipped, not failed,
    when that scope refuses (same contract as guard_rails' audit log), and any
    other error is noted on stderr and dropped. The launch itself is never
    affected either way.
    """
    launcher_harness, launcher_session = _launch_identity()
    record: dict[str, object] = {
        "ts": datetime.now(UTC).isoformat(),
        "launcher_harness": launcher_harness,
        "launcher_session": launcher_session,
        "kind": kind,
        "agent": agent,
        "pane": pane,
        "tab": tab,
        "slug": slug,
        "model": model,
        "worker_session": worker_session,
        "worker_harness": worker_harness,
        "cwd": cwd,
    }
    try:
        with migration_lock.shared("launch-log", quiet=True), _launch_log_lock():
            cli_common.append_jsonl(launch_log_file(), record)
    except agent_toolkit_paths.LayoutError:
        return
    except migration_lock.MigrationLockBusy as exc:
        migration_lock.observe("launch-log", "refused-telemetry", str(exc), quiet=True)
    except Exception as exc:
        print(
            failure_contract.redact_markers(
                f"[launch-log] append failed (non-fatal): {exc}", "herdr_queue_runner"
            ),
            file=sys.stderr,
        )


@contextlib.contextmanager
def _launch_log_lock() -> Iterator[None]:
    """Serialize launch-log writers (appends and rewrites) against each other.

    A blocking exclusive ``fcntl.flock`` on a stable ``<launch-log>.lock``
    sibling (never ``os.replace``d). ``migration_lock.shared`` only excludes
    the layout migrator (LOCK_SH), so two writers still overlap; this lock is
    what stops a ``watch`` rewrite from unlinking an inode a concurrent
    ``launch`` append just wrote to. Blocking (no LOCK_NB): the critical
    sections are a one-line append or a small read-modify-write.
    """
    path = launch_log_file()
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _worker_session_id(session: object, *, harness: str | None = None) -> str | None:
    """A worker's session-id string from its ``agent_session``; else None.

    pi's is the session-file path; agy's is the raw conversation id (or db
    path) string; Copilot's is its session id. Anything empty, whitespace-only,
    or not a known session shape is None -- never a malformed listing.
    """
    if isinstance(session, str):
        return session.strip() or None
    if not isinstance(session, dict):
        return None
    if session.get("agent") == "pi":
        val = _pi_session_path(session)
        return val if val and val.strip() else None
    if (
        session.get("agent") == "agy"
        or session.get("source") == "herdr:antigravity_cli"
    ):
        # Shared with `handoff`/`watch`: the first present field decides, and a
        # malformed one records nothing. Falling through to a later field here
        # would backfill a different launch's path into this pane's newest row.
        ident, recognised = _agy_session_ident(session)
        return ident if recognised else None
    if harness == "copilot" or (
        session.get("agent") == "copilot"
        or session.get("source") == "herdr:copilot_cli"
    ):
        for key in ("value", "agent_session_id", "session_id"):
            val = session.get(key)
            if isinstance(val, str) and val.strip():
                return val
    return None


def _update_launch_record_session(path: Path, pane: str, session_id: str) -> bool:
    """Set ``worker_session`` on the most recent record for ``pane``; True if this session is recorded.

    Returns True when the most recent well-formed record whose ``pane`` equals
    ``pane`` ends up carrying this ``session_id`` (we set a null record, or it
    already had this id); False when there is no such record, or the most
    recent record carries a *different* session id (this worker's launch record
    has not been appended yet, so the caller retries on a later poll). Never
    appends a new line and never overwrites a non-null ``worker_session``.
    Malformed or non-object lines are preserved verbatim and skipped.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    lines = text.splitlines()
    for idx in range(len(lines) - 1, -1, -1):
        line = lines[idx]
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or record.get("pane") != pane:
            continue
        if record.get("worker_session") == session_id:
            return True
        if record.get("worker_session"):
            return False  # a different, already-recorded session: not this one yet
        record["worker_session"] = session_id
        lines[idx] = json.dumps(record)
        cli_common.atomic_write_text(path, "\n".join(lines) + "\n", mode=0o600)
        return True
    return False


def _record_worker_session(*, pane: str | None, session: object) -> bool:
    """Backfill a launch-log entry's ``worker_session`` from a worker's session.

    Returns True when this worker's session id is recorded in the launch ledger
    for its pane (recorded now, or already carrying this exact id); False when
    there is nothing to record (no id, no pane, no matching record, a different
    already-recorded session, or the write was skipped). Never raises -- same
    telemetry contract as ``_append_launch_record``.
    """
    if not isinstance(pane, str) or not pane.strip():
        return False
    session_id = _worker_session_id(session)
    if not session_id:
        return False
    try:
        with migration_lock.shared("launch-log", quiet=True), _launch_log_lock():
            return _update_launch_record_session(launch_log_file(), pane, session_id)
    except agent_toolkit_paths.LayoutError:
        return False
    except migration_lock.MigrationLockBusy as exc:
        migration_lock.observe("launch-log", "refused-telemetry", str(exc), quiet=True)
        return False
    except Exception as exc:
        print(
            failure_contract.redact_markers(
                f"[launch-log] backfill failed (non-fatal): {exc}",
                "herdr_queue_runner",
            ),
            file=sys.stderr,
        )
        return False


# `worker_safety` is imported, never redefined: one source of truth for "may a
# worker take this?"; a second copy here would drift.

WORK_TRACKER = Path(__file__).parent / "work_tracker.py"
PROMPT_RECEIPT_TIMEOUT_S = 8.0
# Observed Copilot receipt gaps: 5.491 s and 7.854 s; 8 s leaves too little margin.
ANSWER_PROMPT_RECEIPT_TIMEOUT_S = 15.0
PROMPT_RECEIPT_POLL_INTERVAL_S = 0.25
PROBE_PROMPT = "Reply with exactly READY. Do not run any command or edit any file."


def is_inside_git_repo(path: Path) -> bool:
    """Check whether a path is inside any git repository."""
    cur = path.resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return True
        if (
            (candidate / "HEAD").is_file()
            and (candidate / "refs").is_dir()
            and (candidate / "objects").is_dir()
        ):
            return True
    return False


class QueueState(StrEnum):
    """The failure states ``herdr_queue_runner.py`` can name in its footer.

    One member per distinct next step; the advice lives in :data:`_ADVICE`.
    ``usage``, ``interrupted`` and ``unclassified`` are the shared states every
    converted script carries. The migration-lock states are passthrough
    (handled by :func:`failure_contract.print_migration_lock_refusal`) and are
    not here.
    """

    INVALID = "invalid"
    HERDR_REFUSED = "herdr-refused"
    HERDR_DRIFT = "herdr-drift"
    WRONG_TARGET = "wrong-target"
    ITEM_STATE = "item-state"
    WATCH_REFUSED = "watch-refused"
    WATCH_LOCKED = "watch-locked"
    PROMPT_UNCONFIRMED = "prompt-unconfirmed"
    LIVE_TAB = "live-tab"
    PROBE_FAILED = "probe-failed"
    STORE_UNREADABLE = "store-unreadable"
    PRECONDITION = "precondition"


# ``INVALID`` and ``USAGE`` both tell the caller to correct something and
# rerun, but they are not the same next step and never share advice text:
# ``USAGE`` always points at ``--help`` (an argument *shape* error), while
# ``INVALID`` points at the field or value the message names (a semantic input
# error). No two states below share advice text, so
# ``failure_contract.shared_next_step_violations`` has nothing to flag.
_ADVICE: dict[QueueState | failure_contract.SharedState, str] = {
    QueueState.INVALID: "correct the input named above and rerun",
    QueueState.HERDR_REFUSED: "retry once herdr answers",
    QueueState.HERDR_DRIFT: ("report that herdr's output shape changed; do not retry"),
    QueueState.WRONG_TARGET: (
        "inspect the pane, tab and agent named above, send nothing, and do not "
        "close or relaunch"
    ),
    QueueState.ITEM_STATE: (
        "read the item named above and fix its state (or ask the operator), then rerun"
    ),
    QueueState.WATCH_REFUSED: (
        "inspect the agent record the message names, fix or drop that agent, "
        "then re-arm the watcher"
    ),
    QueueState.WATCH_LOCKED: (
        "stop for operator reconciliation and keep the existing watcher untouched"
    ),
    QueueState.PROMPT_UNCONFIRMED: (
        "inspect the tab named above before relaunching; the prompt was already "
        "submitted and is not re-sent"
    ),
    QueueState.LIVE_TAB: (
        "the tab holds a live agent that got no prompt; close it or prompt it by "
        "hand -- do not relaunch"
    ),
    QueueState.PROBE_FAILED: (
        "read the FAIL reason above, fix the worker harness, and re-probe before "
        "launching"
    ),
    QueueState.STORE_UNREADABLE: (
        "stop and report the file and error above; do not edit, recreate or "
        "restore it yourself"
    ),
    QueueState.PRECONDITION: "fix the environment named above, then rerun",
    failure_contract.SharedState.USAGE: (
        "run with --help, correct the arguments, then rerun"
    ),
    failure_contract.SharedState.INTERRUPTED: "rerun unless it was deliberate",
    failure_contract.SharedState.UNCLASSIFIED: "stop and report the error above",
}


class RefusedError(RuntimeError):
    """A launch that must not proceed, with a reason fit to show the user.

    Carries ``state`` (a :class:`QueueState`) set where it is raised, plus
    ``code`` (herdr's own ``error.code``, when parseable).
    """

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        state: QueueState | failure_contract.SharedState = QueueState.INVALID,
    ) -> None:
        super().__init__(message)
        self.code = code
        """herdr's own ``error.code`` for this failure, when parseable (see
        ``_parse_herdr_error_code``). ``None`` for a non-JSON or
        differently-shaped stderr -- deliberately not passed to
        ``super().__init__`` so ``.args``/``str()`` stay exactly the message,
        unaffected by this attribute."""
        self.state = state


def _die(
    msg: str, *, state: QueueState | failure_contract.SharedState, code: int = 1
) -> NoReturn:
    """Print ``msg`` (redacted, ``[herdr_queue_runner]``-prefixed) and raise a
    classified failure exit. The prefix is added before redaction so a message
    of ``reason=forged`` cannot become a forged footer."""
    print(
        failure_contract.redact_markers(
            f"[herdr_queue_runner] {msg}", "herdr_queue_runner"
        ),
        file=sys.stderr,
    )
    raise failure_contract.FailureExit(code, state)


_CHILD_FOOTER_RE = re.compile(r"^\[[^\]]+\]\s*(?:next:|reason=|fallback=)")


def _strip_child_footer(text: str) -> str:
    """Remove a converted child's footer lines before re-embedding its stderr.

    A child script under the failure contract (``work_tracker worktree --json``
    here) ends its stderr with ``[<script>] next: …`` / ``[<script>] reason=…``.
    Re-embedding that text into this script's own message would put a second
    footer on stderr, so every footer-marker line is removed (not just the
    trailing pair -- a bootstrap step may have emitted its own markers earlier);
    the child's plain message lines are kept.
    """
    return "\n".join(
        line for line in text.splitlines() if not _CHILD_FOOTER_RE.match(line.lstrip())
    )


def _parse_herdr_error_code(stderr: str) -> str | None:
    """``error.code`` from a herdr JSON error envelope, or ``None``.

    ``None`` for anything that isn't exactly ``{"error": {"code": "<str>", ...}}``
    -- non-JSON stderr, JSON missing the ``error`` key, a non-dict ``error``,
    or a non-string ``code``. All of these are treated identically by the
    caller (an unrecognized failure, never retried).
    """
    try:
        parsed = json.loads(stderr)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    error = parsed.get("error")
    if not isinstance(error, dict):
        return None
    code = error.get("code")
    return code if isinstance(code, str) else None


def require_herdr_env(env: dict[str, str] | os._Environ[str]) -> None:
    """Refuse unless this process is inside a herdr-managed pane.

    Exact-match on ``"1"``, matching herdr's own documented check and
    ``permission-gate.ts``'s fail-closed read. Outside herdr there is no session
    to launch into, and targeting the UI-focused pane could hit another client.
    """
    if env.get("HERDR_ENV") != "1":
        raise RefusedError(
            "not running inside herdr (HERDR_ENV is not exactly '1'), so there "
            "is no session to launch into",
            state=QueueState.PRECONDITION,
        )


LAUNCH_KINDS = ("pi", "copilot", "agy", "codex")

# Printed in each worker launch's JSON result, never in `probe`. The foreman
# follows the matching row instead of re-deriving the harness's transport; the
# skill keeps the approval authority and the safety rules that must survive
# lost output.
_RUNNER_COMMAND = "python3 ~/.agent-toolkit/scripts/herdr_queue_runner.py"
_LAUNCHER_COMMAND = "copilot-work-python herdr_queue_runner.py"
_GRANT_COMMIT = (
    f"{_RUNNER_COMMAND} grant {{agent}} "
    "--expect-pane {pane} --class commit --worktree {worktree}"
)
_WORKTREE_FROM_RUN_STATUS = "WORKTREE_FROM_RUN_STATUS"
"""Placeholder the foreman substitutes with the worktree run-status names.

Deliberately free of shell metacharacters: it is not a path, and grant refuses
it if left unsubstituted.
"""

_APPROVE_COMMIT = (
    f"{_RUNNER_COMMAND} approve {{agent}} "
    "--expect-pane {pane} --class commit --worktree {worktree}"
)

COMMIT_APPROVAL_STEPS: dict[str, str] = {
    "pi": (f'approve with: {_APPROVE_COMMIT} --option "<exact affirmative label>"'),
    "copilot": (
        "read the open ask_user requestedSchema from events.jsonl, then "
        f"approve with: {_APPROVE_COMMIT} "
        '--option "<exact affirmative value or label>"; the picker starts on '
        "No, so select the affirmative choice explicitly, never by cursor or "
        "guessed index"
    ),
    "agy": (
        f"grant the commit with: {_GRANT_COMMIT}; then approve with: "
        'herdr agent prompt {agent} "<approval text>"'
    ),
    "codex": (
        'approve the commit gate with: herdr agent prompt {agent} "yes"; '
        "codex self-lands, so its later merge/push gate follows step 7"
    ),
}


def _format_commit_approval(kind: str, *, agent: str, pane: str, worktree: str) -> str:
    """Format the approval step for the calling foreman's launcher."""
    template = COMMIT_APPROVAL_STEPS[kind]
    if _launch_identity()[0] == "copilot":
        template = template.replace(_RUNNER_COMMAND, _LAUNCHER_COMMAND)
    return template.format(agent=agent, pane=pane, worktree=worktree)


def resolve_launch_target(args: argparse.Namespace) -> None:
    """Fill ``args.kind`` and ``args.model`` from the per-machine defaults.

    ``--kind`` wins, else the backlog config's ``default_worker_kind``, else
    ``pi``. ``default_worker_model`` fills an omitted ``--model`` only when
    the resolved kind is the configured one, so ``--kind pi`` alone never
    inherits another harness's model id. Idempotent, so ``main`` and
    ``cmd_launch`` both call it. The config is read even when ``--kind`` is
    given: an unreadable config or an unknown configured kind raises
    :class:`RefusedError` on every launch, never falling back to ``pi``.
    """
    try:
        config = load_backlog_config()
    except BacklogConfigError as exc:
        raise RefusedError(str(exc)) from exc
    configured = config.default_worker_kind
    if configured is not None and configured not in LAUNCH_KINDS:
        raise RefusedError(
            f"default_worker_kind {configured!r} is not one of "
            f"{', '.join(LAUNCH_KINDS)}"
        )
    kind = getattr(args, "kind", None) or configured or "pi"
    args.kind = kind
    if getattr(args, "model", None) is None and kind == configured:
        args.model = config.default_worker_model


def _require_worker_safe(item: Mapping[str, object], slug: str) -> None:
    """Raise :class:`RefusedError` unless a worker may take ``item``."""
    try:
        safe, reason = worker_safety(item)
    except BacklogConfigError as exc:
        raise RefusedError(str(exc)) from exc
    if not safe:
        raise RefusedError(
            f"'{slug}' is not safe for a worker: {reason}. Work it in a normal "
            "session instead.",
            state=QueueState.ITEM_STATE,
        )


def check_launchable(*, slug: str) -> None:
    """Refuse an item no worker may take, a brief with no size-budget file,
    or no item at all."""
    item = resolve_backlog_item(slug)
    if item is None:
        raise RefusedError(f"no backlog item matches {slug!r}")
    _require_worker_safe(item, slug)
    item_id = str(item["id"])
    foreman_dir = foreman_authority.foreman_dir()
    brief = foreman_dir / f"{item_id}-brief.md"
    budget = foreman_dir / f"{item_id}-size-budget.json"
    if brief.is_file() and not budget.is_file():
        raise RefusedError(
            f"'{item_id}' has a foreman brief ({brief}) but no size-budget "
            f"file ({budget}); write the budget file beside the brief, then "
            "rerun launch",
            state=QueueState.PRECONDITION,
        )


def canonical_prefix(prefix: str) -> str:
    """Slug-head form used in prompts, labels, state and comparisons."""
    return prefix.removesuffix("-")


def build_tab_argv(
    *,
    cwd: str,
    label: str,
    kind: str = "pi",
    handoff_slug: str | None = None,
    worker_slug: str | None = None,
) -> list[str]:
    """`herdr tab create` argv. For pi, the env pair is what makes the worker unattended;
    a handoff launch also points the worker at its digest capture file the same way.
    A worker launch (``worker_slug``) of a pi, agy or copilot worker also gets the
    worker-policy marker and an empty gh config (:func:`worker_env_pairs`)."""
    argv = ["tab", "create", "--cwd", cwd, "--label", label]
    if kind == "pi":
        argv += ["--env", UNATTENDED_ENV]
    if handoff_slug:
        argv += ["--env", foreman_capture_env(handoff_slug)]
    if worker_slug and kind in WORKER_MARKED_KINDS:
        for pair in worker_env_pairs(worker_slug, cwd):
            argv += ["--env", pair]
        if kind == "copilot":
            argv += ["--env", f"PATH={copilot_worker_path()}"]
    argv += ["--no-focus"]
    return argv


def agent_name_for(label: str) -> str:
    """The herdr agent name derived from a tab label.

    ONE helper on purpose: launch's start and the start-retry's
    deregistration poll claim the same name, and deriving it twice would let
    a future sanitization change move one and not the other -- the poll would
    wait on a name nothing claims.
    """
    return label.replace("_", "-")[:32]


def build_agent_list_argv() -> list[str]:
    """`herdr agent list` argv."""
    return ["agent", "list"]


def _validate_reasoning_effort(kind: str, reasoning_effort: str | None) -> str | None:
    """Validate a Copilot reasoning-effort override before launch side effects."""
    if reasoning_effort is None:
        return None
    if kind != "copilot":
        raise RefusedError(f"--reasoning-effort requires --kind copilot; kind={kind}")
    if reasoning_effort not in COPILOT_REASONING_EFFORTS:
        raise RefusedError(
            f"invalid Copilot reasoning effort {reasoning_effort!r}; "
            f"choices: {', '.join(COPILOT_REASONING_EFFORTS)}"
        )
    return reasoning_effort


def build_agent_start_argv(
    *,
    name: str,
    pane: str,
    model: str | None,
    kind: str = "pi",
    session_id: str | None = None,
    allow_all_tools: bool = True,
    writable_roots: list[str] | None = None,
    reasoning_effort: str | None = None,
) -> list[str]:
    """`herdr agent start` argv, with flags passed through after a bare ``--``."""
    argv = ["agent", "start", name, "--kind", kind, "--pane", pane]
    if kind == "copilot":
        effective_effort = reasoning_effort or COPILOT_DEFAULT_REASONING_EFFORT
        session_args: list[str] = []
        if session_id:
            session_args += ["--session-id", session_id]
        if allow_all_tools:
            session_args += ["--allow-all-tools"]
            # Path verification is off on purpose. Copilot checks the resolved
            # symlink target, so no finite --add-dir list can cover this setup:
            # ~/.agent-toolkit/scripts/* resolve into the main checkout, and
            # every extra root only moves the boundary. guard_rails.py (wired to
            # Copilot's preToolUse hook) is the protection layer instead, as it
            # is for pi workers -- see the foreman skill's Copilot limitations.
            session_args += ["--allow-all-paths"]
        session_args += ["--reasoning-effort", effective_effort]
        if model:
            session_args += ["--model", model]
        argv += ["--", *session_args]
        return argv

    if kind == "agy":
        session_args = ["--mode", "accept-edits"]
        if model:
            session_args += ["--model", model]
        return [*argv, "--", *session_args]

    if kind == "codex":
        session_args = [
            "-c",
            "check_for_update_on_startup=false",
            "--approve-for-me",
        ]
        for root in writable_roots or []:
            session_args += ["--add-dir", root]
        if model:
            session_args += ["--model", model]
        return [*argv, "--", *session_args]

    if model:
        argv += ["--", "--model", model]
    return argv


def worker_prompt(
    slug: str,
    kind: str = "pi",
    handoff: bool = False,
    worktree: str | None = None,
) -> str:
    """One worker, one item, unattended. ``handoff`` makes the worker stop after
    its commit gate and print the FOREMAN-HANDOFF line, leaving the landing to
    the foreman. ``worktree`` names the checkout the worker runs in (Copilot),
    so it never rebuilds that path from the slug."""
    invoke = "$backlog-item" if kind == "codex" else "/backlog-item"
    suffix = " --handoff" if handoff else ""
    prompt = f"{invoke} --auto {slug}{suffix}"
    if not worktree:
        return prompt
    if "\n" in worktree or "\r" in worktree:
        raise RefusedError(
            f"worktree path {worktree!r} for {slug!r} spans more than one line; "
            "the worker prompt is delivered as a single submission, so it "
            "cannot carry that path",
            code="bad_worktree_path",
        )
    # The path closes the line: a path may contain spaces or ``--``, so a
    # trailing delimiter would leave its right-hand boundary ambiguous.
    return (
        f"{prompt} This item's worktree is already prepared; use this worktree "
        "root verbatim instead of rebuilding one from the slug. It is also "
        f"your working directory. Worktree: {worktree}"
    )


def parse_agent_names(listing: dict[str, object]) -> list[str]:
    """Agent names out of a `herdr agent list` envelope; [] on anything unexpected."""
    result = listing.get("result") if isinstance(listing, dict) else None
    agents = result.get("agents") if isinstance(result, dict) else None
    if not isinstance(agents, list):
        return []
    return [
        a["name"]
        for a in agents
        if isinstance(a, dict) and isinstance(a.get("name"), str)
    ]


# ── foreman `watch` ─────────────────────────────────────────────────────────

WATCH_ATTENTION_STATUSES = ("blocked", "done", "idle")
_GUARD_RULE = "worker-guard-error"
WATCH_DEFAULT_GRACE_S = 60
WATCH_DEFAULT_POLL_S = 15
WATCH_TIMEOUT_EXIT = 124


def parse_agent_listing_strict(
    listing: dict[str, object],
) -> list[dict[str, object]]:
    """Agent records out of `herdr agent list`, strict; refuse a malformed envelope.

    Unlike :func:`parse_agent_names` -- which returns ``[]`` on a malformed
    envelope, silently reading garbage as "no agents" -- this raises
    :class:`RefusedError` (exit 2) on anything that is not exactly
    ``{"result": {"agents": [...]}}`` with well-formed records. Unnamed records
    (foreign interactive agents) are skipped: they cannot be watched by name.
    A named record missing a string ``agent_status`` or an integer
    ``state_change_seq`` is malformed.
    """
    if not isinstance(listing, dict):
        raise RefusedError(
            "malformed agent listing: not a JSON object",
            state=QueueState.HERDR_DRIFT,
        )
    result = listing.get("result")
    if not isinstance(result, dict):
        raise RefusedError(
            "malformed agent listing: missing 'result' object",
            state=QueueState.HERDR_DRIFT,
        )
    agents = result.get("agents")
    if not isinstance(agents, list):
        raise RefusedError(
            "malformed agent listing: 'result.agents' is not a list",
            state=QueueState.HERDR_DRIFT,
        )
    records: list[dict[str, object]] = []
    for raw in agents:
        if not isinstance(raw, dict):
            raise RefusedError(
                "malformed agent listing: agent record is not an object",
                state=QueueState.HERDR_DRIFT,
            )
        name = raw.get("name")
        if name is None:
            continue  # unnamed/foreign agent: not watchable by name
        status = raw.get("agent_status")
        seq = raw.get("state_change_seq")
        if (
            not isinstance(name, str)
            or not isinstance(status, str)
            or not isinstance(seq, int)
            or isinstance(seq, bool)
        ):
            raise RefusedError(
                f"malformed agent listing: record {name!r} lacks a string name, "
                "string agent_status, or integer state_change_seq",
                state=QueueState.HERDR_DRIFT,
            )
        records.append(
            {
                "name": name,
                "status": status,
                "seq": seq,
                "session_path": _pi_session_path(raw.get("agent_session")),
                "agent_session": raw.get("agent_session"),
                "raw_agent": raw,
                "pane_id": raw.get("pane_id"),
                "terminal_id": raw.get("terminal_id"),
            }
        )
    return records


def _is_agy_agent(raw: dict[str, object]) -> bool:
    """Return True if Herdr metadata identifies this agent as agy."""
    session = raw.get("agent_session")
    if isinstance(session, dict) and (
        session.get("agent") == "agy"
        or session.get("source") == "herdr:antigravity_cli"
    ):
        return True
    return raw.get("agent") == "agy" or raw.get("display_agent") == "agy"


def _is_pi_agent(raw: dict[str, object]) -> bool:
    """Return True if Herdr metadata identifies this agent as pi."""
    session = raw.get("agent_session")
    if isinstance(session, dict) and session.get("agent") == "pi":
        return True
    return raw.get("agent") == "pi" or raw.get("display_agent") == "pi"


def _is_copilot_agent(raw: dict[str, object]) -> bool:
    """Return True if Herdr metadata identifies this agent as Copilot."""
    session = raw.get("agent_session")
    if isinstance(session, dict) and (
        session.get("agent") == "copilot"
        or session.get("source") == "herdr:copilot_cli"
    ):
        return True
    return raw.get("agent") == "copilot" or raw.get("display_agent") == "copilot"


AGY_SESSION_SOURCE = "herdr:antigravity_cli"
"""herdr's ``agent_session.source`` label for an Antigravity CLI session."""

COPILOT_SESSION_SOURCE = "herdr:copilot_cli"
"""herdr's ``agent_session.source`` label for a Copilot CLI session."""


def _session_harness_label(session: object) -> str | None:
    """The harness a nested ``agent_session`` names, from its own fields.

    The nested metadata is more specific than herdr's top-level ``agent`` /
    ``display_agent`` label, so it wins when the two disagree.
    """
    if not isinstance(session, dict):
        return None
    agent = session.get("agent")
    if isinstance(agent, str) and agent.strip():
        return agent.strip()
    source = session.get("source")
    if source == AGY_SESSION_SOURCE:
        return "agy"
    if source == COPILOT_SESSION_SOURCE:
        return "copilot"
    return None


def _live_worker_harness(raw: dict[str, object] | None) -> str | None:
    """The harness live herdr metadata names for this agent; else None.

    Any explicit label is returned, not only the harnesses ``handoff`` and
    ``watch`` read records for: a live ``codex`` worker must never fall through
    to the launch ledger and answer from a previous ``agy`` launch on its pane.
    """
    if raw is None:
        return None
    label = _session_harness_label(raw.get("agent_session"))
    if label is not None:
        return label
    for key in ("agent", "display_agent"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _worker_harness(
    live_agent: dict[str, object] | None, record: dict[str, object] | None
) -> str | None:
    """Which harness's session record may be read: live metadata, then the ledger.

    Live metadata wins outright, so a reused pane's older ledger row cannot
    answer for the worker running in it now.
    """
    live = _live_worker_harness(live_agent)
    if live is not None:
        return live
    if record is None:
        return None
    harness = record.get("worker_harness")
    if isinstance(harness, str) and harness.strip():
        return harness.strip()
    return None


def _copilot_watch_session(raw: dict[str, object]) -> tuple[bool, str | None]:
    """Resolve a watched agent's Copilot session, ``answer``/``handoff`` style.

    Live metadata's Copilot session id when the agent is Copilot, else the
    pane's own launch record. An identified Copilot worker with neither is
    ``(True, None)``: its spend fails closed instead of counting as nothing.
    """
    is_copilot = _is_copilot_agent(raw)
    if is_copilot:
        session_id = _worker_session_id(raw.get("agent_session"), harness="copilot")
        if session_id is not None:
            return True, session_id
    elif _is_pi_agent(raw) or _is_agy_agent(raw):
        return False, None

    pane = raw.get("pane_id")
    if not isinstance(pane, str) or not pane.strip():
        return is_copilot, None
    try:
        record = _ledger_record(pane)
    except agent_toolkit_paths.LayoutError:
        return is_copilot, None
    if record is None or record.get("worker_harness") != "copilot":
        return is_copilot, None
    ledger_session = record.get("worker_session")
    return True, (
        ledger_session.strip()
        if isinstance(ledger_session, str) and ledger_session.strip()
        else None
    )


AGY_LOG_DIRNAME = ".system_generated"
"""The directory under a conversation's brain entry that holds its logs."""

AGY_BRAIN_DIRNAME = "brain"
"""The directory name antigravity-cli uses for its per-conversation entries."""

AGY_SESSION_KEYS = ("value", "agent_session_id", "agent_session_path")
"""``agent_session`` fields that may carry a conversation id or path, in order."""

AGY_TRANSCRIPT_NAMES = ("transcript_full.jsonl", "transcript.jsonl")
"""A conversation's transcript files, most complete first."""

AGY_TRANSCRIPT_TYPES = frozenset(
    {
        "CHECKPOINT",
        "ERROR_MESSAGE",
        "GENERIC",
        "PLANNER_RESPONSE",
        "SYSTEM_MESSAGE",
        "USER_INPUT",
    }
)
"""Every record ``type`` antigravity-cli writes; anything else is schema drift."""

AGY_PLANNER_SOURCES = frozenset({"MODEL"})
"""``source`` values a PLANNER_RESPONSE may carry (every real one is ``MODEL``)."""

AGY_STEP_RUNNING_STATUS = 2
"""``steps.status`` for work in flight (a command the worker started)."""

AGY_STEP_QUEUED_STATUS = 1
"""``steps.status`` for a step queued behind another step in the same turn."""

AGY_STEP_PERMISSION_STATUS = 9
"""``steps.status`` while agy waits on its "Run this command?" prompt."""

AGY_STEP_IN_FLIGHT_STATUSES = frozenset(
    {AGY_STEP_QUEUED_STATUS, AGY_STEP_RUNNING_STATUS}
)
"""Step statuses that mean work is still in flight."""

AGY_STEP_KNOWN_STATUSES = AGY_STEP_IN_FLIGHT_STATUSES | frozenset(
    {3, 4, 6, 7, 8, AGY_STEP_PERMISSION_STATUS}
)
"""Every ``steps.status`` observed in real or controlled agy databases."""


class _AgyStepState(StrEnum):
    """What an agy worker's conversation database says about its steps."""

    RUNNING = "running"
    PERMISSION = "permission"
    SETTLED = "settled"


AGY_SQLITE_BUSY_TIMEOUT_S = 2.0
"""Bounded busy wait, so a concurrently written database cannot outlast a watch."""


def agy_brain_dir() -> Path:
    """Where the Antigravity CLI keeps one directory per conversation."""
    return Path.home() / ".gemini" / "antigravity-cli" / AGY_BRAIN_DIRNAME


def _valid_bare_session_id(raw: object) -> str | None:
    """``raw`` as a bare conversation id; None for a path, a dot-name or blank."""
    if not isinstance(raw, str):
        return None
    ident = raw.strip()
    if (
        not ident
        or ident in (".", "..")
        or "/" in ident
        or "\\" in ident
        or "\0" in ident
    ):
        return None
    return ident


def _agy_ident_value(value: str) -> tuple[str | None, bool]:
    """``(ident, recognised)`` from one session field's string value.

    An agy session handle is either a bare conversation id or an absolute path
    to its transcript or database; anything else is schema drift, and reading
    it as "no session yet" would silently answer from the pane or an old
    launch.
    """
    ident = value.strip()
    if not ident:
        return None, True
    if "\0" in ident:
        return None, False
    if Path(ident).suffix in (".db", ".jsonl") and not Path(ident).is_absolute():
        return None, False
    bare = _valid_bare_session_id(ident)
    if bare is not None:
        return bare, True
    path = Path(ident)
    if path.suffix not in (".db", ".jsonl") and AGY_BRAIN_DIRNAME not in path.parts:
        return None, False
    if not path.is_absolute() and _agy_conversation_id(ident) is None:
        # A relative path is only usable when it names a conversation: every
        # lookup is then built under ``agy_brain_dir()``, never from the
        # caller's working directory.
        return None, False
    return ident, True


def _agy_session_ident(raw: object) -> tuple[str | None, bool]:
    """``(ident, recognised)`` from an agy ``agent_session`` or ledger session.

    The first **present** field decides, so a blank or malformed field cannot
    hand the lookup to a later one. ``recognised`` is False for a mapping that
    carries none of the expected fields, or a field of the wrong type: a
    renamed field is schema drift.
    """
    if isinstance(raw, dict):
        for key in AGY_SESSION_KEYS:
            if key not in raw:
                continue
            value = raw[key]
            if not isinstance(value, str):
                return None, False
            return _agy_ident_value(value)
        return None, False
    if isinstance(raw, str):
        return _agy_ident_value(raw)
    return (None, True) if raw is None else (None, False)


def _agy_conversation_id(ident: str) -> str | None:
    """The conversation id a session ident names; None when it names none."""
    bare = _valid_bare_session_id(ident)
    if bare is not None:
        return bare
    parts = Path(ident).parts
    idx: int | None = None
    if AGY_LOG_DIRNAME in parts:
        logs = parts.index(AGY_LOG_DIRNAME)
        if logs >= 2 and parts[logs - 2] == AGY_BRAIN_DIRNAME:
            idx = logs - 1
    if idx is None:
        brain = [i for i, part in enumerate(parts) if part == AGY_BRAIN_DIRNAME]
        if brain and brain[-1] + 1 < len(parts):
            idx = brain[-1] + 1
    if idx is None:
        # Only an explicit database names its conversation; a transcript path
        # outside ``brain/<conv>/`` names none, so no id is guessed from it.
        if Path(ident).suffix == ".db":
            return _valid_bare_session_id(Path(ident).stem)
        return None
    return _valid_bare_session_id(parts[idx])


def _agy_session_db(session: object) -> Path | None:
    """Resolve an agy agent's conversation SQLite database from its agent_session.

    Another harness's ``agent_session`` is never an agy database: the call-cap
    reader hands this every watched agent's session, and a Copilot worker's
    session id must not resolve to a database path under ``conversations/``.
    """
    if isinstance(session, dict) and not (
        session.get("agent") == "agy" or session.get("source") == AGY_SESSION_SOURCE
    ):
        return None
    ident, recognised = _agy_session_ident(session)
    if not recognised or ident is None:
        return None
    path = Path(ident)
    if path.suffix == ".db":
        return path
    conv_id = _agy_conversation_id(ident)
    if conv_id is None:
        return None
    return analyze_sessions._agy_conversations_dir() / f"{conv_id}.db"


def _agy_watch_session(raw: dict[str, object]) -> tuple[bool, Path | None]:
    """Resolve a watched agent's agy conversation database, ``watch`` style.

    A live agy worker's record that cannot be resolved is ``(True, None)``: its
    settle check fails closed rather than reading a previous launch's ledger
    row. When herdr reports a live agy session, the pane's launch-log
    ``worker_session`` wins if it names an agy launch resolving to a database,
    so a child ``agy -p`` probe's session does not replace the worker's own.
    """
    live_harness = _live_worker_harness(raw)
    if live_harness is not None and live_harness != "agy":
        return False, None
    pane = raw.get("pane_id")
    record: dict[str, object] | None = None
    if isinstance(pane, str) and pane.strip():
        try:
            record = _ledger_record(pane)
        except agent_toolkit_paths.LayoutError:
            record = None
    if _worker_harness(raw, record) != "agy":
        return False, None
    if live_harness is not None:
        live_db = _agy_session_db(raw.get("agent_session"))
        if (
            live_db is not None
            and record is not None
            and record.get("worker_harness") == "agy"
        ):
            recorded_db = _agy_session_db(record.get("worker_session"))
            if recorded_db is not None:
                return True, recorded_db
        return True, live_db
    return True, _agy_session_db((record or {}).get("worker_session"))


def _pi_session_path(session: object) -> str | None:
    """A pi agent's session-file path from its ``agent_session``; else None.

    Anything other than ``{"agent": "pi", "kind": "path", "value": <str>}`` is
    not a pi session file -- never a malformed listing.
    """
    if (
        isinstance(session, dict)
        and session.get("agent") == "pi"
        and session.get("kind") == "path"
        and isinstance(session.get("value"), str)
    ):
        return str(session["value"])
    return None


def _empty_watch_state() -> dict[str, object]:
    return {"agents": {}, "membership": [], "pending_gone": []}


# The caps `watch --run` remembers, by argparse attribute, with the type its flag
# parses to. The step, remind and planning-note flags are not caps.
WATCH_CAPS: dict[str, type] = {
    "cost_cap_agent": float,
    "cost_cap_total": float,
    "cost_cap_watched": float,
    "aic_cap_agent": float,
    "aic_cap_watched": float,
    "call_cap_agent": int,
    "call_cap_total": int,
    "elapsed_cap_agent": float,
    "elapsed_cap_total": float,
}


def _validate_watch_state(state: object) -> dict[str, object]:
    """Type/key-check a parsed watch state; refuse anything that isn't the real shape."""
    if not isinstance(state, dict):
        raise RefusedError(
            "corrupt watch state: not a JSON object", state=QueueState.STORE_UNREADABLE
        )
    agents = state.get("agents")
    if not isinstance(agents, dict):
        raise RefusedError(
            "corrupt watch state: 'agents' is not an object",
            state=QueueState.STORE_UNREADABLE,
        )
    for name, rec in agents.items():
        if not isinstance(name, str) or not isinstance(rec, dict):
            raise RefusedError(
                "corrupt watch state: invalid agent entry",
                state=QueueState.STORE_UNREADABLE,
            )
        acked = rec.get("acked_seq")
        first = rec.get("first_seen_at")
        ever = rec.get("ever_working")
        if (
            not isinstance(acked, int)
            or isinstance(acked, bool)
            or not isinstance(first, (int, float))
            or isinstance(first, bool)
            or not isinstance(ever, bool)
        ):
            raise RefusedError(
                "corrupt watch state: agent entry missing acked_seq/"
                "first_seen_at/ever_working",
                state=QueueState.STORE_UNREADABLE,
            )
        error_ack = rec.get("error_ack")
        if error_ack is not None and not (
            isinstance(error_ack, dict)
            and isinstance(error_ack.get("session_hash"), str)
            and error_ack["session_hash"].strip()
            and isinstance(error_ack.get("identity"), str)
            and error_ack["identity"].strip()
            and isinstance(error_ack.get("acked_at"), (int, float))
            and not isinstance(error_ack.get("acked_at"), bool)
        ):
            raise RefusedError(
                "corrupt watch state: invalid error_ack",
                state=QueueState.STORE_UNREADABLE,
            )
    membership = state.get("membership")
    pending_gone = state.get("pending_gone")
    if not isinstance(membership, list) or not all(
        isinstance(m, str) for m in membership
    ):
        raise RefusedError(
            "corrupt watch state: 'membership' is not a list of strings",
            state=QueueState.STORE_UNREADABLE,
        )
    if not isinstance(pending_gone, list) or not all(
        isinstance(m, str) for m in pending_gone
    ):
        raise RefusedError(
            "corrupt watch state: 'pending_gone' is not a list of strings",
            state=QueueState.STORE_UNREADABLE,
        )
    guard = {
        key: state[key]
        for key in ("guard_audit", "guard_pending")
        if state.get(key) is not None
    }
    audit = guard.get("guard_audit")
    if audit is not None and not (
        isinstance(audit, dict)
        and type(audit.get("offset")) is int
        and audit["offset"] >= 0
        and isinstance(audit.get("file_id"), str)
    ):
        raise RefusedError(
            "corrupt watch state: invalid guard_audit",
            state=QueueState.STORE_UNREADABLE,
        )
    pending = guard.get("guard_pending")
    if pending is not None and (
        not isinstance(pending, dict)
        or any(
            not isinstance(key, str)
            or not re.fullmatch(r"guard-[0-9a-f]{16}", key)
            or not isinstance(e, dict)
            or not isinstance(e.get("worker"), str)
            or not isinstance(e.get("at"), str)
            or not (e.get("message") is None or isinstance(e.get("message"), str))
            or not isinstance(e.get("problems", []), list)
            or not all(isinstance(p, str) for p in e.get("problems", []))
            for key, e in pending.items()
        )
    ):
        raise RefusedError(
            "corrupt watch state: invalid guard_pending",
            state=QueueState.STORE_UNREADABLE,
        )
    validated: dict[str, object] = {
        "agents": agents,
        "membership": list(membership),
        "pending_gone": list(pending_gone),
    }
    validated.update(guard)
    if "cost_acks" in state:
        validated["cost_acks"] = _validate_cost_acks(state["cost_acks"])
    if "caps" in state:
        caps = state["caps"]
        if not isinstance(caps, dict) or not all(
            type(value) is WATCH_CAPS.get(name) and math.isfinite(value) and value > 0
            for name, value in caps.items()
        ):
            raise RefusedError(
                f"corrupt watch state: 'caps' is not a map of known caps: {caps!r}",
                state=QueueState.STORE_UNREADABLE,
            )
        validated["caps"] = caps
    return validated


def _validate_cost_acks(acks: object) -> dict[str, dict[str, object]]:
    """Type-check the optional ``cost_acks`` map (absent in older state files)."""
    if not isinstance(acks, dict):
        raise RefusedError(
            "corrupt watch state: 'cost_acks' is not an object",
            state=QueueState.STORE_UNREADABLE,
        )
    for subject, ack in acks.items():
        ok = (
            isinstance(subject, str)
            and isinstance(ack, dict)
            and (
                ack.get("reason") in COST_REASONS
                or (
                    ack.get("kind") == "planning"
                    and ack.get("reason") == PLANNING_REASON
                )
            )
            and _is_number_or_none(ack.get("usd"))
            and _is_number_or_none(ack.get("aic"))
            and isinstance(ack.get("session_hash"), str)
            and isinstance(ack.get("problems_hash"), str)
            and isinstance(ack.get("day"), str)
            and _is_number_or_none(ack.get("acked_at"))
            and ack.get("acked_at") is not None
        )
        if not ok:
            raise RefusedError(
                f"corrupt watch state: invalid cost_acks entry {subject!r}",
                state=QueueState.STORE_UNREADABLE,
            )
    return acks


def _is_number_or_none(value: object) -> bool:
    return value is None or (
        isinstance(value, (int, float)) and not isinstance(value, bool)
    )


def _load_watch_state(path: Path) -> dict[str, object]:
    if not path.exists():
        return _empty_watch_state()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RefusedError(
            f"cannot read watch state {path}: {exc}", state=QueueState.STORE_UNREADABLE
        ) from exc
    try:
        state = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RefusedError(
            f"corrupt watch state {path}: not valid JSON",
            state=QueueState.STORE_UNREADABLE,
        ) from exc
    return _validate_watch_state(state)


def _save_watch_state(path: Path, state: dict[str, object]) -> None:
    """Atomic write through ``cli_common``, so an interrupted write cannot
    leave a half-written state (the previous state survives)."""
    cli_common.atomic_write_text(path, json.dumps(state, indent=2) + "\n", mode=0o600)


@contextlib.contextmanager
def _watch_lock(state_path: Path) -> Iterator[None]:
    """Hold an exclusive ``fcntl.flock`` for the watcher's lifetime.

    The lock lives on a stable ``<state>.lock`` sibling (never ``os.replace``d,
    unlike the state file), so a second watcher on the same state path fails
    to acquire it and exits 2 immediately.
    """
    lock_path = state_path.with_name(state_path.name + ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RefusedError(
                f"watch state {state_path} is locked by another watcher",
                state=QueueState.WATCH_LOCKED,
            ) from exc
        except OSError as exc:
            # Not contention: the lock itself could not be taken. Say so
            # instead of blaming a second watcher that may not exist.
            raise RefusedError(
                f"watch state {state_path}: cannot lock {lock_path}: {exc}",
                state=QueueState.PRECONDITION,
            ) from exc
        yield
    finally:
        os.close(fd)


def run_watch_state_path(run: str) -> Path:
    """The one fixed watch-state file for ``run``."""
    return (
        foreman_authority.foreman_dir()
        / f"{foreman_authority.validate_run(run)}-watch-state.json"
    )


# ── foreman `watch` cost caps ───────────────────────────────────────────────
#
# Spend is pi's own price-table estimate read from its session JSONL (never the
# pane status line). Every alert is a *condition* on a *subject* (`agent:<name>`,
# `watched`, or `total`); an ack stores the snapshot the report printed, so a
# late ack can never swallow spend that happened after the report. An ack
# snoozes at most one more `--cost-step` of measured spend, or `--cost-remind-s`
# when the spend is not observable (an incomplete measurement or an overflow).

COST_REASONS = ("over_cap", "unmeasured", "incomplete")
COST_DEFAULT_STEP = 1.0
COST_DEFAULT_REMIND_S = 900.0
COST_ESTIMATE_NOTE = "pi native cost from its price table, not provider billing"
COST_PROBLEMS_SHOWN = 20
COST_TOTAL_SUBJECT = "total"
COST_WATCHED_SUBJECT = "watched"
PLANNING_REASON = "no-write"
PLANNING_NOTE_TEXT = "pi worker reached the spend threshold with no file written yet"


def _watch_now() -> datetime:
    """The local-aware current time (patched in tests)."""
    return datetime.now().astimezone()


def _local_midnight(now: datetime) -> datetime:
    """Local midnight of ``now``'s date, using the zone's rules for that date.

    Truncating ``now`` would keep *today's* UTC offset, which is wrong on a DST
    transition day; a naive midnight resolved by ``astimezone`` is not.
    """
    return datetime.combine(now.astimezone().date(), dt_time()).astimezone()


def _positive_finite(raw: str) -> float:
    """argparse type: a finite number > 0 (NaN, infinity and <= 0 refused)."""
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{raw!r} is not a number") from exc
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(f"{raw!r} must be finite and > 0")
    return value


def _positive_int(raw: str) -> int:
    """argparse type: an integer > 0."""
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{raw!r} is not an integer") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(f"{raw!r} must be > 0")
    return value


def _nonnegative_int(raw: str) -> int:
    """argparse type: an integer >= 0 (a launch budget may be zero)."""
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{raw!r} is not an integer") from exc
    if value < 0:
        raise argparse.ArgumentTypeError(f"{raw!r} must be non-negative")
    return value


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _session_hash(session: str | None) -> str:
    return "-" if session is None else _short_hash(session)


def _problems_hash(problems: tuple[str, ...]) -> str:
    return "-" if not problems else _short_hash("\n".join(sorted(problems)))


def _cost_token(
    subject: str,
    snap: dict[str, object],
    day: str,
    *,
    head: str = "cost",
    key: str = "usd",
) -> str:
    """One ``--ack-cost`` token; ``head``/``key`` pick the ack kind and its value."""
    value = snap[key]
    if value is None:
        value_s = "overflow" if head == "cost" else "unmeasured"
    else:
        value_s = repr(float(value))
    return ":".join(
        [
            head,
            subject,
            str(snap["reason"]),
            value_s,
            str(snap["session_hash"]),
            str(snap["problems_hash"]),
            day,
        ]
    )


def _call_token(subject: str, snap: dict[str, object], day: str) -> str:
    calls = snap.get("calls")
    calls_s = "unmeasured" if calls is None else str(calls)
    return ":".join(
        [
            "call",
            subject,
            str(snap["reason"]),
            calls_s,
            str(snap["session_hash"]),
            str(snap["problems_hash"]),
            day,
        ]
    )


def _elapsed_token(subject: str, snap: dict[str, object], day: str) -> str:
    seconds = snap.get("seconds")
    seconds_s = "unmeasured" if seconds is None else repr(round(float(seconds), 2))
    return ":".join(
        [
            "elapsed",
            subject,
            str(snap["reason"]),
            seconds_s,
            str(snap["session_hash"]),
            str(snap["problems_hash"]),
            day,
        ]
    )


def _planning_token(subject: str, snap: dict[str, object], day: str) -> str:
    usd = snap["usd"]
    usd_s = "unmeasured" if usd is None else repr(usd)
    return ":".join(
        [
            "planning",
            subject,
            str(snap["reason"]),
            usd_s,
            str(snap["session_hash"]),
            str(snap["problems_hash"]),
            day,
        ]
    )


def _planning_ack_silences(
    ack: dict[str, object] | None, snap: dict[str, object]
) -> bool:
    """True while a stored planning ack still covers this session.

    Session-bound, not spend-bound: a planning note fires once per worker per
    session, so spend growth, ``day`` and reminder expiry never re-arm it — only
    a session change (a different ``session_hash``) does.
    """
    if not ack or ack.get("kind") != "planning":
        return False
    return (
        ack["reason"] == snap["reason"] and ack["session_hash"] == snap["session_hash"]
    )


def _parse_cost_token(token: str) -> tuple[str, dict[str, object]]:
    """Decode an ``--ack-cost`` token into (subject, stored snapshot); refuse junk."""
    head, sep, rest = token.partition(":")
    parts = rest.rsplit(":", 5) if sep else []
    if head not in ("cost", "aic", "call", "elapsed", "planning") or len(parts) != 6:
        raise RefusedError(f"--ack-cost {token!r} is not a valid alert token")
    subject, reason, val_s, session_hash, problems_hash, day = parts
    fixed_ok = (
        head in ("cost", "call", "elapsed") and subject == COST_TOTAL_SUBJECT
    ) or (head in ("cost", "aic") and subject == COST_WATCHED_SUBJECT)
    if not (fixed_ok or subject.startswith("agent:")):
        raise RefusedError(f"--ack-cost {token!r}: unknown subject {subject!r}")
    # ``no-write`` is planning-only and is never added to COST_REASONS, so
    # cost, AIC, call, and elapsed tokens with that reason are refused.
    if head == "planning":
        if reason != PLANNING_REASON:
            raise RefusedError(f"--ack-cost {token!r}: unknown reason {reason!r}")
    elif reason not in COST_REASONS:
        raise RefusedError(f"--ack-cost {token!r}: unknown reason {reason!r}")
    val: float | None = None
    if val_s not in ("overflow", "unmeasured"):
        try:
            val = float(val_s)
        except ValueError as exc:
            raise RefusedError(f"--ack-cost {token!r}: bad value {val_s!r}") from exc
        if not math.isfinite(val):
            raise RefusedError(f"--ack-cost {token!r}: bad value {val_s!r}")
    return subject, {
        "kind": head,
        "reason": reason,
        "usd": val if head in ("cost", "planning") else None,
        "aic": val if head == "aic" else None,
        "calls": int(val) if head == "call" and val is not None else None,
        "seconds": float(val) if head == "elapsed" and val is not None else None,
        "session_hash": session_hash,
        "problems_hash": problems_hash,
        "day": day,
    }


def _cost_condition(
    measured: analyze_sessions.PiCost, cap: float, incomplete_reason: str
) -> str | None:
    """``over_cap`` first (a known overspend is never hidden), then incompleteness."""
    if measured.usd is None or measured.usd >= cap:
        return "over_cap"
    if not measured.complete:
        return incomplete_reason
    return None


def _cost_ack_silences(
    ack: dict[str, object] | None,
    snap: dict[str, object],
    *,
    subject: str,
    day: str,
    step: float,
    remind_s: float,
    now_ts: float,
    head: str = "cost",
    key: str = "usd",
) -> bool:
    """True while a stored ack still covers this snapshot (see the section rule).

    ``head``/``key`` pick the ack kind and its value field, so pi USD cost and
    Copilot AIC share one rule. Only the day-wide pi total is day-windowed: no
    AIC subject is (``watched`` there caps a session set, not a day).
    """
    if not ack or ack.get("kind", "cost") != head:
        return False
    if (
        ack["reason"] != snap["reason"]
        or ack["session_hash"] != snap["session_hash"]
        or ack["problems_hash"] != snap["problems_hash"]
        or (head == "cost" and subject == COST_TOTAL_SUBJECT and ack["day"] != day)
    ):
        return False
    value, acked = snap[key], ack.get(key)
    if (
        isinstance(value, (int, float))
        and isinstance(acked, (int, float))
        and value >= float(acked) + step
    ):
        return False
    # Spend is observable only on a complete measurement (no problems) without
    # overflow; anything else is snoozed by time, never indefinitely.
    observable = (
        snap["reason"] == "over_cap"
        and value is not None
        and acked is not None
        and snap["problems_hash"] == "-"
    )
    return observable or now_ts - float(ack["acked_at"]) < remind_s


def _call_ack_silences(
    ack: dict[str, object] | None,
    snap: dict[str, object],
    *,
    subject: str,
    day: str,
    remind_s: float,
    now_ts: float,
) -> bool:
    if not ack or ack.get("kind") != "call":
        return False
    if (
        ack["reason"] != snap["reason"]
        or ack["session_hash"] != snap["session_hash"]
        or ack["problems_hash"] != snap["problems_hash"]
        or (subject == COST_TOTAL_SUBJECT and ack["day"] != day)
    ):
        return False
    calls, acked_calls = snap.get("calls"), ack.get("calls")
    if (
        isinstance(calls, int)
        and isinstance(acked_calls, int)
        and calls >= acked_calls + 1
    ):
        return False
    observable = (
        snap["reason"] == "over_cap"
        and calls is not None
        and acked_calls is not None
        and snap["problems_hash"] == "-"
    )
    return observable or now_ts - float(ack["acked_at"]) < remind_s


def _elapsed_ack_silences(
    ack: dict[str, object] | None,
    snap: dict[str, object],
    *,
    subject: str,
    day: str,
    remind_s: float,
    now_ts: float,
) -> bool:
    if not ack or ack.get("kind") != "elapsed":
        return False
    if (
        ack["reason"] != snap["reason"]
        or ack["session_hash"] != snap["session_hash"]
        or ack["problems_hash"] != snap["problems_hash"]
        or (subject == COST_TOTAL_SUBJECT and ack["day"] != day)
    ):
        return False
    sec, acked_sec = snap.get("seconds"), ack.get("seconds")
    if (
        isinstance(sec, (int, float))
        and isinstance(acked_sec, (int, float))
        and sec >= acked_sec + 60.0
    ):
        return False
    observable = (
        snap["reason"] == "over_cap"
        and sec is not None
        and acked_sec is not None
        and snap["problems_hash"] == "-"
    )
    return observable or now_ts - float(ack["acked_at"]) < remind_s


def _watched_cost(
    agents: dict[str, str | None], pi_workers: set[str]
) -> analyze_sessions.PiCost:
    """Sum pi cost across the watched agents' resolved pi sessions only.

    A watched *pi* agent with no resolvable session path fails the aggregate
    closed (``incomplete``) — its spend is unobservable, not zero. A watched
    non-pi agent is excluded: this is a pi USD cap, so agy/copilot spend is out
    of scope. Duplicate session paths are counted once. Problems are prefixed
    with the agent name; overflow or an unreadable session fails closed too.
    """
    by_path: dict[str, str] = {}
    problems: list[str] = []
    complete = True
    for name, session in sorted(agents.items()):
        if session is not None:
            if session not in by_path:
                by_path[session] = name
        elif name in pi_workers:
            problems.append(f"{name}: no pi session path")
            complete = False
    usd: float | None = 0.0
    for path, name in sorted(by_path.items()):
        measured = analyze_sessions.pi_session_cost(Path(path))
        problems.extend(f"{name}: {p}" for p in measured.problems)
        if measured.usd is None:
            usd = None
        elif usd is not None:
            usd += measured.usd
        if not measured.complete:
            complete = False
    if usd is not None and not math.isfinite(usd):
        problems.append("overflow")
        usd = None
        complete = False
    return analyze_sessions.PiCost(usd, complete, tuple(problems))


def _watched_session_key(agents: dict[str, str | None]) -> str:
    """Order-independent identity of the watched set, for ack re-arming."""
    return "\x00".join(
        f"{name}={session or ''}" for name, session in sorted(agents.items())
    )


def _measure_costs(
    args: argparse.Namespace,
    agents: dict[str, str | None],
    acks: dict[str, dict[str, object]],
    pi_workers: set[str],
) -> dict[str, object]:
    """Measure the capped subjects and evaluate their alerts against ``acks``."""
    now = _watch_now()
    day = now.date().isoformat()
    now_ts = now.timestamp()
    snaps: dict[str, tuple[analyze_sessions.PiCost, str | None, str | None]] = {}
    agents_out: dict[str, object] = {}
    total_out: dict[str, object] | None = None
    watched_out: dict[str, object] | None = None

    if args.cost_cap_agent is not None:
        for name, session in sorted(agents.items()):
            if name not in pi_workers:
                continue
            if session is None:
                measured = analyze_sessions.PiCost(0.0, False, ("no pi session path",))
            else:
                measured = analyze_sessions.pi_session_cost(Path(session))
            reason = _cost_condition(measured, args.cost_cap_agent, "unmeasured")
            snaps[f"agent:{name}"] = (measured, session, reason)
            agents_out[name] = {"session": session, **_cost_json(measured)}
    if args.cost_cap_total is not None:
        measured = analyze_sessions.pi_cost_since(_local_midnight(now))
        reason = _cost_condition(measured, args.cost_cap_total, "incomplete")
        snaps[COST_TOTAL_SUBJECT] = (measured, None, reason)
        total_out = _cost_json(measured)
    if args.cost_cap_watched is not None:
        measured = _watched_cost(agents, pi_workers)
        reason = _cost_condition(measured, args.cost_cap_watched, "incomplete")
        snaps[COST_WATCHED_SUBJECT] = (measured, _watched_session_key(agents), reason)
        watched_out = _cost_json(measured)

    alerts: dict[str, object] = {}
    for subject, (measured, session, reason) in snaps.items():
        if reason is None:
            continue
        snap: dict[str, object] = {
            "reason": reason,
            "usd": measured.usd,
            "session_hash": _session_hash(session),
            "problems_hash": _problems_hash(measured.problems),
        }
        if _cost_ack_silences(
            acks.get(subject),
            snap,
            subject=subject,
            day=day,
            step=args.cost_step,
            remind_s=args.cost_remind_s,
            now_ts=now_ts,
        ):
            continue
        alerts[subject] = {
            "reason": reason,
            "usd": measured.usd,
            "ack": _cost_token(subject, snap, day),
        }
    return {
        "day": day,
        "estimate": COST_ESTIMATE_NOTE,
        "cap_agent": args.cost_cap_agent,
        "cap_total": args.cost_cap_total,
        "cap_watched": args.cost_cap_watched,
        "step": args.cost_step,
        "total": total_out,
        "watched": watched_out,
        "agents": agents_out,
        "alerts": alerts,
    }


def _truncate_problems(problems: tuple[str, ...]) -> list[str]:
    """At most ``COST_PROBLEMS_SHOWN`` problems plus a ``... N more`` tail."""
    shown = list(problems[:COST_PROBLEMS_SHOWN])
    hidden = len(problems) - len(shown)
    if hidden > 0:
        shown.append(f"... {hidden} more")
    return shown


def _copilot_error_token(name: str, session_id: str | None, identity: str) -> str:
    """The ``--ack-error`` token for one reported Copilot turn failure.

    The session hash rides in the token rather than being looked up at ack time:
    acknowledgements are applied before the first poll, when a fresh state file
    has no agent record and no listing exists to resolve a session from.
    """
    return f"error:{name}:{_session_hash(session_id)}:{identity}"


def _copilot_error_entry(
    name: str, session_id: str | None, failure: CopilotTurnError
) -> dict[str, object]:
    """One ``errors`` report entry for a current failure or reading problem."""
    entry: dict[str, object] = {
        "message": failure.message,
        "ack": _copilot_error_token(name, session_id, failure.identity),
    }
    if failure.error_type is not None:
        entry["type"] = failure.error_type
    if failure.at is not None:
        entry["at"] = failure.at
    if failure.problems:
        entry["problems"] = _truncate_problems(failure.problems)
    return entry


def _guard_identity(row: dict[str, object], worker: str) -> str:
    """Ack identity for one deny: the nonce keeps same-tick calls distinct."""
    unique = row.get("nonce") or row.get("ts", "")
    return "guard-" + _short_hash(f"{worker}|{row.get('rule', '')}|{unique}")


def _guard_problem_identity(name: str, at: str) -> str:
    """One problem incident per agent, so one ack cannot hide another's."""
    return "guard-" + _short_hash(f"problem|{name}|{at}")


def _guard_sort_key(at: object) -> float:
    """Comparable time across the two writers' ISO timestamp spellings."""
    parsed = cli_common.parse_utc_timestamp(at)
    return parsed.timestamp() if parsed is not None else 0.0


def _after_launch(row_ts: object, launch_ts: object) -> bool:
    """Whether a deny row belongs to the worker's current launch."""
    row_at = cli_common.parse_utc_timestamp(row_ts)
    launch_at = cli_common.parse_utc_timestamp(launch_ts)
    return row_at is None or launch_at is None or row_at >= launch_at


def _init_watch_guard_cursor(state: dict[str, object]) -> None:
    """Start at the audit file's current end; history is not a current deny."""
    if "guard_audit" in state:
        return
    try:
        path = agent_toolkit_paths.path_for("guard-rail-log")
        stat = path.stat()
    except (agent_toolkit_paths.LayoutError, OSError):
        state["guard_audit"] = {"offset": 0, "file_id": ""}
        return
    state["guard_audit"] = {
        "offset": stat.st_size,
        "file_id": f"{stat.st_dev}:{stat.st_ino}",
    }


def _watch_guard_errors(
    state: dict[str, object],
    by_name: dict[str, dict[str, object]],
    targets: set[str],
) -> dict[str, str]:
    """Read only the new audit tail; return the members' slug -> name map.

    Pending entries hold a worker slug, never an agent name; names are resolved
    at report time so a worker left out of one re-arm keeps its deny.
    """
    pending = state.setdefault("guard_pending", {})

    def add_problem(token: str) -> None:
        at = _watch_now().isoformat()
        for name in sorted(set(members.values()) | (set(by_name) & targets)):
            if any(
                isinstance(e, dict)
                and e.get("worker") == reverse.get(name, "")
                and e.get("message") is None
                and e.get("problems") == [token]
                for e in pending.values()
            ):
                continue
            pending[_guard_problem_identity(name, at)] = {
                "worker": reverse.get(name, ""),
                "message": None,
                "at": at,
                "problems": [token],
            }

    members: dict[str, str] = {}
    launches: dict[str, str] = {}
    for name in state["membership"]:
        if name not in by_name:
            continue
        pane = by_name[name].get("pane_id")
        try:
            record = _ledger_record(str(pane)) if pane else None
        except agent_toolkit_paths.LayoutError:
            record = None
        if record is None or record.get("agent") != name:
            continue
        slug, ts = record.get("slug"), record.get("ts")
        if isinstance(slug, str) and slug and isinstance(ts, str):
            members[slug] = name
            launches[slug] = ts
    reverse = {name: slug for slug, name in members.items()}

    try:
        path = agent_toolkit_paths.path_for("guard-rail-log")
        stat = path.stat()
    except FileNotFoundError:
        return members  # best-effort appends mean an absent trail is empty
    except (agent_toolkit_paths.LayoutError, OSError):
        add_problem("guard-audit-unreadable")
        return members

    cursor = state["guard_audit"]
    file_id = f"{stat.st_dev}:{stat.st_ino}"
    if cursor.get("file_id") != file_id or int(cursor["offset"]) > stat.st_size:
        cursor.update(offset=0, file_id=file_id)
    try:
        with path.open("rb") as handle:
            handle.seek(int(cursor["offset"]))
            tail = handle.read()
    except OSError:
        add_problem("guard-audit-unreadable")
        return members

    lines = tail.split(b"\n")
    # The last element is either the empty string after a terminating newline
    # or an incomplete append; neither is a complete row to consume.
    lines.pop()
    for index, raw in enumerate(lines, 1):
        cursor["offset"] = int(cursor["offset"]) + len(raw) + 1
        try:
            row = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            add_problem(f"guard-audit-unparseable@line:{index}")
            continue
        if not isinstance(row, dict):
            add_problem(f"guard-audit-invalid-row@line:{index}")
            continue
        if row.get("rule") != _GUARD_RULE:
            continue
        worker, ts = row.get("worker"), row.get("ts")
        if not (isinstance(worker, str) and worker and isinstance(ts, str) and ts):
            add_problem(f"guard-audit-invalid-row@line:{index}")
            continue
        if worker not in members or not _after_launch(ts, launches[worker]):
            continue  # another watch's worker, or history before this launch
        pending[_guard_identity(row, worker)] = {
            "worker": worker,
            "message": "worker guard error",
            "at": ts,
        }
    return members


def _copilot_error_ack_covers(
    ack: object, session_id: str | None, failure: CopilotTurnError
) -> bool:
    """True while a stored ``error_ack`` still covers this session's failure."""
    return (
        isinstance(ack, dict)
        and ack.get("identity") == failure.identity
        and ack.get("session_hash") == _session_hash(session_id)
    )


def _watched_aic(
    agents: dict[str, str | None], measured: dict[str, CopilotAIC]
) -> CopilotAIC:
    """Sum Copilot AIC across the watched agents' resolved sessions only.

    A watched *Copilot* agent with no resolvable session id fails the aggregate
    closed (``unreadable``): its spend is unobservable, not zero. A watched
    non-Copilot agent never reaches here -- this is an AIC cap, so pi USD and
    agy calls are out of scope. Duplicate session ids are counted once, and
    problems are prefixed with the agent name. The total is the *readable*
    floor: an unobservable session contributes nothing and ``unreadable``
    carries that fact, so a floor already over the cap is still reported.
    """
    seen: set[str] = set()
    problems: list[str] = []
    complete = True
    unreadable = False
    total = 0.0
    for name, session in sorted(agents.items()):
        if session is None:
            one = CopilotAIC(None, False, True, ("missing",))
        else:
            if session in seen:
                continue
            seen.add(session)
            one = measured[session]
        problems.extend(f"{name}: {problem}" for problem in one.problems)
        if one.aic is not None:
            total += one.aic
        if not one.complete:
            complete = False
        if one.unreadable:
            unreadable = True
    return CopilotAIC(total, complete, unreadable, tuple(sorted(set(problems))))


def _measure_aic(
    args: argparse.Namespace,
    agents: dict[str, str | None],
    acks: dict[str, dict[str, object]],
) -> dict[str, object]:
    """Measure Copilot AIC caps without mixing other harnesses' spend."""
    now = _watch_now()
    day = now.date().isoformat()
    now_ts = now.timestamp()
    # One read per session per poll: the agent cap and the watched aggregate
    # both measure from this map.
    measured_by_session = {
        session: copilot_session_aic(session, allow_open_first_turn=True)
        for session in sorted({value for value in agents.values() if value is not None})
    }
    unmeasured = CopilotAIC(None, False, True, ("missing",))

    agent_out: dict[str, object] = {}
    snapshots: dict[str, dict[str, object]] = {}
    if args.aic_cap_agent is not None:
        for name, session in sorted(agents.items()):
            measured = unmeasured if session is None else measured_by_session[session]
            reason = _aic_condition(measured, args.aic_cap_agent)
            # A drifted log has no value to ack; keep the recognised floor for
            # over_cap, but say "unmeasured" the same way the aggregate does.
            reported_aic = None if reason == "unmeasured" else measured.aic
            agent_out[name] = {
                "session": session,
                "aic": reported_aic,
                "complete": measured.complete,
                "unreadable": measured.unreadable,
                "problems": _truncate_problems(measured.problems),
            }
            if reason is not None:
                snapshots[f"agent:{name}"] = {
                    "reason": reason,
                    "aic": reported_aic,
                    "session_hash": _session_hash(session),
                    "problems_hash": _problems_hash(measured.problems),
                }

    watched: dict[str, object] | None = None
    if args.aic_cap_watched is not None:
        agg = _watched_aic(agents, measured_by_session)
        reason = _aic_condition(agg, args.aic_cap_watched)
        # An unmeasured aggregate has no value to report: the token says
        # ``unmeasured`` rather than carrying a partial sum as a measurement.
        watched_aic = None if reason == "unmeasured" else agg.aic
        watched = {
            "aic": watched_aic,
            "complete": agg.complete,
            "problems": _truncate_problems(agg.problems),
            "sessions": len({s for s in agents.values() if s is not None}),
        }
        if reason is not None:
            snapshots[COST_WATCHED_SUBJECT] = {
                "reason": reason,
                "aic": watched_aic,
                "session_hash": _session_hash(_watched_session_key(agents)),
                "problems_hash": _problems_hash(agg.problems),
            }

    alerts: dict[str, object] = {}
    for subject, snap in snapshots.items():
        if _cost_ack_silences(
            acks.get(f"aic:{subject}"),
            snap,
            subject=subject,
            day=day,
            step=args.aic_cost_step,
            remind_s=args.cost_remind_s,
            now_ts=now_ts,
            head="aic",
            key="aic",
        ):
            continue
        alerts[subject] = {
            "reason": snap["reason"],
            "aic": snap["aic"],
            "ack": _cost_token(subject, snap, day, head="aic", key="aic"),
        }
    return {
        "unit": "AIC",
        "day": day,
        "cap_agent": args.aic_cap_agent,
        "cap_watched": args.aic_cap_watched,
        "step": args.aic_cost_step,
        "watched": watched,
        "agents": agent_out,
        "alerts": alerts,
    }


def _aic_condition(measured: CopilotAIC, cap: float) -> str | None:
    """``over_cap`` first, then an unobservable measurement, then incompleteness."""
    if measured.aic is not None and measured.aic >= cap:
        return "over_cap"
    if measured.aic is None or measured.unreadable:
        # A missing/unreadable log and a drifted log are both unmeasured; only
        # the first is ``unreadable`` (a file-level fact).
        return "unmeasured"
    if not measured.complete:
        return "incomplete"
    return None


def _cost_json(measured: analyze_sessions.PiCost) -> dict[str, object]:
    return {
        "usd": measured.usd,
        "complete": measured.complete,
        "problems": _truncate_problems(measured.problems),
    }


def _measure_planning(
    args: argparse.Namespace,
    agents: dict[str, str | None],
    acks: dict[str, dict[str, object]],
) -> dict[str, object]:
    """Planning-checkpoint notes for watched pi agents; report-only, acked once.

    An agent whose session spend passed ``--planning-note-usd`` with no write
    tool call *observed* yet produces a note. The note is advisory, never a
    stop: it only rides in the report and re-fires per session unless acked.
    """
    now = _watch_now()
    day = now.date().isoformat()
    agents_out: dict[str, object] = {}
    alerts: dict[str, object] = {}
    for name, session in sorted(agents.items()):
        if session is None:
            agents_out[name] = {"session": None, "usd": None, "first_write": None}
            continue
        measured = analyze_sessions.pi_session_cost(Path(session))
        first_write = analyze_sessions.pi_session_first_write(Path(session))
        usd = measured.usd
        agents_out[name] = {
            "session": session,
            "usd": usd,
            "first_write": first_write,
        }
        if usd is None or usd < args.planning_note_usd or first_write is not None:
            continue
        subject = f"agent:{name}"
        snap: dict[str, object] = {
            "reason": PLANNING_REASON,
            "usd": usd,
            "session_hash": _session_hash(session),
            "problems_hash": _problems_hash(measured.problems),
        }
        if _planning_ack_silences(acks.get(f"planning:{subject}"), snap):
            continue
        alerts[subject] = {"usd": usd, "ack": _planning_token(subject, snap, day)}
    return {
        "threshold": args.planning_note_usd,
        "note": PLANNING_NOTE_TEXT,
        "agents": agents_out,
        "alerts": alerts,
    }


def _measure_agy_caps(
    args: argparse.Namespace,
    agents: dict[str, tuple[Path | None, float]],
    acks: dict[str, dict[str, object]],
    state: dict[str, object],
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    now = _watch_now()
    day = now.date().isoformat()
    now_ts = now.timestamp()

    agy_sessions = state.setdefault("agy_sessions", {})

    agent_call_snaps: dict[
        str, tuple[analyze_sessions.AgyCalls, Path | None, str | None]
    ] = {}
    agent_elapsed_snaps: dict[str, tuple[float, Path | None, str | None]] = {}
    agents_calls_out: dict[str, object] = {}
    agents_elapsed_out: dict[str, object] = {}

    for name, (db_path, first_seen_at) in sorted(agents.items()):
        if db_path is None:
            measured = analyze_sessions.AgyCalls(
                calls=None,
                complete=False,
                unreadable=True,
                problems=("no agy session database",),
            )
            sess_key = f"unknown:{name}"
        else:
            measured = analyze_sessions.read_agy_session_calls(db_path)
            sess_key = str(db_path)

        agy_sessions[sess_key] = {
            "calls": measured.calls,
            "complete": measured.complete,
            "unreadable": measured.unreadable,
            "problems": list(measured.problems),
            "request_ids": list(measured.request_ids),
        }

        if args.call_cap_agent is not None:
            if measured.unreadable:
                call_reason = "unmeasured"
            elif measured.calls is not None and measured.calls >= args.call_cap_agent:
                call_reason = "over_cap"
            elif not measured.complete:
                call_reason = "incomplete"
            else:
                call_reason = None
            agent_call_snaps[f"agent:{name}"] = (measured, db_path, call_reason)
            agents_calls_out[name] = {
                "unit": "calls",
                "session": str(db_path) if db_path else None,
                "calls": measured.calls,
                "complete": measured.complete,
                "problems": _truncate_problems(measured.problems),
            }

        if args.elapsed_cap_agent is not None and measured.unreadable:
            elapsed_s = max(0.0, time.time() - first_seen_at)
            elapsed_reason = "over_cap" if elapsed_s >= args.elapsed_cap_agent else None
            agent_elapsed_snaps[f"agent:{name}"] = (
                elapsed_s,
                db_path,
                elapsed_reason,
            )
            agents_elapsed_out[name] = {
                "unit": "seconds",
                "session": str(db_path) if db_path else None,
                "seconds": round(elapsed_s, 2),
                "complete": True,
                "problems": [],
            }

    total_calls_out: dict[str, object] | None = None
    total_call_reason: str | None = None
    all_distinct_ids: set[str] = set()
    agg_complete = True
    agg_has_unreadable = False
    agg_problems: list[str] = []

    for s_info in agy_sessions.values():
        if s_info.get("unreadable"):
            agg_complete = False
            agg_has_unreadable = True
            agg_problems.extend(s_info.get("problems", []))
        elif not s_info.get("complete"):
            agg_complete = False
            agg_problems.extend(s_info.get("problems", []))
            all_distinct_ids.update(s_info.get("request_ids", []))
        else:
            all_distinct_ids.update(s_info.get("request_ids", []))

    total_distinct_calls = len(all_distinct_ids)
    if args.call_cap_total is not None:
        if total_distinct_calls >= args.call_cap_total:
            total_call_reason = "over_cap"
        elif not agg_complete:
            total_call_reason = "incomplete"
        else:
            total_call_reason = None
        total_calls_out = {
            "unit": "calls",
            "calls": total_distinct_calls,
            "complete": agg_complete,
            "problems": _truncate_problems(agg_problems),
        }

    total_elapsed_out: dict[str, object] | None = None
    total_elapsed_reason: str | None = None
    tot_elapsed = 0.0
    if args.elapsed_cap_total is not None and agg_has_unreadable:
        tot_elapsed = sum(
            max(0.0, time.time() - first_seen_at)
            for name, (db_path, first_seen_at) in agents.items()
            if db_path is None
            or (agy_sessions.get(str(db_path)) or {}).get("unreadable")
        )
        total_elapsed_reason = (
            "over_cap" if tot_elapsed >= args.elapsed_cap_total else None
        )
        total_elapsed_out = {
            "unit": "seconds",
            "seconds": round(tot_elapsed, 2),
            "complete": True,
            "problems": [],
        }

    calls_alerts: dict[str, object] = {}
    if args.call_cap_agent is not None:
        for subject, (measured, db_path, reason) in agent_call_snaps.items():
            if reason is None:
                continue
            sess_str = str(db_path) if db_path else None
            snap = {
                "reason": reason,
                "calls": measured.calls,
                "session_hash": _session_hash(sess_str),
                "problems_hash": _problems_hash(measured.problems),
            }
            ack = acks.get(f"call:{subject}") or acks.get(subject)
            if _call_ack_silences(
                ack,
                snap,
                subject=subject,
                day=day,
                remind_s=args.cost_remind_s,
                now_ts=now_ts,
            ):
                continue
            calls_alerts[subject] = {
                "unit": "calls",
                "reason": reason,
                "calls": measured.calls,
                "ack": _call_token(subject, snap, day),
            }

    if args.call_cap_total is not None and total_call_reason is not None:
        snap = {
            "reason": total_call_reason,
            "calls": total_distinct_calls,
            "session_hash": "-",
            "problems_hash": _problems_hash(tuple(agg_problems)),
        }
        ack = acks.get(f"call:{COST_TOTAL_SUBJECT}") or acks.get(COST_TOTAL_SUBJECT)
        if not _call_ack_silences(
            ack,
            snap,
            subject=COST_TOTAL_SUBJECT,
            day=day,
            remind_s=args.cost_remind_s,
            now_ts=now_ts,
        ):
            calls_alerts[COST_TOTAL_SUBJECT] = {
                "unit": "calls",
                "reason": total_call_reason,
                "calls": total_distinct_calls,
                "ack": _call_token(COST_TOTAL_SUBJECT, snap, day),
            }

    elapsed_alerts: dict[str, object] = {}
    if args.elapsed_cap_agent is not None:
        for subject, (elapsed_s, db_path, reason) in agent_elapsed_snaps.items():
            if reason is None:
                continue
            sess_str = str(db_path) if db_path else None
            snap = {
                "reason": reason,
                "seconds": elapsed_s,
                "session_hash": _session_hash(sess_str),
                "problems_hash": "-",
            }
            ack = acks.get(f"elapsed:{subject}") or acks.get(subject)
            if _elapsed_ack_silences(
                ack,
                snap,
                subject=subject,
                day=day,
                remind_s=args.cost_remind_s,
                now_ts=now_ts,
            ):
                continue
            elapsed_alerts[subject] = {
                "unit": "seconds",
                "reason": reason,
                "seconds": round(elapsed_s, 2),
                "ack": _elapsed_token(subject, snap, day),
            }

    if args.elapsed_cap_total is not None and total_elapsed_reason is not None:
        snap = {
            "reason": total_elapsed_reason,
            "seconds": tot_elapsed,
            "session_hash": "-",
            "problems_hash": "-",
        }
        ack = acks.get(f"elapsed:{COST_TOTAL_SUBJECT}") or acks.get(COST_TOTAL_SUBJECT)
        if not _elapsed_ack_silences(
            ack,
            snap,
            subject=COST_TOTAL_SUBJECT,
            day=day,
            remind_s=args.cost_remind_s,
            now_ts=now_ts,
        ):
            elapsed_alerts[COST_TOTAL_SUBJECT] = {
                "unit": "seconds",
                "reason": total_elapsed_reason,
                "seconds": round(tot_elapsed, 2),
                "ack": _elapsed_token(COST_TOTAL_SUBJECT, snap, day),
            }

    calls_report: dict[str, object] | None = None
    if args.call_cap_agent is not None or args.call_cap_total is not None:
        calls_report = {
            "unit": "calls",
            "cap_agent": args.call_cap_agent,
            "cap_total": args.call_cap_total,
            "total": total_calls_out,
            "agents": agents_calls_out,
            "alerts": calls_alerts,
        }

    elapsed_report: dict[str, object] | None = None
    if args.elapsed_cap_agent is not None or args.elapsed_cap_total is not None:
        elapsed_report = {
            "unit": "seconds",
            "cap_agent": args.elapsed_cap_agent,
            "cap_total": args.elapsed_cap_total,
            "total": total_elapsed_out,
            "agents": agents_elapsed_out,
            "alerts": elapsed_alerts,
        }

    return calls_report, elapsed_report


_ERROR_ACK_SESSION = re.compile(r"[0-9a-f]{16}|-")
"""Shapes ``_session_hash`` prints for an ``--ack-error`` token."""
_ERROR_ACK_IDENTITY = re.compile(r"[0-9a-f]{16}|unreadable|guard-[0-9a-f]{16}")
"""Shapes a reported turn-failure identity takes (``_short_hash`` or a problem)."""


def _parse_error_token(token: str) -> tuple[str, dict[str, object]]:
    """Decode an ``--ack-error`` token into (agent name, stored ack); refuse junk.

    The token is ``error:<agent name>:<session hash>:<identity>``: the name may
    contain colons, so it is split from the right, where every field is
    colon-free and one of the two shapes this report prints (a 16-hex
    ``_short_hash``, ``-`` for a session-less run, or the fixed ``unreadable``
    identity). Refusing anything else means a typo cannot overwrite a good ack
    with one that matches nothing.
    """
    head, sep, rest = token.partition(":")
    parts = rest.rsplit(":", 2) if sep else []
    if head != "error" or len(parts) != 3:
        raise RefusedError(
            f"--ack-error {token!r} is not error:<agent name>:<session>:<identity>"
        )
    name, session_hash, identity = parts
    if (
        not name.strip()
        or not _ERROR_ACK_SESSION.fullmatch(session_hash)
        or not _ERROR_ACK_IDENTITY.fullmatch(identity)
    ):
        raise RefusedError(f"--ack-error {token!r} is not a token this report prints")
    return name.strip(), {"session_hash": session_hash, "identity": identity}


def _apply_error_acks(args: argparse.Namespace, state: dict[str, object]) -> None:
    """Store each ``--ack-error`` token on the agent it names.

    Applied before the first poll, like every other ack, so a crash after a
    report but before the foreman acts re-reports the same failure.
    """
    if not args.ack_error:
        return
    now_ts = _watch_now().timestamp()
    for token in args.ack_error:
        name, ack = _parse_error_token(token)
        identity = str(ack.get("identity", ""))
        if identity.startswith("guard-"):
            # The cursor never re-reads a consumed row: no memory beyond it.
            state.setdefault("guard_pending", {}).pop(identity, None)
            continue
        rec = state["agents"].setdefault(
            name, {"acked_seq": 0, "first_seen_at": now_ts, "ever_working": False}
        )
        rec["error_ack"] = {**ack, "acked_at": now_ts}


def _apply_cost_acks(args: argparse.Namespace, state: dict[str, object]) -> None:
    """Store each ``--ack-cost`` token's reported snapshot.

    A token whose cap is not set is refused, so an ack is never recorded
    against a cap nobody is watching.
    """
    if not args.ack_cost:
        return
    acks = state.setdefault("cost_acks", {})
    now_ts = _watch_now().timestamp()
    for token in args.ack_cost:
        subject, snap = _parse_cost_token(token)
        kind = snap.get("kind", "cost")
        if kind == "cost":
            if subject == COST_TOTAL_SUBJECT:
                if args.cost_cap_total is None:
                    raise RefusedError(f"--ack-cost {token!r} needs --cost-cap-total")
            elif subject == COST_WATCHED_SUBJECT:
                if args.cost_cap_watched is None:
                    raise RefusedError(f"--ack-cost {token!r} needs --cost-cap-watched")
            elif args.cost_cap_agent is None:
                raise RefusedError(f"--ack-cost {token!r} needs --cost-cap-agent")
        elif kind == "call":
            if subject == COST_TOTAL_SUBJECT and args.call_cap_total is None:
                raise RefusedError(f"--ack-cost {token!r} needs --call-cap-total")
            if subject != COST_TOTAL_SUBJECT and args.call_cap_agent is None:
                raise RefusedError(f"--ack-cost {token!r} needs --call-cap-agent")
        elif kind == "elapsed":
            if subject == COST_TOTAL_SUBJECT and args.elapsed_cap_total is None:
                raise RefusedError(f"--ack-cost {token!r} needs --elapsed-cap-total")
            if subject != COST_TOTAL_SUBJECT and args.elapsed_cap_agent is None:
                raise RefusedError(f"--ack-cost {token!r} needs --elapsed-cap-agent")
        elif kind == "planning":
            if subject == COST_TOTAL_SUBJECT:
                raise RefusedError(
                    f"--ack-cost {token!r}: planning notes are per-agent"
                )
            if args.planning_note_usd is None:
                raise RefusedError(f"--ack-cost {token!r} needs --planning-note-usd")
        elif kind == "aic":
            if subject == COST_WATCHED_SUBJECT:
                if args.aic_cap_watched is None:
                    raise RefusedError(f"--ack-cost {token!r} needs --aic-cap-watched")
            elif args.aic_cap_agent is None:
                raise RefusedError(f"--ack-cost {token!r} needs --aic-cap-agent")
        if kind in ("planning", "aic"):
            # AIC and planning acknowledgements never share cost's bare key.
            acks[f"{kind}:{subject}"] = {**snap, "acked_at": now_ts}
        else:
            acks[subject] = {**snap, "acked_at": now_ts}
            acks[f"{kind}:{subject}"] = {**snap, "acked_at": now_ts}


def _is_session_change(rec: dict[str, object], cur: dict[str, object]) -> bool:
    """Return True if cur represents a new agent session behind an existing name."""
    prev_session = rec.get("agent_session")
    cur_session = cur.get("agent_session")
    if (
        prev_session is not None
        and cur_session is not None
        and cur_session != prev_session
    ):
        return True

    prev_pane = rec.get("pane_id")
    cur_pane = cur.get("pane_id")
    if prev_pane is not None and cur_pane is not None and cur_pane != prev_pane:
        return True

    prev_term = rec.get("terminal_id")
    cur_term = cur.get("terminal_id")
    if prev_term is not None and cur_term is not None and cur_term != prev_term:
        return True

    cur_seq = cur["seq"]
    prev_seq = rec.get("last_seq")
    if prev_seq is not None and cur_seq < prev_seq:
        return True

    acked_seq = rec.get("acked_seq")
    return bool(acked_seq and cur_seq < acked_seq)


def _agy_step_state(db_path: Path | None, *, agent: str) -> _AgyStepState:
    """Classify the worker's step rows: running, permission wait, or settled.

    agy writes one ``steps`` row per tool call; herdr's ``agent_status`` flips
    to ``idle``/``done`` when the *turn* ends, even while a background command
    the worker started is still running. Statuses 1 (queued) and 2 (running)
    are work in flight; 9 waits on agy's permission prompt and needs
    attention. Every row is validated first, so an unknown status refuses
    instead of reading as settled.
    """
    if db_path is None:
        raise RefusedError(
            f"agy worker {agent!r}: no agy session database to read its steps from"
        )
    if not db_path.is_absolute():
        raise RefusedError(
            f"agy worker {agent!r}: agy session database {db_path} is not an "
            "absolute path"
        )
    try:
        info = os.stat(db_path)
    except (OSError, ValueError) as exc:
        raise RefusedError(
            f"agy worker {agent!r}: cannot read agy session database {db_path}: {exc}"
        ) from exc
    if not stat.S_ISREG(info.st_mode):
        raise RefusedError(
            f"agy worker {agent!r}: agy session database {db_path} is missing "
            "or not a file"
        )
    try:
        conn = sqlite3.connect(
            f"{db_path.as_uri()}?mode=ro",
            uri=True,
            timeout=AGY_SQLITE_BUSY_TIMEOUT_S,
        )
    except sqlite3.Error as exc:
        raise RefusedError(
            f"agy worker {agent!r}: cannot open agy session database "
            f"{db_path} read-only: {exc}"
        ) from exc
    try:
        try:
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='steps'"
            ).fetchone()
            if table is None:
                raise RefusedError(
                    f"agy worker {agent!r}: agy session database {db_path} has "
                    "an unrecognised schema: missing 'steps' table"
                )
            rows = conn.execute("SELECT status FROM steps").fetchall()
        except sqlite3.Error as exc:
            raise RefusedError(
                f"agy worker {agent!r}: cannot read agy session database "
                f"{db_path}: {exc}"
            ) from exc
    finally:
        conn.close()
    statuses: set[int] = set()
    for (status,) in rows:
        if (
            not isinstance(status, int)
            or isinstance(status, bool)
            or status not in AGY_STEP_KNOWN_STATUSES
        ):
            raise RefusedError(
                f"agy worker {agent!r}: agy session database {db_path} has an "
                f"unrecognised step status {status!r}"
            )
        statuses.add(status)
    if AGY_STEP_PERMISSION_STATUS in statuses:
        return _AgyStepState.PERMISSION
    if statuses & AGY_STEP_IN_FLIGHT_STATUSES:
        return _AgyStepState.RUNNING
    return _AgyStepState.SETTLED


def _watch_json(payload: dict[str, object], compact: bool) -> str:
    """Serialize one watch report; compact drops per-agent session paths only."""
    if compact:
        payload = dict(payload)
        for name in ("cost", "aic", "planning", "calls", "elapsed"):
            if isinstance(section := payload.get(name), dict) and isinstance(
                section.get("agents"), dict
            ):
                payload[name] = {
                    **section,
                    "agents": {
                        a: {k: v for k, v in e.items() if k != "session"}
                        for a, e in section.get("agents", {}).items()
                    },
                }
    return json.dumps(payload, indent=None if compact else 2)


def _cmd_watch(args: argparse.Namespace) -> None:
    require_herdr_env(os.environ)
    state_path = (
        Path(args.state)
        if args.state
        else _foreman_call(lambda: run_watch_state_path(args.run))
    )
    if not args.state:
        state_path.parent.mkdir(parents=True, exist_ok=True)
    prefix = canonical_prefix(args.prefix) if args.prefix else None
    names = list(args.agents)
    grace = args.grace_s
    timeout = args.timeout_s
    poll = args.poll_s

    with _watch_lock(state_path):
        if args.run:
            _record_coordinator_for_run(args.run)
        state = _load_watch_state(state_path)
        now = time.time()
        _init_watch_guard_cursor(state)

        if args.run:
            # Before _apply_cost_acks, which refuses an ack without its cap.
            for name, value in state.get("caps", {}).items():
                if getattr(args, name) is None:
                    setattr(args, name, value)
        caps = {n: v for n in WATCH_CAPS if (v := getattr(args, n)) is not None}
        print(f"caps in force: {json.dumps(caps) if caps else 'none'}", file=sys.stderr)

        # Acknowledgements are applied before any poll, so a crash after a
        # report but before the foreman acts re-reports the same event.
        for ack in args.ack or []:
            name, sep, seq_s = ack.rpartition("=")
            if not sep or not name or not seq_s.isdigit():
                raise RefusedError(f"--ack {ack!r} is not NAME=SEQ")
            rec = state["agents"].setdefault(
                name, {"acked_seq": 0, "first_seen_at": now, "ever_working": False}
            )
            rec["acked_seq"] = int(seq_s)
        for name in args.ack_gone or []:
            state["pending_gone"] = [n for n in state["pending_gone"] if n != name]
            state["membership"] = [n for n in state["membership"] if n != name]
            state["agents"].pop(name, None)
        _apply_cost_acks(args, state)
        _apply_error_acks(args, state)
        if args.run:
            # Before the first poll, so a killed watcher keeps them; after the
            # acks, so a refused re-arm stores nothing.
            state["caps"] = caps
            _save_watch_state(state_path, state)
        capped = (
            args.cost_cap_agent is not None
            or args.cost_cap_total is not None
            or args.cost_cap_watched is not None
        )
        capped_aic = args.aic_cap_agent is not None or args.aic_cap_watched is not None
        capped_calls = (
            args.call_cap_agent is not None or args.call_cap_total is not None
        )
        capped_elapsed = (
            args.elapsed_cap_agent is not None or args.elapsed_cap_total is not None
        )
        capped_planning = args.planning_note_usd is not None

        strict_checked = False
        deadline = time.monotonic() + timeout
        while True:
            listing = herdr(build_agent_list_argv())
            records = parse_agent_listing_strict(listing)
            by_name = {str(r["name"]): r for r in records}
            present = set(by_name)
            now = time.time()

            if args.strict and not strict_checked:
                strict_checked = True
                missing = sorted(n for n in names if n not in present)
                if missing:
                    _save_watch_state(state_path, state)
                    raise RefusedError(
                        f"--strict: {' '.join(missing)} absent from the first listing"
                    )

            targets = set(names)
            if prefix:
                targets |= {n for n in present if n.startswith(f"{prefix}-")}

            for name in sorted(present & targets):
                if name not in state["membership"]:
                    state["membership"].append(name)
                cur = by_name[name]
                prev = state["agents"].get(name)
                # Snapshot the retry marker BEFORE mutating: the record is
                # mutated in place below, so `prev` and the stored dict are
                # the same object.
                prev_logged = prev.get("logged_session") if prev is not None else None
                if prev is None:
                    state["agents"][name] = {
                        "acked_seq": 0,
                        "first_seen_at": now,
                        "ever_working": cur["status"] == "working",
                        "last_seq": cur["seq"],
                        "agent_session": cur.get("agent_session"),
                        "pane_id": cur.get("pane_id"),
                        "terminal_id": cur.get("terminal_id"),
                    }
                else:
                    rec = prev
                    if _is_session_change(rec, cur):
                        rec["first_seen_at"] = now
                        rec["ever_working"] = cur["status"] == "working"
                        rec["acked_seq"] = 0
                        # A reused name in a new pane/session starts clean.
                        rec.pop("logged_session", None)
                        prev_logged = None
                    elif cur["status"] == "working":
                        rec["ever_working"] = True
                    rec["last_seq"] = cur["seq"]
                    rec["agent_session"] = cur.get("agent_session")
                    rec["pane_id"] = cur.get("pane_id")
                    rec["terminal_id"] = cur.get("terminal_id")

                # Backfill the launch ledger once the worker's session is known,
                # retrying on a later poll if this one was skipped (lock busy /
                # record not yet appended). No launch-log I/O once logged_session
                # matches.
                cur_session_id = _worker_session_id(cur.get("agent_session"))
                if (
                    cur_session_id
                    and prev_logged != cur_session_id
                    and _record_worker_session(
                        pane=cur.get("pane_id"), session=cur.get("agent_session")
                    )
                ):
                    state["agents"][name]["logged_session"] = cur_session_id

            resolved_sessions = {
                n: _agy_watch_session(by_name[n]["raw_agent"])
                for n in sorted(present & targets)
            }

            # A Copilot worker's own event log is the only place a failed turn
            # shows: herdr reports the pane idle/done after the provider call
            # failed. Live metadata only -- the launch ledger's newest row for a
            # pane can be an older Copilot session, which would attach that dead
            # session's real error message to a live worker.
            failures: dict[str, tuple[str | None, CopilotTurnError]] = {}
            acked_failures: set[str] = set()
            for name in sorted(present & targets):
                raw = by_name[name]["raw_agent"]
                if not _is_copilot_agent(raw):
                    continue
                session_id = _worker_session_id(
                    raw.get("agent_session"), harness="copilot"
                )
                failure = copilot_turn_error(session_id)
                if failure is None:
                    continue
                ack = state["agents"][name].get("error_ack")
                if _copilot_error_ack_covers(ack, session_id, failure):
                    # Only a confirmed failure's own pane status is suppressed
                    # below; a reading problem never had that entry to begin
                    # with, so it is simply quiet until its cause changes.
                    if failure.confirmed:
                        acked_failures.add(name)
                    continue
                failures[name] = (session_id, failure)
            errors = {
                name: _copilot_error_entry(name, session_id, failure)
                for name, (session_id, failure) in failures.items()
            }
            members = _watch_guard_errors(state, by_name, targets)
            guard_entries: dict[str, tuple[int, dict[str, object]]] = {}
            for identity, entry in state.get("guard_pending", {}).items():
                if not isinstance(entry, dict):
                    continue
                worker = entry.get("worker")
                if worker == "":
                    names = sorted(present & targets)  # a trail problem
                elif isinstance(worker, str) and worker in members:
                    names = [members[worker]]
                else:
                    continue
                rank = 2 if entry.get("message") is not None else 1
                for name in names:
                    if name not in (present & targets):
                        continue
                    prior = guard_entries.get(name)
                    if prior is not None and (
                        prior[0] > rank
                        or (
                            prior[0] == rank
                            and _guard_sort_key(prior[1].get("at"))
                            <= _guard_sort_key(entry.get("at"))
                        )
                    ):
                        continue
                    printed: dict[str, object] = {
                        "message": entry.get("message"),
                        "type": _GUARD_RULE,
                        "at": entry.get("at"),
                        "worker": worker,
                        "ack": _copilot_error_token(name, None, identity),
                    }
                    if isinstance(entry.get("problems"), list):
                        printed["problems"] = entry["problems"]
                    guard_entries[name] = (rank, printed)
            for name, (rank, printed) in guard_entries.items():
                if name not in errors or rank == 2:
                    errors[name] = printed

            attention: dict[str, dict[str, object]] = {}
            refusals: dict[str, str] = {}
            for name in sorted(present & targets):
                rec = by_name[name]
                agent = state["agents"][name]
                if (
                    name in guard_entries
                    and guard_entries[name][1]["message"] is not None
                ):
                    attention[name] = {"status": "failed", "seq": rec["seq"]}
                    continue
                if name in failures and failures[name][1].confirmed:
                    # A read failure outranks the pane status: that is the whole
                    # point (herdr calls the pane done/idle after the error), and
                    # it may also be a `working` pane that is really stuck.
                    attention[name] = {"status": "failed", "seq": rec["seq"]}
                    continue
                if name in acked_failures and rec["status"] in ("done", "idle"):
                    # The acked dead turn: re-reporting its own done/idle right
                    # after the ack is the noise this item removes. A `blocked`
                    # or any other status still reports normally below.
                    continue
                if rec["status"] not in WATCH_ATTENTION_STATUSES:
                    continue
                if rec["seq"] == agent["acked_seq"]:
                    continue
                in_grace = rec["status"] == "idle" and (
                    now - agent["first_seen_at"] < grace and not agent["ever_working"]
                )
                if rec["status"] in ("done", "idle"):
                    try:
                        is_agy, db_path = resolved_sessions[name]
                        if is_agy:
                            step = _agy_step_state(db_path, agent=name)
                            if step is _AgyStepState.RUNNING:
                                # The turn ended but a command it started is
                                # still running: hold the settle back. Nothing
                                # is acked, so the same seq reports once the
                                # step settles.
                                if not in_grace:
                                    agent["ever_working"] = True
                                continue
                            if step is _AgyStepState.PERMISSION:
                                attention[name] = {
                                    "status": "blocked",
                                    "seq": rec["seq"],
                                }
                                continue
                    except RefusedError as exc:
                        # A fresh idle worker may not have written its database
                        # yet; grace stays quiet on an unreadable record.
                        if not in_grace:
                            refusals[name] = str(exc)
                        continue
                if in_grace:
                    continue
                attention[name] = {"status": rec["status"], "seq": rec["seq"]}

            for name in state["membership"]:
                if name in present:
                    continue
                is_target = name in names or (
                    prefix is not None and name.startswith(f"{prefix}-")
                )
                if is_target and name not in state["pending_gone"]:
                    state["pending_gone"].append(name)

            gone = sorted(state["pending_gone"])
            all_records = {
                name: {"status": by_name[name]["status"], "seq": by_name[name]["seq"]}
                for name in sorted(present & targets)
            }
            report: dict[str, object] = {
                "attention": attention,
                "gone": gone,
                "all": all_records,
            }
            report["caps"] = caps
            if errors:
                report["errors"] = errors
            if capped:
                cost_agents = {
                    n: by_name[n]["session_path"] for n in sorted(present & targets)
                }
                report["cost"] = _measure_costs(
                    args,
                    cost_agents,
                    state.get("cost_acks", {}),
                    {n for n in cost_agents if _is_pi_agent(by_name[n]["raw_agent"])},
                )
            if capped_aic:
                copilot_agents: dict[str, str | None] = {}
                for n in sorted(present & targets):
                    identified, session_id = _copilot_watch_session(
                        by_name[n]["raw_agent"]
                    )
                    if identified:
                        copilot_agents[n] = session_id
                report["aic"] = _measure_aic(
                    args, copilot_agents, state.get("cost_acks", {})
                )
            if capped_calls or capped_elapsed:
                agy_sessions = state.get("agy_sessions")
                if isinstance(agy_sessions, dict):
                    for n in sorted(present & targets):
                        is_agy, db_path = resolved_sessions[n]
                        live_db = _agy_session_db(
                            by_name[n]["raw_agent"].get("agent_session")
                        )
                        if (
                            is_agy
                            and db_path is not None
                            and live_db is not None
                            and db_path != live_db
                        ):
                            agy_sessions.pop(str(live_db), None)
                calls_rep, elapsed_rep = _measure_agy_caps(
                    args,
                    {
                        n: (
                            resolved_sessions[n][1],
                            state["agents"][n]["first_seen_at"],
                        )
                        for n in sorted(present & targets)
                    },
                    state.get("cost_acks", {}),
                    state,
                )
                if calls_rep is not None:
                    report["calls"] = calls_rep
                if elapsed_rep is not None:
                    report["elapsed"] = elapsed_rep
            if capped_planning:
                report["planning"] = _measure_planning(
                    args,
                    {n: by_name[n]["session_path"] for n in sorted(present & targets)},
                    state.get("cost_acks", {}),
                )

            cost_alerts = bool(capped and report.get("cost", {}).get("alerts"))
            aic_alerts = bool(capped_aic and report.get("aic", {}).get("alerts"))
            calls_alerts = bool(capped_calls and report.get("calls", {}).get("alerts"))
            elapsed_alerts = bool(
                capped_elapsed and report.get("elapsed", {}).get("alerts")
            )
            planning_alerts = bool(
                capped_planning and report.get("planning", {}).get("alerts")
            )

            if refusals:
                # Save first: --ack/--ack-cost values the caller supplied are
                # already applied, and nothing shown here is acked. The report
                # goes out with it so a peer's pending attention still lands.
                _save_watch_state(state_path, state)
                print(_watch_json({**report, "refused": refusals}, args.compact))
                raise RefusedError(
                    "; ".join(refusals[name] for name in sorted(refusals)),
                    state=QueueState.WATCH_REFUSED,
                )

            if (
                attention
                or gone
                or errors
                or cost_alerts
                or aic_alerts
                or calls_alerts
                or elapsed_alerts
                or planning_alerts
            ):
                _save_watch_state(state_path, state)
                print(_watch_json(report, args.compact))
                return

            _save_watch_state(state_path, state)
            if time.monotonic() >= deadline:
                print(_watch_json({**report, "timeout": True}, args.compact))
                raise failure_contract.DeclaredResult(WATCH_TIMEOUT_EXIT)
            time.sleep(poll)


def cmd_watch(args: argparse.Namespace) -> None:
    """Report the first watched agent that needs attention; exit 124 on timeout.

    Caps given to ``watch --run <run>`` are remembered in that run's watch
    state and reused by a later re-arm that omits them; a cap on the command
    line replaces the stored one, and a stored value that cannot be read is a
    refusal. Every report carries a ``caps`` object (``{}`` when none), and the
    caps in force are printed once to stderr at startup, before any poll.

    An agy worker's ``done``/``idle`` is held back while its own conversation
    database still has a queued or running step, and a step waiting on agy's
    permission prompt is reported as ``blocked`` attention. When that database
    cannot be read, the report goes out with a ``refused`` map and the command
    exits 2 (a failure: stderr ends with one footer). Call/elapsed caps measure
    the pane's recorded agy session; child agy sessions are not counted.
    ``--compact`` prints one line and omits per-agent session paths; nothing else changes.
    """
    try:
        _cmd_watch(args)
    except RefusedError as exc:
        _die(str(exc), state=exc.state, code=2)


# ── worker session log ────────────────────────────────
#
# Both `handoff` and `answer` need the worker's pi session file for facts the
# pane's visible snapshot can hide. Resolution and parsing live here so the two
# subcommands cannot drift apart. `handoff` additionally reads a Copilot
# worker's per-session `events.jsonl`, whose session id is not a pi session
# file, so only that path consults the ledger.

HANDOFF_LINE_PREFIX = "FOREMAN-HANDOFF slug="
"""The exact prefix a worker's landing handoff line starts with."""


def _readable_file(raw: str) -> Path | None:
    """``raw`` as an existing regular file, or None when it is not one."""
    try:
        return Path(raw) if Path(raw).is_file() else None
    except OSError:
        return None


def _ledger_record(pane: str) -> dict[str, object] | None:
    """The newest well-formed launch record for ``pane``; else None.

    Read-only, and deliberately the newest row *for the pane* rather than the
    newest row carrying a ``worker_session``: a reused pane must never answer
    with an earlier launch's transcript. ``_update_launch_record_session``
    stays the only writer of ``worker_session``.
    """
    try:
        text = launch_log_file().read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(text.splitlines()):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and record.get("pane") == pane:
            return record
    return None


def _ledger_session_file(pane: str) -> Path | None:
    """The newest launch-log record's session file for ``pane``; else None.

    Read-only: the first matching row, scanning back from the end, that carries
    a ``worker_session`` wins, and a row without one is skipped.
    ``_update_launch_record_session`` stays the only writer.
    """
    try:
        text = launch_log_file().read_text(encoding="utf-8")
    except OSError:
        return None
    for line in reversed(text.splitlines()):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or record.get("pane") != pane:
            continue
        session = record.get("worker_session")
        if not isinstance(session, str) or not session.strip():
            continue
        return _readable_file(session)
    return None


def worker_session_file(info: dict[str, str], pane: str) -> Path | None:
    """The worker's pi session file, from live agent metadata then the ledger."""
    live = _readable_file(info.get("session_path") or "")
    if live is not None:
        return live
    return _ledger_session_file(pane)


def _newest_pi_session_file(
    info: dict[str, str], record: dict[str, object] | None
) -> Path | None:
    """The pi session file `handoff` and `answer` may act on.

    Live metadata, else the pane's newest launch row only.
    ``_ledger_session_file`` scans back past a newer row without a
    ``worker_session``, which can reach an *earlier* launch on a reused pane;
    acting on that transcript would answer or cancel a question the current
    worker never asked. So only the newest row counts, and only when it is
    not another harness's.
    """
    live = _readable_file(info.get("session_path") or "")
    if live is not None:
        return live
    if record is None:
        return None
    harness = record.get("worker_harness")
    if isinstance(harness, str) and harness.strip() not in ("", "pi"):
        return None
    session = record.get("worker_session")
    return _readable_file(session if isinstance(session, str) else "")


def _single_path_component(name: str) -> bool:
    """Whether ``name`` names one entry inside a directory, never a path."""
    return bool(name) and name not in (".", "..") and not any(c in name for c in "/\\")


def copilot_session_dir() -> Path:
    """Where Copilot's CLI keeps one directory per session."""
    return Path.home() / ".copilot" / "session-state"


def copilot_events_path(session_id: str | None) -> Path | None:
    """Copilot's event-log path for ``session_id``; else None.

    ``session_id`` must be a bare session id: a path, ``.``/``..`` or a blank
    value cannot name a session directory, and joining one would resolve
    outside the sessions root. The file itself may not exist yet -- a probe
    takes its baseline before the first event is written.
    """
    if not isinstance(session_id, str):
        return None
    ident = session_id.strip()
    if not _single_path_component(ident):
        return None
    return copilot_session_dir() / ident / "events.jsonl"


def copilot_events_file(session_id: str | None) -> Path | None:
    """Copilot's own event log for ``session_id``; else None."""
    path = copilot_events_path(session_id)
    return _readable_file(str(path)) if path is not None else None


_COPILOT_EVENT_INVALID_UTF8 = "invalid-utf8"
_COPILOT_EVENT_MALFORMED_JSON = "malformed-json"
_COPILOT_EVENT_NON_OBJECT = "non-object"

_COPILOT_EVENT_PROBLEM_MESSAGES = {
    _COPILOT_EVENT_INVALID_UTF8: "events.jsonl contains invalid UTF-8",
    _COPILOT_EVENT_MALFORMED_JSON: "events.jsonl contains malformed JSON",
    _COPILOT_EVENT_NON_OBJECT: "events.jsonl record is not an object",
}


@dataclass(frozen=True)
class _CopilotEvent:
    """One complete events.jsonl line: its record, or what stopped it being one.

    ``text`` is the decoded line exactly as read, trailing newline included --
    :func:`_copilot_turn_identity` hashes it, so dropping the terminator would
    change every persisted ack identity. ``problem`` is set exactly when
    ``record`` is None, and ``cause`` carries the decode/parse exception for a
    reader that chains its own error.
    """

    line_no: int
    text: str
    record: dict[str, object] | None
    problem: str | None
    cause: Exception | None = None


class _CopilotEventLog:
    """A Copilot event log opened for reading; iterates :class:`_CopilotEvent`.

    Opening happens in ``__init__``, not on the first ``next()``: each reader
    keeps its own open-time classification (missing vs. unreadable) exactly
    where it was, and the handle closes on the way out of the ``with`` even when
    a reader stops at its first decisive record.
    """

    def __init__(self, path: Path) -> None:
        self._handle = path.open("rb")

    def __enter__(self) -> Iterator[_CopilotEvent]:
        return self._records()

    def __exit__(self, *exc: object) -> None:
        self._handle.close()

    def _records(self) -> Iterator[_CopilotEvent]:
        for line_no, raw in enumerate(self._handle, 1):
            if not raw.endswith(b"\n"):
                # A live appender's unterminated tail is not a record yet, and
                # this test runs before decode so a torn line names no problem.
                continue
            if not raw.strip():
                # Bytes, not text: ``str.strip()`` would also swallow Unicode
                # whitespace JSON rejects, hiding a malformed line.
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                yield _CopilotEvent(line_no, "", None, _COPILOT_EVENT_INVALID_UTF8, exc)
                continue
            try:
                value = json.loads(text)
            except (ValueError, RecursionError) as exc:
                # ``JSONDecodeError`` is a ``ValueError``; so is an over-limit
                # integer literal, and nesting deep enough raises from the C
                # scanner. One bad line is a named problem, never a crash.
                yield _CopilotEvent(
                    line_no, text, None, _COPILOT_EVENT_MALFORMED_JSON, exc
                )
                continue
            if not isinstance(value, dict):
                yield _CopilotEvent(line_no, text, None, _COPILOT_EVENT_NON_OBJECT)
                continue
            yield _CopilotEvent(line_no, text, value, None)


def _open_copilot_events(path: Path) -> _CopilotEventLog:
    """Open a Copilot event log; raises what ``Path.open`` raises."""
    return _CopilotEventLog(path)


@dataclass(frozen=True)
class CopilotAIC:
    """Copilot AI-Credit spend read from one session event log."""

    aic: float | None
    complete: bool
    unreadable: bool
    problems: tuple[str, ...]


def _copilot_usage_shaped(record: dict[str, object]) -> bool:
    """Whether a record carries Copilot's usage accounting payload."""
    data = record.get("data")
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return False
    return isinstance(usage.get("copilotUsage"), dict) or isinstance(
        usage.get("aiCreditsStatus"), str
    )


def _copilot_is_assistant_activity(kind: object) -> bool:
    """Whether an event type proves the assistant has taken a turn."""
    return isinstance(kind, str) and (
        kind.startswith("assistant.") or kind == "tool.execution_start"
    )


def _copilot_turn_id(data: dict[str, object]) -> str | None:
    """Return a non-blank Copilot turn id from event data."""
    value = data.get("turnId")
    return value.strip() if isinstance(value, str) and value.strip() else None


def copilot_session_aic(
    session_id: str | None, *, allow_open_first_turn: bool = False
) -> CopilotAIC:
    """Sum one Copilot session's native AI Credits from its event log.

    Reads the log as raw bytes and splits on newline bytes only, so a live
    appender's unterminated tail is ignored rather than counted or reported.
    Any terminated line that cannot be decoded, parsed, or read as a usage
    record marks the result incomplete and names itself in ``problems``; a
    single bad line never raises out of here. Missing and unreadable logs are
    ``unreadable`` with ``aic=None``, never a measured zero. A record whose type
    left the usage family but whose payload is usage-shaped is named as
    ``unrecognised-usage`` and makes the spend unmeasurable (``None`` unless a
    recognised floor is still available for an over-cap alert); an active
    session with no recognised usage record in a closed turn is ``incomplete``.
    Live watch may opt into ``allow_open_first_turn``: a valid first turn start
    with no activity before it and no matching end or later-turn boundary stays
    in flight instead of missing usage. The default is fail-closed for historical
    and direct callers. Waiting on an open ``ask_user`` remains complete.
    ``unreadable`` stays reserved for file-level failures so readability decisions
    elsewhere need no problem-token parser.
    """
    path = copilot_events_file(session_id)
    if path is None:
        return CopilotAIC(None, False, True, ("missing",))

    total_nano = 0
    problems: list[str] = []
    complete = True
    recognised_usage = False
    unrecognised_usage = False
    activity_line: int | None = None
    open_questions: set[str] = set()
    first_lifecycle_seen = False
    open_first_turn_id: str | None = None
    try:
        log = _open_copilot_events(path)
    except (OSError, ValueError):
        return CopilotAIC(None, False, True, ("unreadable",))

    with log as events:
        try:
            for event in events:
                record = event.record
                if record is None:
                    complete = False
                    problems.append(f"{event.problem}@line:{event.line_no}")
                    continue
                kind = record.get("type")
                question = _copilot_ask_user_state(record)
                if question is not None:
                    call_id, is_open = question
                    if is_open:
                        open_questions.add(call_id)
                    else:
                        open_questions.discard(call_id)
                if kind == "session.usage_record":
                    recognised_usage = True
                    data = record.get("data")
                    usage = data.get("usage") if isinstance(data, dict) else None
                    copilot_usage = (
                        usage.get("copilotUsage") if isinstance(usage, dict) else None
                    )
                    if not isinstance(copilot_usage, dict):
                        complete = False
                        problems.append(f"missing-usage@line:{event.line_no}")
                        continue
                    if usage.get("aiCreditsStatus") != "complete":
                        complete = False
                        problems.append(f"invalid-status@line:{event.line_no}")
                    value = copilot_usage.get("totalNanoAiu")
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, int)
                        or value < 0
                    ):
                        complete = False
                        problems.append(f"invalid-total@line:{event.line_no}")
                        continue
                    total_nano += value
                    continue
                data = record.get("data")
                turn_data = data if isinstance(data, dict) else {}
                if allow_open_first_turn:
                    if isinstance(kind, str) and kind.startswith(
                        "assistant.turn_start"
                    ):
                        if not first_lifecycle_seen:
                            first_lifecycle_seen = True
                            candidate = (
                                _copilot_turn_id(turn_data)
                                if kind == "assistant.turn_start"
                                else None
                            )
                            if kind == "assistant.turn_start" and activity_line is None:
                                open_first_turn_id = candidate
                        else:
                            open_first_turn_id = None
                    elif isinstance(kind, str) and kind.startswith(
                        "assistant.turn_end"
                    ):
                        if not first_lifecycle_seen:
                            first_lifecycle_seen = True
                        open_first_turn_id = None
                    elif isinstance(kind, str) and kind.startswith(
                        (COPILOT_TURN_BOUNDARY_EVENT, COPILOT_TURN_ERROR_EVENT)
                    ):
                        open_first_turn_id = None
                if activity_line is None and _copilot_is_assistant_activity(kind):
                    activity_line = event.line_no
                if _copilot_usage_shaped(record):
                    unrecognised_usage = True
                    complete = False
                    problems.append(f"unrecognised-usage@line:{event.line_no}")
        except OSError:
            return CopilotAIC(None, False, True, ("unreadable",))

    if (
        not recognised_usage
        and not unrecognised_usage
        and activity_line is not None
        and not open_questions
        and open_first_turn_id is None
    ):
        complete = False
        problems.append(f"no-usage-record@line:{activity_line}")
    return CopilotAIC(
        None
        if unrecognised_usage and not recognised_usage
        else total_nano / 1_000_000_000,
        complete,
        False,
        tuple(sorted(set(problems))),
    )


# Copilot's write-family tool names: what a file modification looks like on
# its event log (``guard_rails`` guards the same three).
_COPILOT_WRITE_TOOLS = frozenset({"create", "edit", "apply_patch"})

COPILOT_TURN_ERROR_EVENT = "session.error"
"""The Copilot event type that marks a failed turn (a prefix; see the reader)."""
COPILOT_TURN_BOUNDARY_EVENT = "user.message"
"""The Copilot event type that starts a new user turn (a prefix; see the reader)."""
COPILOT_UNREADABLE_IDENTITY = "unreadable"
"""The fixed ack identity for a log that exists but cannot be read."""


@dataclass(frozen=True)
class CopilotTurnError:
    """One Copilot session's current, unread failure, or a problem reading it.

    ``confirmed`` is True only when a ``session.error`` record was read: a
    problems-only result says the log could not be read, never that a turn died.
    """

    message: str | None
    error_type: str | None
    at: str | None
    identity: str
    problems: tuple[str, ...]
    confirmed: bool


def _copilot_turn_identity(line_no: int, line: str) -> str:
    """A per-record ack identity: a digest of the line number and its text.

    Deliberately not the record's own ``id``: nothing establishes that Copilot
    mints a fresh one per record, and an identity reused across turns would let
    one ack silence a later failure. The line number keeps an identical record
    on a later turn distinct; the content keeps a rewritten log from reusing an
    acknowledged identity.
    """
    return _short_hash(f"{line_no}\n{line}")


def _copilot_unreadable_turn() -> CopilotTurnError:
    """An unreadable log's result: a problem, never a confirmed dead turn."""
    return CopilotTurnError(
        None, None, None, COPILOT_UNREADABLE_IDENTITY, ("unreadable",), False
    )


def _copilot_turn_error_record(
    record: dict[str, object], line_no: int, line: str
) -> CopilotTurnError:
    """Read one ``session.error``-shaped record into a result (fail closed)."""
    identity = _copilot_turn_identity(line_no, line)
    data = record.get("data")
    message = data.get("message") if isinstance(data, dict) else None
    stamp = record.get("timestamp")
    at = stamp.strip() if isinstance(stamp, str) and stamp.strip() else None
    if not isinstance(message, str) or not message.strip():
        return CopilotTurnError(
            None, None, at, identity, (f"unparseable-error@line:{line_no}",), False
        )
    error_type = data.get("errorType")
    return CopilotTurnError(
        message,
        error_type.strip()
        if isinstance(error_type, str) and error_type.strip()
        else None,
        at,
        identity,
        (),
        True,
    )


def _copilot_unrecognised_error(line_no: int, line: str) -> CopilotTurnError:
    """An error-shaped record this module cannot classify: a reading problem."""
    return CopilotTurnError(
        None,
        None,
        None,
        _copilot_turn_identity(line_no, line),
        (f"unrecognised-error@line:{line_no}",),
        False,
    )


def copilot_turn_error(session_id: str | None) -> CopilotTurnError | None:
    """The session log's current failed turn; None when it names none.

    Reads ``~/.copilot/session-state/<session_id>/events.jsonl`` as raw bytes and
    splits on newline bytes only, so a live appender's unterminated tail is
    ignored rather than read as a partial record -- the same rule
    :func:`copilot_session_aic` uses on the same file.

    The current failure is the last ``session.error``-shaped record with no
    ``user.message`` (or renamed ``user.message*``) record after it: a new user
    turn means the operator already moved past the failure. Nothing else clears
    it -- an error is a turn's last word in every real log observed.

    Fail-closed on the payload, not on the type: a ``session.error*`` record whose
    payload is not ``{"data": {"message": <non-blank string>}}`` is a named
    problem (``confirmed=False``), and an unreadable log is a problem too. A
    record this module cannot classify at all (malformed JSON, non-object) is
    skipped, as :func:`_copilot_handoff_line` skips it. An unrecognised type
    whose data carries both a non-blank ``message`` and a non-blank
    ``errorType`` is different: it is a named ``unrecognised-error`` reading
    problem, never a silent no-failure result. Ordinary ``session.info`` and
    ``session.warning`` records carry ``infoType``/``warningType`` instead, so
    they stay non-errors. The most recent error or error-shaped record in the
    current turn wins.
    """
    path = copilot_events_path(session_id)
    if path is None:
        return None
    candidate: CopilotTurnError | None = None
    try:
        log = _open_copilot_events(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        # Including NotADirectoryError: a session id that names a regular file
        # is a layout this code does not understand, not a missing log.
        return _copilot_unreadable_turn()

    with log as events:
        try:
            for event in events:
                record = event.record
                if record is None:
                    continue
                kind = record.get("type")
                if not isinstance(kind, str):
                    continue
                # ``user.message*``: dot and underscore suffixes both name a
                # new turn written by a renamed Copilot event vocabulary.
                if kind.startswith(COPILOT_TURN_BOUNDARY_EVENT):
                    candidate = None
                    continue
                if kind.startswith(COPILOT_TURN_ERROR_EVENT):
                    candidate = _copilot_turn_error_record(
                        record, event.line_no, event.text
                    )
                else:
                    data = record.get("data")
                    if not isinstance(data, dict):
                        continue
                    message = data.get("message")
                    error_type = data.get("errorType")
                    if (
                        isinstance(message, str)
                        and message.strip()
                        and isinstance(error_type, str)
                        and error_type.strip()
                    ):
                        candidate = _copilot_unrecognised_error(
                            event.line_no, event.text
                        )
        except OSError:
            return _copilot_unreadable_turn()
    return candidate


@dataclass(frozen=True)
class CopilotFirstWrite:
    """One Copilot session's time from session start to its first file write."""

    minutes: float | None
    complete: bool
    unreadable: bool
    problems: tuple[str, ...]


def _copilot_start_ts(
    record: dict[str, object], fields: dict[str, object]
) -> datetime | None:
    """When a ``session.start`` record says the session began, else None.

    ``data.startTime`` is the primary surface; the record's own top-level
    ``timestamp`` is the fallback for a log that omits it (they sit within a
    fraction of a second of each other on real logs).
    """
    for raw in (fields.get("startTime"), record.get("timestamp")):
        if not isinstance(raw, str):
            continue
        _, parsed = analyze_sessions.normalize_timestamp(raw)
        if parsed is not None:
            return parsed
    return None


def _copilot_write_names_path(tool: str, arguments: object) -> bool:
    """Whether a write-family call names a file path it is about to change.

    ``tool`` is the already-normalised (stripped, lowercased) tool name.
    ``create``/``edit`` carry an argument object with a ``path``.
    ``apply_patch`` carries a bare patch body (observed, not assumed: every
    real record's argument is a string starting ``*** Begin Patch``), and its
    paths come from ``guard_rails``' one patch-header reader -- reused rather
    than re-spelled, so a blank header is judged the same way there and here.

    Any path counts, deliberately: this mirrors ``worker_run_metrics``' pi rows,
    which measure the first write anywhere (``_pi_session_info`` passes
    ``repo="/"``) because a worker edits a sibling worktree or a grill artifact
    outside its launch cwd. Filtering Copilot to its own git root here would
    make the two harnesses' medians incomparable in the one direction that
    matters -- Copilot workers also write their spec file first.
    """
    if tool == "apply_patch":
        return isinstance(arguments, str) and bool(
            guard_rails._patch_paths(arguments, "")
        )
    if not isinstance(arguments, dict):
        return False
    path = arguments.get("path")
    return isinstance(path, str) and bool(path.strip())


def _copilot_unmeasured(token: str, *, unreadable: bool = False) -> CopilotFirstWrite:
    """An unmeasured result naming its one problem."""
    return CopilotFirstWrite(None, False, unreadable, (token,))


def copilot_first_write(session_id: str | None) -> CopilotFirstWrite:
    """Time from one Copilot session's start to its first file write.

    Reads ``~/.copilot/session-state/<session_id>/events.jsonl`` as raw bytes
    and splits on newline bytes only, so a live appender's unterminated tail is
    ignored rather than read as a partial record -- the same rule
    :func:`copilot_session_aic` uses on the same file.

    The scan is deliberately strict, unlike that reader's spend floor: it stops
    at the first resolved write or the first anomaly *before* it, so a result
    names at most one problem, and a measurement only counts as ``complete``
    when nothing was in doubt. A damaged prefix could hide an earlier write or
    the start record, which would make a number a late upper bound dressed up
    as a comparable latency -- so the answer there is ``minutes=None`` with a
    named problem, never a number and never ``0``. Corruption *after* the first
    write is never read, so it cannot discard a sound reading.

    "Write" is a write-family tool call naming any path, matching this
    report's pi rows: ``_pi_session_info`` passes ``repo="/"`` so a pi worker's
    first write is the first one anywhere, worktree or grill artifact. Narrowing
    one harness to its own root would make the medians incomparable.
    """
    path = copilot_events_path(session_id)
    if path is None:
        return _copilot_unmeasured("missing", unreadable=True)

    start: datetime | None = None
    try:
        log = _open_copilot_events(path)
    except (FileNotFoundError, NotADirectoryError):
        return _copilot_unmeasured("missing", unreadable=True)
    except (OSError, ValueError):
        return _copilot_unmeasured("unreadable", unreadable=True)

    with log as events:
        try:
            for event in events:
                record = event.record
                if record is None:
                    return _copilot_unmeasured(f"{event.problem}@line:{event.line_no}")
                data = record.get("data")
                fields = data if isinstance(data, dict) else {}
                kind = record.get("type")
                if kind == "session.start":
                    if start is not None:
                        # A resumed session appends another start record; the
                        # first one is the session's real beginning.
                        continue
                    start = _copilot_start_ts(record, fields)
                    if start is None:
                        return _copilot_unmeasured("unparseable-start")
                    continue
                if kind != "tool.execution_start":
                    continue
                name = _copilot_event_field(record, fields, "toolName")
                if not isinstance(name, str) or not name.strip():
                    # Not classifiable: this record could have been the write.
                    return _copilot_unmeasured("unparseable-tool-name")
                tool = name.strip().lower()
                if tool not in _COPILOT_WRITE_TOOLS:
                    continue
                if not _copilot_write_names_path(
                    tool, _copilot_event_field(record, fields, "arguments")
                ):
                    return _copilot_unmeasured("unrecognised-write-args")
                if start is None:
                    return _copilot_unmeasured("no-start")
                raw_ts = record.get("timestamp")
                # Only a string is a timestamp surface here: ``normalize_timestamp``
                # reads an int/float as epoch milliseconds (a JSON ``false``
                # would come out as 1970) and raises on an out-of-range one.
                _, write_ts = (
                    analyze_sessions.normalize_timestamp(raw_ts)
                    if isinstance(raw_ts, str)
                    else ("", None)
                )
                if write_ts is None:
                    return _copilot_unmeasured("write-timestamp-unparseable")
                if write_ts < start:
                    return _copilot_unmeasured("write-before-start")
                return CopilotFirstWrite(
                    (write_ts - start).total_seconds() / 60.0, True, False, ()
                )
        except OSError:
            return _copilot_unmeasured("unreadable", unreadable=True)

    if start is None:
        return _copilot_unmeasured("no-start")
    # Readable, started, and no write yet: a real answer, not a missing one.
    return CopilotFirstWrite(None, True, False, ())


def _copilot_handoff_line(path: Path) -> str | None:
    """The worker's last handoff line from its Copilot event log; else None.

    ``assistant.message`` records only: a ``user.message`` (the worker's own
    prompt, which carries a real-looking line), tool-call arguments, session
    records and thinking text all carry the marker's shape and must never be
    read as a handoff. A line the shared reader cannot turn into an object
    (invalid UTF-8, malformed JSON, non-object) is ignored; an I/O failure
    returns None rather than an earlier, complete-looking line.
    """
    found: str | None = None
    try:
        with _open_copilot_events(path) as events:
            for event in events:
                record = event.record
                if record is None:
                    continue
                if record.get("type") != "assistant.message":
                    continue
                data = record.get("data")
                if not isinstance(data, dict):
                    continue
                text = data.get("content")
                if not isinstance(text, str):
                    continue
                line = _last_handoff_line(text)
                if line is not None:
                    found = line
    except OSError:
        return None
    return found


def _copilot_record_events_file(
    record: dict[str, object] | None,
    expected_session: str | None = None,
) -> Path | None:
    """The Copilot event log a ledger ``record`` names; else None.

    When the live session is known, it must match the launch record exactly.
    Legacy records without a harness can still be resolved for `handoff`;
    `answer` always supplies the live session id before using this route.
    """
    if record is None:
        return None
    harness = record.get("worker_harness")
    if harness not in (None, "", "copilot"):
        return None
    session = record.get("worker_session")
    if expected_session is not None and session != expected_session:
        return None
    return copilot_events_file(session if isinstance(session, str) else None)


def _agy_probe_path(path: Path, *, agent: str, label: str) -> bool:
    """True when ``path`` is a readable regular file; False only when absent.

    Everything else refuses: a lookup error, a dangling symlink and a
    non-regular file all mean the record tree is broken, not that nothing has
    been written yet. ``exists()``/``lexists()`` cannot tell those apart.
    """
    try:
        info = os.stat(path)
    except ValueError as exc:
        raise RefusedError(
            f"agy worker {agent!r}: {label} path {path!r} cannot be used: {exc}"
        ) from exc
    except FileNotFoundError:
        try:
            os.lstat(path)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise RefusedError(
                f"agy worker {agent!r}: cannot look up {label} at {path}: {exc}"
            ) from exc
        raise RefusedError(
            f"agy worker {agent!r}: {label} at {path} is a dangling symlink"
        )
    except OSError as exc:
        raise RefusedError(
            f"agy worker {agent!r}: cannot look up {label} at {path}: {exc}"
        ) from exc
    if not stat.S_ISREG(info.st_mode):
        raise RefusedError(
            f"agy worker {agent!r}: {label} at {path} is not a regular file"
        )
    return True


def _agy_handoff_transcript(
    live_agent: dict[str, object] | None,
    record: dict[str, object] | None,
    *,
    agent: str,
) -> Path | None:
    """The transcript an agy worker's handoff line may be in; else None.

    A live agy worker's own ``agent_session`` decides; only when live metadata
    names no harness at all does the launch ledger's newest row (and its
    ``worker_harness``) decide. A live agy worker never falls back to the
    ledger, whose newest row can be a previous launch on a reused pane.
    """
    live_session = (live_agent or {}).get("agent_session")
    if _live_worker_harness(live_agent) is not None:
        ident, recognised = _agy_session_ident(live_session)
        if not recognised:
            raise RefusedError(
                f"agy worker {agent!r}: herdr's agent_session has an unrecognised shape"
            )
    else:
        ident, recognised = _agy_session_ident((record or {}).get("worker_session"))
        if not recognised:
            raise RefusedError(
                f"agy worker {agent!r}: the launch log's worker_session has an "
                "unrecognised shape"
            )
    if ident is None:
        return None

    path = Path(ident)
    if path.suffix == ".jsonl":
        if path.name == AGY_TRANSCRIPT_NAMES[1]:
            full = path.with_name(AGY_TRANSCRIPT_NAMES[0])
            if _agy_probe_path(full, agent=agent, label="transcript"):
                return full
        if _agy_probe_path(path, agent=agent, label="transcript"):
            return path
        return None

    conv_id = _agy_conversation_id(ident)
    if conv_id is None:
        raise RefusedError(
            f"agy worker {agent!r}: session ident {ident!r} names no agy conversation"
        )
    log_dir = agy_brain_dir() / conv_id / AGY_LOG_DIRNAME / "logs"
    for name in AGY_TRANSCRIPT_NAMES:
        candidate = log_dir / name
        if _agy_probe_path(candidate, agent=agent, label="transcript"):
            return candidate
    return None


def _agy_handoff_line(path: Path, *, agent: str) -> str | None:
    """The worker's last handoff line from its agy transcript; else None.

    Only ``PLANNER_RESPONSE`` ``content`` is read. Tool output (``GENERIC``),
    the worker's own prompt (``USER_INPUT``), thinking text and tool-call
    arguments all carry the marker's shape -- on real transcripts the tool
    output alone holds the template line 532 times -- so reading them would
    report a placeholder instead of the handoff.
    """
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise RefusedError(
            f"agy worker {agent!r}: cannot read transcript {path}: {exc}"
        ) from exc
    if not data:
        return None
    if not data.endswith(b"\n"):
        raise RefusedError(
            f"agy worker {agent!r}: transcript {path} does not end with a "
            "newline, so its newest record is incomplete"
        )
    try:
        records = _jsonl_records(data, anchor=0, path=path, label="agy transcript")
    except RefusedError as exc:
        # The shared reader's message names the file, not the worker; every
        # `handoff` refusal names the agent it was asked about.
        raise RefusedError(f"agy worker {agent!r}: {exc}") from exc
    except (ValueError, RecursionError) as exc:
        raise RefusedError(
            f"agy worker {agent!r}: transcript {path} has a line that cannot "
            f"be decoded: {exc}"
        ) from exc

    found: str | None = None
    truncated_after_found = False
    for _, record in records:
        kind = record.get("type")
        if not isinstance(kind, str) or kind not in AGY_TRANSCRIPT_TYPES:
            raise RefusedError(
                f"agy worker {agent!r}: transcript {path} has an unrecognised "
                f"record type {kind!r}"
            )
        source = record.get("source")
        if source is not None and not isinstance(source, str):
            raise RefusedError(
                f"agy worker {agent!r}: transcript {path} has a non-string "
                f"'source' in a {kind} record"
            )
        truncated = record.get("truncated_fields")
        if truncated is not None and not (
            isinstance(truncated, list)
            and all(isinstance(field, str) for field in truncated)
        ):
            raise RefusedError(
                f"agy worker {agent!r}: transcript {path} has malformed "
                "'truncated_fields'"
            )
        if kind != "PLANNER_RESPONSE":
            continue
        content = record.get("content")
        if content is not None and not isinstance(content, str):
            raise RefusedError(
                f"agy worker {agent!r}: transcript {path} has a non-string "
                "'content' in a PLANNER_RESPONSE"
            )
        if source is not None and source not in AGY_PLANNER_SOURCES:
            raise RefusedError(
                f"agy worker {agent!r}: transcript {path} has an unrecognised "
                f"PLANNER_RESPONSE source {source!r}"
            )
        if truncated is not None and "content" in truncated:
            truncated_after_found = True
            continue
        if isinstance(content, str):
            line = _last_handoff_line(content)
            if line is not None:
                found = line
                truncated_after_found = False
    if truncated_after_found:
        raise RefusedError(
            f"agy worker {agent!r}: transcript {path} has a PLANNER_RESPONSE "
            "whose content was truncated after the last handoff line"
        )
    return found


@dataclass(frozen=True)
class _CopilotAskUserCall:
    call_id: str
    message: str
    requested_schema: dict[str, object]
    report: str = ""


@dataclass(frozen=True)
class _CopilotChoice:
    index: int
    label: str
    value: str


class _CopilotEventError(ValueError):
    """Malformed Copilot question events."""


def _copilot_event_field(
    record: dict[str, object], data: dict[str, object], key: str
) -> object:
    return record.get(key, data.get(key))


def _copilot_tool_call_id(
    record: dict[str, object], data: dict[str, object]
) -> str | None:
    call_id = _copilot_event_field(record, data, "toolCallId")
    return call_id if isinstance(call_id, str) and call_id else None


def _copilot_ask_user_state(
    record: dict[str, object],
) -> tuple[str | None, bool] | None:
    """An ``ask_user`` call's id and whether this record opens it, else None.

    Reuses the same call-id reader as the question answerer, so a renamed call
    id cannot make the spend reader and the picker disagree about whether a
    question is still open.
    """
    kind = record.get("type")
    if kind not in ("tool.execution_start", "tool.execution_complete"):
        return None
    data = record.get("data")
    fields = data if isinstance(data, dict) else {}
    if kind == "tool.execution_start":
        name = _copilot_event_field(record, fields, "toolName")
        if not (isinstance(name, str) and name.strip().lower() == "ask_user"):
            return None
    call_id = _copilot_tool_call_id(record, fields)
    if call_id is None:
        # The question reader rejects an id-less start as malformed; treating
        # it as an open question here would call that activity measured spend.
        return None
    return call_id, kind == "tool.execution_start"


def _copilot_ask_user_records(
    path: Path,
) -> tuple[dict[str, _CopilotAskUserCall], dict[str, dict[str, object]]]:
    """Every open ``ask_user`` call, and each completed one's completion record.

    A line the shared reader cannot turn into a JSON object raises
    :class:`_CopilotEventError` here instead of being skipped (as
    :func:`copilot_turn_error` and :func:`_copilot_handoff_line` do) or named as
    a problem in a fail-closed result (as :func:`copilot_session_aic` and
    :func:`copilot_first_write` do), because guessing past it would cancel the
    wrong question. An I/O failure propagates to the caller.
    """
    open_questions: dict[str, _CopilotAskUserCall] = {}
    completions: dict[str, dict[str, object]] = {}
    report: list[str] = []
    with _open_copilot_events(path) as events:
        for event in events:
            record = event.record
            if record is None:
                message = _COPILOT_EVENT_PROBLEM_MESSAGES[event.problem]
                raise _CopilotEventError(message) from event.cause
            data = record.get("data")
            data = data if isinstance(data, dict) else {}
            event_type = record.get("type")
            if str(event_type).startswith(COPILOT_TURN_BOUNDARY_EVENT):
                report.clear()
            elif event_type == "assistant.message":
                content = data.get("content")
                if isinstance(content, str) and content:
                    report.append(content)
            elif event_type == "tool.execution_start":
                tool_name = _copilot_event_field(record, data, "toolName")
                if tool_name != "ask_user":
                    continue
                call_id = _copilot_tool_call_id(record, data)
                if call_id is None:
                    raise _CopilotEventError("ask_user start has no toolCallId")
                arguments = _copilot_event_field(record, data, "arguments")
                if not isinstance(arguments, dict):
                    raise _CopilotEventError("ask_user start has malformed arguments")
                message = arguments.get("message")
                schema = arguments.get("requestedSchema")
                if not isinstance(message, str) or not isinstance(schema, dict):
                    raise _CopilotEventError("ask_user start has malformed schema")
                open_questions.pop(call_id, None)
                open_questions[call_id] = _CopilotAskUserCall(
                    call_id, message, schema, "\n".join(report)
                )
                completions.pop(call_id, None)
            elif event_type == "tool.execution_complete":
                call_id = _copilot_tool_call_id(record, data)
                if call_id is None:
                    if open_questions:
                        raise _CopilotEventError(
                            "ask_user completion has no toolCallId"
                        )
                    continue
                open_questions.pop(call_id, None)
                completions[call_id] = record
    return open_questions, completions


def _open_copilot_ask_user(path: Path) -> _CopilotAskUserCall | None:
    open_questions, _ = _copilot_ask_user_records(path)
    return next(reversed(open_questions.values()), None)


def _copilot_completion(path: Path, call_id: str) -> bool:
    _, completions = _copilot_ask_user_records(path)
    return call_id in completions


def _copilot_cancelled(path: Path, call_id: str) -> bool:
    """Whether ``call_id`` completed by cancellation, not by an answer.

    Read from the completion record Copilot writes: ``elicitation_action``
    ``cancel`` (current schema form), ``outcome`` ``dismissed`` (the older
    choice form) or a failed call. Anything else counts as answered, so
    the foreman never prompts over a person's choice.
    """
    record = _copilot_ask_user_records(path)[1].get(call_id)
    if record is None:
        return False
    data = record.get("data")
    data = data if isinstance(data, dict) else {}
    telemetry = _copilot_event_field(record, data, "toolTelemetry")
    properties = telemetry.get("properties") if isinstance(telemetry, dict) else None
    properties = properties if isinstance(properties, dict) else {}
    return (
        properties.get("elicitation_action") == "cancel"
        or properties.get("outcome") == "dismissed"
        or _copilot_event_field(record, data, "success") is False
    )


def _copilot_choice_options(
    requested_schema: dict[str, object],
) -> list[_CopilotChoice]:
    # Some Copilot models (mai-code-2-flash) omit the top-level "type"; a schema
    # with "properties" is still an object. An explicit other type is refused.
    if requested_schema.get("type", "object") != "object":
        return []
    properties = requested_schema.get("properties")
    if not isinstance(properties, dict) or len(properties) != 1:
        return []
    field = next(iter(properties.values()))
    if not isinstance(field, dict):
        return []
    choices: list[tuple[str, str]] = []
    if field.get("type") == "boolean":
        # Copilot's picker offers a boolean field as Yes, then No.
        choices = [("Yes", "true"), ("No", "false")]
    elif field.get("type") != "string":
        return []
    elif "oneOf" in field:
        one_of = field.get("oneOf")
        if not isinstance(one_of, list) or not one_of:
            return []
        for option in one_of:
            if not isinstance(option, dict):
                return []
            value = option.get("const")
            label = option.get("title", value)
            if (
                not isinstance(value, str)
                or not value.strip()
                or not isinstance(label, str)
                or not label.strip()
            ):
                return []
            choices.append((label, value))
        if len({value for _, value in choices}) != len(choices):
            return []
    else:
        enum = field.get("enum")
        if (
            "enumNames" in field
            or not isinstance(enum, list)
            or not enum
            or not all(isinstance(value, str) and value.strip() for value in enum)
            or len(set(enum)) != len(enum)
        ):
            return []
        choices = [(value, value) for value in enum]
    if not choices:
        return []
    return [
        _CopilotChoice(index, label, value)
        for index, (label, value) in enumerate(choices, 1)
    ]


def _iter_session_messages(
    path: Path, *, strict: bool = False
) -> Iterator[dict[str, object]]:
    """Yield each pi session message body from its terminated records.

    A terminated line that is blank, non-UTF-8, non-JSON or not an object
    raises RefusedError instead of deciding from the rest of the log; a
    trailing fragment without a newline is a write in progress and is left out.
    Records that parse but are not ``type: "message"`` are skipped.
    """
    try:
        data = path.read_bytes()
    except OSError as exc:
        if not strict:
            return
        raise RefusedError(f"could not read the pi session log: {exc}") from exc
    try:
        records = _jsonl_records(data, anchor=0, path=path, label="pi session")
    except (ValueError, RecursionError) as exc:
        raise RefusedError(
            f"pi session file {path} has a line that cannot be decoded: {exc}"
        ) from exc
    for _, record in records:
        if record.get("type") != "message":
            continue
        body = record.get("message")
        if not isinstance(body, dict):
            raise RefusedError(f"pi session file {path} has a non-object message")
        yield body


def _last_handoff_line(text: str) -> str | None:
    """The last line of ``text`` that starts with the handoff prefix."""
    found: str | None = None
    for line in text.splitlines():
        if line.rstrip().startswith(HANDOFF_LINE_PREFIX):
            found = line.rstrip()
    return found


def _session_handoff_line(path: Path) -> str | None:
    """The worker's last handoff line from its pi session log; else None.

    Assistant ``text`` blocks only. The worker's own prompt (system/user
    messages), a ``compaction`` record echoing it, thinking blocks and tool-call
    arguments all carry the literal template line and must never be read as a
    handoff.
    """
    found: str | None = None
    for body in _iter_session_messages(path):
        if body.get("role") != "assistant":
            continue
        content = body.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = block.get("text")
            if isinstance(text, str):
                line = _last_handoff_line(text)
                if line is not None:
                    found = line
    return found


@dataclass(frozen=True)
class _PiQuestionCall:
    """An unanswered pi ``question`` tool call, read from the session log."""

    call_id: str
    questions: object  # the call's ``arguments.questions``, validated on use
    report: str = ""  # assistant text since the last user message, before the call


def _open_pi_question(path: Path, *, strict: bool = False) -> _PiQuestionCall | None:
    """The question call the worker's picker shows now, if any.

    That is the first unfinished call in the session's last assistant
    message, when it is a ``question`` call. The last assistant message
    overall is authoritative: a later turn with no ``question`` call means
    the question is behind us. Any ``toolResult`` for a call anywhere in the
    file finishes it -- a submitted answer, a cancel (``details.cancelled``)
    and an error alike.
    """
    last_assistant: dict[str, object] | None = None
    answered: set[str] = set()
    prior: list[str] = []
    texts: list[str] = []
    for body in _iter_session_messages(path, strict=strict):
        role = body.get("role")
        if role == "user":
            texts = []
        elif role == "assistant":
            last_assistant = body
            prior = list(texts)
            content = body.get("content")
            if isinstance(content, list):
                texts.extend(
                    block["text"]
                    for block in content
                    if isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                )
        elif role == "toolResult":
            call_id = body.get("toolCallId")
            if isinstance(call_id, str):
                answered.add(call_id)
    if last_assistant is None:
        return None
    content = last_assistant.get("content")
    if not isinstance(content, list):
        return None
    parts = [*prior]
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            if isinstance(block.get("text"), str):
                parts.append(block["text"])
            continue
        if not isinstance(block, dict) or block.get("type") != "toolCall":
            continue
        if not isinstance(block.get("id"), str):
            raise RefusedError("pi toolCall block has a non-string id")
        if block["id"] in answered:
            continue
        # pi runs one message's calls in order: a question behind an earlier
        # unfinished call (a bash permission prompt, say) is not on screen yet.
        if block.get("name") != "question":
            return None
        arguments = block.get("arguments")
        questions = arguments.get("questions") if isinstance(arguments, dict) else None
        return _PiQuestionCall(block["id"], questions, "\n".join(parts))
    return None


def _pi_tool_result(path: Path, call_id: str) -> dict[str, object] | None:
    """The ``toolResult`` message for ``call_id`` in a pi session log, if any."""
    found: dict[str, object] | None = None
    for body in _iter_session_messages(path):
        if body.get("role") == "toolResult" and body.get("toolCallId") == call_id:
            found = body
    return found


def _result_details(result: dict[str, object] | None) -> dict[str, object]:
    details = result.get("details") if result is not None else None
    return details if isinstance(details, dict) else {}


# ── foreman `answer` ────────────────────────────────────────────────────────

ANSWER_TEXT_MAX = 120
ANSWER_TEXT_PATTERN = re.compile(r"[!-~]+(?: [!-~]+)*")


def build_agent_get_argv(name: str) -> list[str]:
    """`herdr agent get` argv; the single-agent payload nests under result.agent."""
    return ["agent", "get", name]


def build_pane_send_keys_argv(pane: str, keys: list[str]) -> list[str]:
    """`herdr pane send-keys` argv, one key per trailing element."""
    return ["pane", "send-keys", pane, *keys]


def _agent_get_record(listing: dict[str, object]) -> dict[str, object] | None:
    result = listing.get("result")
    agent = result.get("agent") if isinstance(result, dict) else None
    return agent if isinstance(agent, dict) else None


def parse_agent_get(listing: dict[str, object]) -> dict[str, str] | None:
    """Status, pane, tab and pi session path out of a `herdr agent get` envelope.

    ``tab`` and ``session_path`` are additive: a missing or non-string value
    reads as ``""`` and never makes the parse fail, so `answer`'s status/pane
    checks are unchanged.
    """
    agent = _agent_get_record(listing)
    if agent is None:
        return None
    status = agent.get("agent_status")
    if not isinstance(status, str):
        return None
    pane = agent.get("pane_id")
    tab = agent.get("tab_id")
    return {
        "status": status,
        "pane": pane if isinstance(pane, str) else "",
        "tab": tab if isinstance(tab, str) else "",
        "session_path": _pi_session_path(agent.get("agent_session")) or "",
    }


def validate_answer_text(text: str) -> None:
    """Refuse --text outside the accepted contract (printable ASCII, single
    spaces, no leading/trailing space, at most 120 chars, not blank)."""
    if len(text) > ANSWER_TEXT_MAX:
        raise RefusedError(f"--text must be at most {ANSWER_TEXT_MAX} characters")
    if not ANSWER_TEXT_PATTERN.fullmatch(text):
        raise RefusedError(
            "--text must be printable ASCII with single spaces only, no leading "
            "or trailing space, and not blank"
        )


class OutcomeState(StrEnum):
    """States an ``answer``/``handoff``/``gate`` outcome JSON can carry.

    One state per different next step for the foreman. ``after-input`` and
    ``unconfirmed`` share the same next action (inspect the pane and session
    log before sending anything more) but differ in what is known:
    ``after-input`` had input go out (``esc``, or a prompt whose send was
    attempted) and the worker is not confirmed in the expected state, while
    ``unconfirmed`` handed the decision itself off (channel or submitted) and
    it may already have taken effect, so resending risks double-answering.
    """

    ANSWERED = "answered"
    WORKER_NOT_ASKING = "worker-not-asking"
    WHOLE_DECISION_NEEDED = "whole-decision-needed"
    ANSWER_REJECTED = "answer-rejected"
    WRONG_WORKER = "wrong-worker"
    RECORD_UNREADABLE = "record-unreadable"
    CHANNEL_UNWRITABLE = "channel-unwritable"
    HERDR_REFUSED = "herdr-refused"
    AFTER_INPUT = "after-input"
    ANSWERED_ELSEWHERE = "answered-elsewhere"
    UNCONFIRMED = "unconfirmed"
    LINE_FOUND = "line-found"
    STALE_LINE = "stale-line"
    NO_LINE = "no-line"
    GRANTED = "granted"
    FROZEN_FILES = "frozen-files"
    GATE_OPEN = "gate-open"
    AGY_NO_PICKER = "agy-no-picker"


class AnswerOutcome(Exception):
    """A needs_manual / submitted_unconfirmed outcome, carrying its exit code."""

    def __init__(
        self,
        code: int,
        state: OutcomeState,
        result: str,
        input_sent: str,
        reason: str,
        *,
        extra: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(reason)
        self.code = code
        self.state = state
        self.result = result
        self.input_sent = input_sent
        self.reason = reason
        self.extra = dict(extra or {})


def _answer_outcome(
    code: int,
    state: OutcomeState,
    result: str,
    input_sent: str,
    reason: str,
    *,
    extra: Mapping[str, object] | None = None,
) -> NoReturn:
    raise AnswerOutcome(code, state, result, input_sent, reason, extra=extra)


@contextlib.contextmanager
def _outcome_exits() -> Iterator[None]:
    """Print a command's one typed outcome or refusal, then exit with its code."""
    try:
        yield
    except AnswerOutcome as oc:
        payload: dict[str, object] = {
            "state": oc.state,
            "result": oc.result,
            "input_sent": oc.input_sent,
            "reason": oc.reason,
        }
        print(json.dumps(payload | oc.extra))
        raise failure_contract.DeclaredResult(oc.code) from oc
    except RefusedError as exc:
        print(
            failure_contract.redact_markers(
                f"[herdr_queue_runner] {exc}", "herdr_queue_runner"
            ),
            file=sys.stderr,
        )
        raise failure_contract.DeclaredResult(2) from exc


def _poll_until(
    predicate: Callable[[], bool], timeout_s: float, poll_interval: float = 0.2
) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(poll_interval)
    return predicate()


def _send(argv: list[str], input_sent: str) -> None:
    """Run a mutation; a herdr failure after input was sent is exit 4, never 2."""
    try:
        herdr(argv)
    except RefusedError as exc:
        if input_sent != "none":
            raise AnswerOutcome(
                4, OutcomeState.AFTER_INPUT, "needs_manual", input_sent, str(exc)
            ) from exc
        raise


def _cancel_then_prompt(
    agent: str,
    pane: str,
    *,
    harness: str,
    log_name: str,
    read_errors: tuple[type[Exception], ...],
    question_open: Callable[[], bool],
    completed: Callable[[], bool],
    cancelled: Callable[[], bool],
    live_info: Callable[[], dict[str, str] | None],
    receipt_kind: str,
    receipt_log: Path,
    prompt: str,
    settle_s: float,
) -> NoReturn:
    """Cancel an open question with esc, then send the decision as a prompt.

    The path for an answer that cannot reach the question tool as data: every
    Copilot ``ask_user`` call, and a pi question whose answer channel went
    untaken. The worker's own log confirms each step before the next input,
    and finally that the prompt arrived.
    """
    try:
        still_open = question_open()
    except read_errors as exc:
        _answer_outcome(
            3,
            OutcomeState.RECORD_UNREADABLE,
            "needs_manual",
            "none",
            f"could not read {log_name}: {exc}",
        )
    if not still_open:
        _answer_outcome(
            3,
            OutcomeState.WORKER_NOT_ASKING,
            "needs_manual",
            "none",
            f"{harness} question changed before cancellation",
        )
    try:
        info = live_info()
    except RefusedError as exc:
        _answer_outcome(3, OutcomeState.HERDR_REFUSED, "needs_manual", "none", str(exc))
    if info is None or info["status"] != "blocked":
        _answer_outcome(
            3,
            OutcomeState.WORKER_NOT_ASKING,
            "needs_manual",
            "none",
            f"{harness} worker identity or blocked state changed before cancellation",
        )

    input_sent = "none"
    _send(build_pane_send_keys_argv(pane, ["esc"]), input_sent)
    input_sent = "navigation"
    try:
        done = _poll_until(completed, settle_s)
        was_cancelled = done and cancelled()
    except read_errors as exc:
        _answer_outcome(
            4,
            OutcomeState.AFTER_INPUT,
            "needs_manual",
            input_sent,
            f"could not read {log_name}: {exc}",
        )
    if not done:
        _answer_outcome(
            4,
            OutcomeState.AFTER_INPUT,
            "needs_manual",
            input_sent,
            f"{harness} did not complete the pending question",
        )
    if not was_cancelled:
        _answer_outcome(
            5,
            OutcomeState.ANSWERED_ELSEWHERE,
            "answered_elsewhere",
            input_sent,
            f"the {harness} question was answered, not cancelled; no prompt sent",
        )

    try:
        ready = _poll_until(
            lambda: (now := live_info()) is not None and now["status"] != "blocked",
            settle_s,
        )
    except RefusedError as exc:
        _answer_outcome(
            4, OutcomeState.AFTER_INPUT, "needs_manual", input_sent, str(exc)
        )
    except read_errors as exc:
        _answer_outcome(
            4,
            OutcomeState.AFTER_INPUT,
            "needs_manual",
            input_sent,
            f"could not read {log_name}: {exc}",
        )
    if not ready:
        _answer_outcome(
            4,
            OutcomeState.AFTER_INPUT,
            "needs_manual",
            input_sent,
            f"{harness} worker remained blocked after cancellation",
        )
    try:
        final_info = live_info()
    except RefusedError as exc:
        _answer_outcome(
            4, OutcomeState.AFTER_INPUT, "needs_manual", input_sent, str(exc)
        )
    if final_info is None or final_info["status"] == "blocked":
        _answer_outcome(
            4,
            OutcomeState.AFTER_INPUT,
            "needs_manual",
            input_sent,
            f"{harness} worker state changed before the follow-up prompt",
        )
    try:
        baseline = PromptReceiptBaseline(
            kind=receipt_kind, files=(_prompt_receipt_file_baseline(receipt_log),)
        )
    except RefusedError as exc:
        _answer_outcome(
            4, OutcomeState.AFTER_INPUT, "needs_manual", input_sent, str(exc)
        )
    _send(["agent", "prompt", agent, prompt], input_sent)
    try:
        confirm_session_prompt_receipt(
            kind=receipt_kind,
            tab=pane,
            prompt=prompt,
            baseline=baseline,
            timeout_s=ANSWER_PROMPT_RECEIPT_TIMEOUT_S,
        )
    except RefusedError as exc:
        _answer_outcome(
            5, OutcomeState.UNCONFIRMED, "submitted_unconfirmed", "submitted", str(exc)
        )
    _answer_outcome(
        0,
        OutcomeState.ANSWERED,
        "ok",
        "submitted",
        f"decision prompt recorded in {log_name}",
    )


def _copilot_answer_text(
    args: argparse.Namespace, question: _CopilotAskUserCall
) -> str:
    if args.other:
        return args.text
    options = _copilot_choice_options(question.requested_schema)
    if not options:
        _answer_outcome(
            3,
            OutcomeState.WHOLE_DECISION_NEEDED,
            "needs_manual",
            "none",
            "Copilot ask_user schema has no supported choice list; answer it "
            'with --other --text "<decision>"',
        )
    if args.option is not None:
        matches = [
            option for option in options if args.option in (option.label, option.value)
        ]
        if len(matches) != 1:
            _answer_outcome(
                3,
                OutcomeState.ANSWER_REJECTED,
                "needs_manual",
                "none",
                "answer did not match exactly one schema option",
                extra={"options": [option.label for option in options]},
            )
        selected = matches[0]
    else:
        selected = next(
            (option for option in options if option.index == args.index), None
        )
    if selected is None:
        _answer_outcome(
            3,
            OutcomeState.ANSWER_REJECTED,
            "needs_manual",
            "none",
            f"--index {args.index} is out of range for the Copilot schema",
            extra={"options": [option.label for option in options]},
        )
    answer = selected.label
    if selected.value != selected.label:
        answer += f" (schema value: {selected.value})"
    return f"{question.message}\nAnswer: {answer}"


def _copilot_live_info(agent: str, pane: str, session_id: str) -> dict[str, str] | None:
    listing = herdr(build_agent_get_argv(agent))
    info = parse_agent_get(listing)
    live_agent = _agent_get_record(listing)
    if (
        info is None
        or info["status"] not in ("blocked", "working", "idle", "done")
        or info["pane"] != pane
        or live_agent is None
        or not _is_copilot_agent(live_agent)
        or _worker_session_id(live_agent.get("agent_session"), harness="copilot")
        != session_id
        or _copilot_record_events_file(_ledger_record(pane), session_id) is None
    ):
        return None
    return info


def _answer_copilot_question(
    agent: str,
    pane: str,
    path: Path,
    session_id: str,
    question: _CopilotAskUserCall,
    prompt: str,
    settle_s: float,
) -> NoReturn:
    def question_open() -> bool:
        current = _open_copilot_ask_user(path)
        return current is not None and current.call_id == question.call_id

    _cancel_then_prompt(
        agent,
        pane,
        harness="Copilot",
        log_name="Copilot events.jsonl",
        read_errors=(OSError, _CopilotEventError),
        question_open=question_open,
        completed=lambda: _copilot_completion(path, question.call_id),
        cancelled=lambda: _copilot_cancelled(path, question.call_id),
        live_info=lambda: _copilot_live_info(agent, pane, session_id),
        receipt_kind="copilot",
        receipt_log=path,
        prompt=prompt,
        settle_s=settle_s,
    )


# ── pi: the question tool's answer channel ──────────────────────────────────
#
# pi's question tool (pi/extensions/question-tool.ts) takes the foreman's
# decision as a file, so `answer` never reads the picker back off the screen:
# one directory per session, one ``<toolCallId>.json`` per call, renamed to
# ``.taken`` when the tool accepts it or replaced by ``.rejected`` (holding
# the reason) when it refuses it. The session log's ``toolResult`` confirms
# the answer. A file nobody takes within --channel-timeout-s (a worker on an
# older extension, a non-TUI session) is withdrawn and the esc-then-prompt
# path above carries the decision instead.

ANSWER_CHANNEL_TIMEOUT_S = 10.0
# The free-text entry question-tool.ts appends to every option list.
PI_OTHER_LABEL = "Something else (type it)"
# A fragment shorter than this never matches by containment.
MIN_PARTIAL_ANSWER = 3


def answer_channel_dir(session_file: Path | str) -> Path:
    """The answer directory pi's question tool watches for one session file.

    Keyed by the first 16 hex digits of sha256 over the session file path as
    pi reports it. question-tool.ts computes the same, and both test suites
    pin it to one literal example.
    """
    return agent_toolkit_paths.path_for("question-answers") / _short_hash(
        str(session_file)
    )


def _is_word_char(ch: str | None) -> bool:
    return ch is not None and ch.isalnum()


def _contains_as_word(haystack: str, needle: str) -> bool:
    """True when ``needle`` appears in ``haystack`` bounded by non-alphanumerics."""
    start = 0
    while True:
        at = haystack.find(needle, start)
        if at == -1:
            return False
        end = at + len(needle)
        before = haystack[at - 1] if at > 0 else None
        after = haystack[end] if end < len(haystack) else None
        if not _is_word_char(before) and not _is_word_char(after):
            return True
        start = at + 1


def match_label(answer: str, labels: list[str]) -> int | None:
    """The 0-based index of the one listed label ``answer`` names, else None.

    Case-insensitive exact match first, then a whole-word fragment, then a
    fragment ignoring whitespace. No match or more than one is None: this
    never guesses.
    """
    needle = answer.strip().lower()
    if not needle:
        return None
    lowered = [label.strip().lower() for label in labels]  # pi shows them trimmed
    exact = [i for i, label in enumerate(lowered) if label == needle]
    if len(exact) == 1:
        return exact[0]
    if len(needle) < MIN_PARTIAL_ANSWER:
        return None
    partial = [i for i, label in enumerate(lowered) if _contains_as_word(label, needle)]
    if len(partial) == 1:
        return partial[0]
    squeezed = re.sub(r"\s+", "", needle)
    loose = [
        i for i, label in enumerate(lowered) if squeezed in re.sub(r"\s+", "", label)
    ]
    if len(loose) == 1:
        return loose[0]
    return None


def _pi_question_specs(call: _PiQuestionCall) -> list[tuple[str, list[str]]]:
    """Each question's text and option labels; exit 3 on a call it cannot read."""
    specs: list[tuple[str, list[str]]] = []
    questions = call.questions
    if isinstance(questions, list) and questions:
        for spec in questions:
            options = spec.get("options") if isinstance(spec, dict) else None
            text = spec.get("question") if isinstance(spec, dict) else None
            labels = (
                [o.get("label") for o in options if isinstance(o, dict)]
                if isinstance(options, list)
                else []
            )
            if (
                not isinstance(text, str)
                or not labels
                or not all(isinstance(label, str) for label in labels)
                or len(labels) != len(options)
            ):
                break
            specs.append((text, labels))
        else:
            return specs
    _answer_outcome(
        3,
        OutcomeState.RECORD_UNREADABLE,
        "needs_manual",
        "none",
        "the open question call has no readable options",
    )


def _pi_decision(
    args: argparse.Namespace, specs: list[tuple[str, list[str]]]
) -> tuple[list[dict[str, object]] | None, str]:
    """The answer-file entries (None when only a prompt can carry it) and the
    prompt text the fallback sends."""
    if len(specs) > 1:
        if args.other:
            return None, args.text
        _answer_outcome(
            3,
            OutcomeState.WHOLE_DECISION_NEEDED,
            "needs_manual",
            "none",
            f"the question call asks {len(specs)} questions; state the whole "
            'decision with --other --text "<decision>"',
        )
    question, labels = specs[0]
    if args.other:
        return [{"selected": [], "custom": args.text}], args.text
    if args.option is not None:
        if args.option.strip().casefold() == PI_OTHER_LABEL.casefold():
            _answer_outcome(
                3,
                OutcomeState.ANSWER_REJECTED,
                "needs_manual",
                "none",
                "select the free-text escape via --other",
            )
        index = match_label(args.option, labels)
        if index is None:
            _answer_outcome(
                3,
                OutcomeState.ANSWER_REJECTED,
                "needs_manual",
                "none",
                f"--option {args.option!r} matched no listed option (or was ambiguous)",
                extra={"options": labels},
            )
    else:
        if args.index == len(labels) + 1:
            _answer_outcome(
                3,
                OutcomeState.ANSWER_REJECTED,
                "needs_manual",
                "none",
                "select the free-text escape via --other",
            )
        if not 1 <= args.index <= len(labels):
            _answer_outcome(
                3,
                OutcomeState.ANSWER_REJECTED,
                "needs_manual",
                "none",
                f"--index {args.index} is out of range",
                extra={"options": labels},
            )
        index = args.index - 1
    label = labels[index]
    return [{"selected": [label], "custom": None}], f"{question}\nAnswer: {label}"


def _answer_via_channel(
    session: Path,
    call: _PiQuestionCall,
    entries: list[dict[str, object]],
    *,
    channel_timeout_s: float,
    settle_s: float,
) -> None:
    """Hand the decision to the question tool; return only if it went untaken.

    Every other outcome exits: answered through the channel (0), answered
    by someone else first (5), taken but not confirmed in the log (5), or
    rejected by the tool (3, with its reason).
    """
    directory = answer_channel_dir(session)
    answer_file = directory / f"{call.call_id}.json"
    taken = directory / f"{call.call_id}.taken"
    rejected = directory / f"{call.call_id}.rejected"

    def settle() -> str | None:
        result = _pi_tool_result(session, call.call_id)
        if result is not None:
            if _result_details(result).get("answeredBy") == "foreman":
                _answer_outcome(
                    0,
                    OutcomeState.ANSWERED,
                    "ok",
                    "channel",
                    "answered through the question tool",
                )
            _answer_outcome(
                5,
                OutcomeState.ANSWERED_ELSEWHERE,
                "answered_elsewhere",
                "none",
                "the question was answered before the foreman's answer was taken",
            )
        if rejected.exists():
            return "rejected"
        if taken.exists():
            return "taken"
        return None

    payload = {
        "version": 1,
        "toolCallId": call.call_id,
        "answeredBy": "foreman",
        "answers": entries,
    }
    try:
        try:
            # Atomic, so the question tool never reads half a file.
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            for stale in (taken, rejected):  # left by a killed earlier run
                stale.unlink(missing_ok=True)
            cli_common.atomic_write_text(answer_file, json.dumps(payload), mode=0o600)
        except OSError as exc:
            _answer_outcome(
                3,
                OutcomeState.CHANNEL_UNWRITABLE,
                "needs_manual",
                "none",
                f"could not write the answer file: {exc}",
            )
        state: str | None = None

        def look() -> bool:
            nonlocal state
            state = settle()
            return state is not None

        if not _poll_until(look, channel_timeout_s):
            try:
                answer_file.unlink()
            except FileNotFoundError:
                # Taken or rejected between the last look and the withdrawal,
                # or removed by someone else: then nobody took it.
                state = settle()
                if state is None:
                    return
            except OSError as exc:
                _answer_outcome(
                    5,
                    OutcomeState.UNCONFIRMED,
                    "submitted_unconfirmed",
                    "channel",
                    f"could not withdraw the untaken answer file: {exc}",
                )
            else:
                return
        if state == "rejected":
            try:
                reason = rejected.read_text(encoding="utf-8").strip()
            except OSError as exc:
                reason = f"(reason unreadable: {exc})"
            _answer_outcome(
                3,
                OutcomeState.ANSWER_REJECTED,
                "needs_manual",
                "none",
                f"the question tool rejected the answer: {reason}",
            )
        # Taken: the tool result follows as soon as pi logs it.
        _poll_until(
            lambda: _pi_tool_result(session, call.call_id) is not None, settle_s
        )
        settle()
        _answer_outcome(
            5,
            OutcomeState.UNCONFIRMED,
            "submitted_unconfirmed",
            "channel",
            "the question tool took the answer, but its result is not in the session log",
        )
    finally:
        # Best effort: a failed cleanup must not hide the outcome above.
        with contextlib.suppress(OSError):
            for leftover in (answer_file, taken, rejected):
                leftover.unlink(missing_ok=True)
            directory.rmdir()


def _pi_live_info(agent: str, pane: str, session: Path) -> dict[str, str] | None:
    listing = herdr(build_agent_get_argv(agent))
    info = parse_agent_get(listing)
    if (
        info is None
        or info["status"] not in ("blocked", "working", "idle", "done")
        or _live_worker_harness(_agent_get_record(listing)) != "pi"
        or info["pane"] != pane
        or _newest_pi_session_file(info, _ledger_record(pane)) != session
    ):
        return None
    return info


def _answer_pi_question(
    args: argparse.Namespace, agent: str, pane: str, info: dict[str, str]
) -> NoReturn:
    session = _newest_pi_session_file(info, _ledger_record(pane))
    if session is None:
        _answer_outcome(
            3,
            OutcomeState.RECORD_UNREADABLE,
            "needs_manual",
            "none",
            "no pi session log for this worker",
        )
    try:
        call = _open_pi_question(session)
    except RefusedError as exc:
        _answer_outcome(
            3,
            OutcomeState.RECORD_UNREADABLE,
            "needs_manual",
            "none",
            f"could not read the pi session log: {exc}",
        )
    if call is None:
        _answer_outcome(
            3,
            OutcomeState.WORKER_NOT_ASKING,
            "needs_manual",
            "none",
            "no open question call in the worker's session",
        )
    if not _single_path_component(call.call_id):
        # The id names the answer file; one with a separator would escape it.
        _answer_outcome(
            3,
            OutcomeState.RECORD_UNREADABLE,
            "needs_manual",
            "none",
            f"question call id {call.call_id!r} is unsafe",
        )
    entries, prompt = _pi_decision(args, _pi_question_specs(call))
    if entries is not None:
        _answer_via_channel(
            session,
            call,
            entries,
            channel_timeout_s=args.channel_timeout_s,
            settle_s=args.settle_s,
        )

    def question_open() -> bool:
        current = _open_pi_question(session)
        return current is not None and current.call_id == call.call_id

    _cancel_then_prompt(
        agent,
        pane,
        harness="pi",
        log_name="the pi session log",
        read_errors=(OSError,),
        question_open=question_open,
        completed=lambda: _pi_tool_result(session, call.call_id) is not None,
        cancelled=lambda: (
            _result_details(_pi_tool_result(session, call.call_id)).get("cancelled")
            is True
        ),
        live_info=lambda: _pi_live_info(agent, pane, session),
        receipt_kind="pi",
        receipt_log=session,
        prompt=prompt,
        settle_s=args.settle_s,
    )


def _run_answer(args: argparse.Namespace) -> None:
    require_herdr_env(os.environ)
    agent = args.agent
    pane = args.expect_pane

    if args.other:
        validate_answer_text(args.text)

    listing = herdr(build_agent_get_argv(agent))
    info = parse_agent_get(listing)
    live_agent = _agent_get_record(listing)
    if info is None:
        raise RefusedError(f"agent get for {agent!r} returned no recognizable status")
    if info["status"] != "blocked":
        _answer_outcome(
            3,
            OutcomeState.WORKER_NOT_ASKING,
            "needs_manual",
            "none",
            f"agent {agent!r} is {info['status']!r}, not blocked",
        )
    if info["pane"] != pane:
        _answer_outcome(
            3,
            OutcomeState.WRONG_WORKER,
            "needs_manual",
            "none",
            f"pane is {info['pane']!r}, expected {pane!r}",
        )

    record = _ledger_record(pane)
    live_copilot = live_agent is not None and _is_copilot_agent(live_agent)
    if live_copilot:
        session_id = (
            _worker_session_id(live_agent.get("agent_session"), harness="copilot")
            if live_agent is not None
            else None
        )
        events_file = _copilot_record_events_file(record, session_id)
        if not session_id or events_file is None:
            _answer_outcome(
                3,
                OutcomeState.RECORD_UNREADABLE,
                "needs_manual",
                "none",
                "live Copilot session does not match a launch record",
            )
        try:
            question = _open_copilot_ask_user(events_file)
        except (OSError, _CopilotEventError) as exc:
            _answer_outcome(
                3,
                OutcomeState.RECORD_UNREADABLE,
                "needs_manual",
                "none",
                f"could not read Copilot events.jsonl: {exc}",
            )
        if question is None:
            _answer_outcome(
                3,
                OutcomeState.WORKER_NOT_ASKING,
                "needs_manual",
                "none",
                "no open Copilot ask_user call",
            )
        prompt = _copilot_answer_text(args, question)
        _answer_copilot_question(
            agent, pane, events_file, session_id, question, prompt, args.settle_s
        )
    harness = _worker_harness(live_agent, record)
    if harness == "copilot":  # from the ledger only: the live check above failed
        _answer_outcome(
            3,
            OutcomeState.RECORD_UNREADABLE,
            "needs_manual",
            "none",
            "live harness metadata is unavailable for the Copilot launch record",
        )
    if harness != "pi":
        _answer_outcome(
            3,
            OutcomeState.WRONG_WORKER,
            "needs_manual",
            "none",
            f"answer drives pi and Copilot questions; this worker runs {harness!r}",
        )
    _answer_pi_question(args, agent, pane, info)


def cmd_answer(args: argparse.Namespace) -> None:
    """Answer a pi question picker or a Copilot ask_user call.

    pi gets the decision as data through its question tool's answer channel,
    with esc-then-prompt as the fallback when the channel goes untaken;
    Copilot always takes esc-then-prompt. Exit codes: 0 ok, 2 refused
    (herdr-level), 3 needs_manual with nothing sent, 4 needs_manual after
    esc was sent, 5 the answer may not have landed (``answered_elsewhere``
    when someone else answered first, or ``submitted_unconfirmed`` when the
    tool took it, or the prompt was sent, but the worker's log never
    recorded it). Every nonzero exit here is an answer, not a failure, so
    ``answer`` prints no failure footer.

    Every JSON outcome carries a ``state`` from ``OutcomeState`` alongside the
    unchanged ``result``, ``input_sent`` and ``reason``. Each state's next
    step:

    ``answered``: the answer landed; continue with the step that needed it.
    ``worker-not-asking``: nothing sent; re-check the worker's status and open
        question before trying again.
    ``whole-decision-needed``: nothing sent; retry with
        ``answer --other --text "<whole decision>"``.
    ``answer-rejected``: nothing sent; fix the option, index or text and retry.
        An unmatched ``--option`` or out-of-range ``--index`` also lists the
        open question's option labels in ``options``.
    ``wrong-worker``: nothing sent; check ``<agent>``, ``--expect-pane`` and
        the worker's harness or launch record name the worker you meant.
    ``record-unreadable``: nothing sent; inspect the worker's session/launch
        record and the ``reason`` field (a malformed or unusable record is
        included).
    ``channel-unwritable``: nothing sent; inspect the answer channel directory
        and the ``reason`` field.
    ``herdr-refused``: nothing sent; retry once herdr answers.
    ``after-input``: input went out (``esc``, possibly the prompt) but the
        worker is not confirmed in the expected state; inspect the pane and
        session log before deciding what to send next.
    ``answered-elsewhere``: someone else answered first; inspect the session
        log and do not resend.
    ``unconfirmed``: the decision itself was handed off and may already have
        taken effect, so resending risks double-answering; inspect the pane
        and log before any fallback or resend.
    """
    with _outcome_exits():
        _run_answer(args)


def cmd_grant(args: argparse.Namespace) -> None:
    """Grant a marked worker one approval-tier action (``commit``,
    ``dependency``, ``outside-write``, ``frozen-edit`` or ``launch``).

    Writes a one-shot approval record the worker's guard consumes on its next
    matching call (see ``worker_policy``). Dependency, outside-write and launch
    records bind to the worker's launch directory; a ``commit`` record binds to
    the real path given by ``--worktree`` (required) instead. A ``launch`` grant
    needs no ``--worktree`` and allows exactly one more counted launch. All
    expire after
    ``worker_policy.APPROVAL_TTL_S`` seconds. Worker identity comes from the
    durable launch record launch wrote, not the best-effort telemetry ledger.
    Run it before answering the worker's approval question with ``answer`` (or,
    for agy, ``herdr agent prompt``). Exit 0 with ``granted``; 3 with
    ``needs_manual`` and nothing written when the pane is not this agent's
    (``wrong-worker``) or the durable record has no slug or directory
    (``record-unreadable``); 2 when herdr refuses or ``--class commit`` has no
    usable ``--worktree``. Every exit-3 answer prints no failure footer.

    ``granted``: answer the worker's question so it retries the command once.
    ``wrong-worker``: nothing written; check ``<agent>`` and ``--expect-pane``.
    ``record-unreadable``: nothing written; the worker was launched before
        launch records named its directory, so relaunch it or approve by hand.
    ``frozen-files``: nothing written; staged changes touch a frozen file or
        the declaration is malformed. Review frozen paths and retry with
        ``--frozen-reviewed``; a malformed declaration cannot be reviewed that way.
    """
    with _outcome_exits():
        granted = _run_grant(args)
    print(
        json.dumps(
            {
                "state": OutcomeState.GRANTED,
                "slug": granted["slug"],
                "class": granted["class"],
                "expires_at": granted["expires_at"],
            }
        )
    )


def _committed_frozen_declaration(slug: str, worktree: str) -> worker_policy.GlobList:
    """Read frozen_files from the merge target's committed tree, never the worktree."""
    root = Path(worktree)
    if not root.is_dir():
        raise RefusedError("--class commit needs a real worktree")
    top = cli_common.run_git(["rev-parse", "--show-toplevel"], cwd=root)
    if top is None or top.returncode != 0 or not top.stdout.strip():
        raise RefusedError("--class commit --worktree is not a worktree")
    if os.path.realpath(top.stdout.strip()) != os.path.realpath(root):
        raise RefusedError("--class commit --worktree is not the worktree root")
    try:
        item = resolve_backlog_item(slug)
    except work_tracker_storage.StoreLoadError as exc:
        raise RefusedError(f"cannot read backlog item {slug!r}: {exc}") from exc
    if item is None:
        raise RefusedError(f"no backlog item {slug!r} for this worker")
    branch = item.get("integration_branch")
    if branch is not None and (not isinstance(branch, str) or not branch):
        raise RefusedError(f"invalid integration_branch on item {slug!r}")
    ref, problem = worktree_provenance._merge_target(root, branch)
    pinned = (
        cli_common.run_git(["rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=root)
        if ref and not problem
        else None
    )
    if pinned is None or pinned.returncode != 0:
        raise RefusedError(problem or "cannot pin the merge target commit")
    oid = pinned.stdout.strip()
    entry = cli_common.run_git(
        ["ls-tree", "-z", oid, "--", ".guard-rails.json"], cwd=root
    )
    if entry is None or entry.returncode != 0:
        raise RefusedError("cannot read the committed declaration entry")
    records = [r for r in entry.stdout.split("\0") if r]
    if not records:
        return worker_policy.GlobList(False)
    if records[0].split(None, 1)[0] not in ("100644", "100755"):
        return worker_policy.GlobList(True, problem="marker is not a regular file")
    blob = cli_common.run_git(["show", f"{oid}:.guard-rails.json"], cwd=root)
    if blob is None or blob.returncode != 0:
        raise RefusedError("cannot read the committed declaration")
    try:
        data = json.loads(blob.stdout)
    except ValueError:
        return worker_policy.GlobList(True, problem="malformed .guard-rails.json")
    if not isinstance(data, dict):
        return worker_policy.GlobList(True, problem="marker is not a JSON object")
    problem = cli_common.guard_marker_problem(data)
    if problem:
        return worker_policy.GlobList(True, problem=problem)
    return worker_policy.parse_frozen_files(data)


def _check_frozen_staged(slug: str, worktree: str, reviewed: bool) -> None:
    """Refuse a grant whose staged edits touch declared frozen files."""
    overrides = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
    if any(os.environ.get(name) for name in overrides):
        raise RefusedError("Git environment overrides the requested worktree or index")
    declaration = _committed_frozen_declaration(slug, worktree)
    if not declaration.declared:
        return
    snapshot = cli_common.staged_git_diff(Path(worktree))
    if snapshot is None:
        raise RefusedError("cannot read the staged changes")
    try:
        entries, additions = cli_common.parse_raw_numstat(snapshot)
    except ValueError as exc:
        raise RefusedError(f"malformed staged diff: {exc}") from exc
    staged = {entry[-1] for entry in entries}
    if staged != additions.keys():
        raise RefusedError("staged raw and numstat paths differ")
    reason = f".guard-rails.json: {declaration.problem}" if declaration.problem else ""
    frozen = (
        []
        if declaration.problem
        else sorted(p for p in staged if worker_policy.frozen_match(p, declaration))
    )
    if frozen and not reviewed:
        reason = "staged changes touch frozen files: " + ", ".join(frozen)
    if reason:
        _answer_outcome(3, OutcomeState.FROZEN_FILES, "needs_manual", "none", reason)


def _run_grant(args: argparse.Namespace) -> dict[str, object]:
    require_herdr_env(os.environ)
    agent, pane = args.agent, args.expect_pane
    info = parse_agent_get(herdr(build_agent_get_argv(agent)))
    if info is None:
        raise RefusedError(f"agent get for {agent!r} returned no recognizable status")
    if info["pane"] != pane:
        _answer_outcome(
            3,
            OutcomeState.WRONG_WORKER,
            "needs_manual",
            "none",
            f"pane is {info['pane']!r}, expected {pane!r}",
        )
    record = worker_policy.read_launch_record(agent)
    slug = record.get("slug") if record else None
    cwd = record.get("cwd") if record else None
    if not isinstance(slug, str) or not isinstance(cwd, str) or not slug or not cwd:
        _answer_outcome(
            3,
            OutcomeState.RECORD_UNREADABLE,
            "needs_manual",
            "none",
            "the durable launch record is missing or names no slug or directory",
        )
    if record.get("agent") != agent or record.get("pane") != pane:
        _answer_outcome(
            3,
            OutcomeState.WRONG_WORKER,
            "needs_manual",
            "none",
            f"no launch record for agent {agent!r} in pane {pane!r}",
        )
    worktree = getattr(args, "worktree", None)
    if args.approval_class == "commit" and (
        not isinstance(worktree, str)
        or not worktree
        or worktree == _WORKTREE_FROM_RUN_STATUS
    ):
        raise RefusedError("--class commit requires a real --worktree <path>")
    if args.approval_class == "commit":
        _check_frozen_staged(
            slug, worktree, getattr(args, "frozen_reviewed", False) is True
        )
    try:
        granted = worker_policy.write_approval(
            slug, args.approval_class, cwd, worktree=worktree
        )
    except (OSError, ValueError) as exc:
        raise RefusedError(f"could not write the approval: {exc}") from exc
    return granted


def cmd_approve(args: argparse.Namespace) -> None:
    """Grant one approval class, then answer the worker's open question.

    Runs ``grant``'s checks and then ``answer``. The caller always names the
    decision; there is no default. A refused grant sends nothing. An answer
    that ends with nothing sent (an outcome with ``input_sent`` ``none``, or a
    refusal) removes the approval again, so no unanswered worker can use it.

    Prints ``answer``'s one JSON outcome with an added ``approval``:
    ``removed``, or ``kept`` once input went out. A kept approval is usable, so
    inspect the worker before retrying. A refusal prints to stderr only. States,
    next steps and exit codes are those of ``grant`` and ``answer``; agy workers
    take ``grant`` plus ``herdr agent prompt`` instead.
    """
    with _outcome_exits():
        granted = _run_grant(args)
        kept = False
        try:
            _run_answer(args)
        except AnswerOutcome as oc:
            kept = oc.input_sent != "none"
            oc.extra["approval"] = "kept" if kept else "removed"
            raise
        finally:
            if not kept:
                worker_policy.remove_approval(str(granted["slug"]), args.approval_class)


def cmd_handoff(args: argparse.Namespace) -> None:
    """Print a worker's last FOREMAN-HANDOFF line from its own session record.

    The worker's harness is resolved first (live herdr metadata, then the
    launch ledger), and only that harness's record is read: pi's session log,
    Copilot's per-session ``events.jsonl``, or agy's conversation transcript.
    The visible pane is the fallback. Exit 0 with the line when its commit is
    the worktree's HEAD, 2 when the record refuses to be read (an agy
    transcript is unreadable or unrecognised, or a pi session log has a
    malformed line), 3 with ``needs_manual`` when nothing carries
    one (``no-line``), the line is stale or unverifiable (``stale-line``), or
    the pane does not match (``wrong-worker``). Every nonzero exit here is an
    answer, not a failure, so ``handoff`` prints no failure footer.

    Every JSON outcome carries a ``state`` from ``OutcomeState``. Each state's
    next step:

    ``line-found``: the line's commit already matches the worktree HEAD; check
        the line's slug and branch against the item you dispatched and the
        diff you reviewed, then land.
    ``stale-line``: nothing sent; do not land: inspect the named worktree and
        re-read the worker's latest output (when ``head`` is null inspect the
        reason and worktree instead); if the same stale line remains, send back
        or escalate to the operator, or park it in an unattended run.
    ``no-line``: escalate to the operator; never guess the commit.
    ``wrong-worker``: nothing sent; check ``<agent>``, ``--expect-pane`` and
        the worker's harness or launch record name the worker you meant.
    """
    with _outcome_exits():
        _run_handoff(args)


def _handoff_line_fields(line: str) -> tuple[str | None, str | None]:
    """The line's ``commit=`` and ``worktree=`` values; None when absent."""
    worktree = re.search(r"(?:^|\s)worktree=(.*?)(?: untracked=\d+)?\s*$", line)
    prefix = line[: worktree.start()] if worktree else line
    commit = re.search(r"(?:^|\s)commit=(\S+)", prefix)
    return (
        commit.group(1) if commit else None,
        worktree.group(1) if worktree else None,
    )


def _emit_handoff_line(line: str, source: str) -> None:
    """Print line-found for a line whose commit is the worktree HEAD, else stale-line."""
    commit, worktree = _handoff_line_fields(line)
    problem: str | None = None
    head: str | None = None
    resolved = ""
    if not commit or not worktree:
        problem = "handoff line is missing its commit or worktree field"
    elif not Path(worktree).is_absolute():
        problem = f"handoff line worktree {worktree!r} is not an absolute path"
    elif re.fullmatch(r"[0-9a-fA-F]{4,64}", commit) is None:
        problem = f"handoff line commit {commit!r} is not a hex SHA"
    elif os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        problem = "git environment override present; cannot trust worktree HEAD"
    if problem is None:
        proc = cli_common.run_git(
            ["rev-parse", "--verify", f"{commit}^{{commit}}"], cwd=worktree
        )
        resolved = (
            proc.stdout.strip() if proc is not None and proc.returncode == 0 else ""
        )
        if not resolved:
            problem = f"handoff line commit {commit!r} does not resolve in {worktree!r}"
        elif not resolved.lower().startswith(commit.lower()):
            problem = (
                f"handoff line commit {commit!r} resolves to a different commit "
                f"({resolved})"
            )
        head_proc = cli_common.run_git(["rev-parse", "--verify", "HEAD"], cwd=worktree)
        head_sha = (
            head_proc.stdout.strip()
            if head_proc is not None and head_proc.returncode == 0
            else ""
        )
        if not head_sha:
            problem = (
                f"cannot read HEAD of handoff worktree {worktree!r}"
                if problem is None
                else f"{problem}; cannot read HEAD of worktree {worktree!r}"
            )
        else:
            head = head_sha
            if problem is None and resolved != head_sha:
                problem = (
                    f"handoff line commit {commit!r} ({resolved}) is not "
                    f"worktree HEAD {head_sha}"
                )
    if problem is None:
        print(
            json.dumps(
                {
                    "state": OutcomeState.LINE_FOUND,
                    "line": line,
                    "source": source,
                }
            )
        )
        return
    _answer_outcome(
        3,
        OutcomeState.STALE_LINE,
        "needs_manual",
        "none",
        problem,
        extra={
            "line": line,
            "source": source,
            "commit": commit,
            "head": head,
        },
    )


def _locate_worker(
    agent: str, pane: str, for_gate: bool = False
) -> tuple[
    str | None,
    Path | None,
    Path | None,
    Path | None,
    dict[str, str],
    dict[str, object] | None,
]:
    listing = herdr(build_agent_get_argv(agent))
    info = parse_agent_get(listing)
    if info is None:
        raise RefusedError(f"agent get for {agent!r} returned no recognizable status")
    if info["pane"] != pane:
        _answer_outcome(
            3,
            OutcomeState.WRONG_WORKER,
            "needs_manual",
            "none",
            f"pane is {info['pane']!r}, expected {pane!r}",
        )

    # Which record may be read is decided once, from live metadata first: a
    # reused pane's older ledger row is a previous launch and must never answer.
    live_agent = _agent_get_record(listing)
    record = _ledger_record(pane)
    live_session = (live_agent or {}).get("agent_session")
    harness = _worker_harness(live_agent, record)
    session: Path | None = None
    events: Path | None = None
    agy_transcript: Path | None = None
    if harness == "pi":
        session = (
            _readable_file(info["session_path"])
            if for_gate and info["session_path"]
            else _newest_pi_session_file(info, record)
        )
    elif harness == "copilot":
        expected = _worker_session_id(live_session, harness="copilot")
        if expected is not None or not for_gate:
            events = _copilot_record_events_file(record, expected_session=expected)
    elif harness == "agy" and not for_gate:
        agy_transcript = _agy_handoff_transcript(live_agent, record, agent=agent)
    elif harness is None:
        # A pre-`worker_harness` ledger row: keep the historical order exactly.
        if for_gate:
            session = _newest_pi_session_file(info, record)
        else:
            session = worker_session_file(info, pane)
            events = _copilot_record_events_file(record)
    return harness, session, events, agy_transcript, info, record


def _run_handoff(args: argparse.Namespace) -> None:
    """Resolve the worker's session, read the handoff line, fall back to the pane."""
    require_herdr_env(os.environ)
    agent = args.agent
    pane = args.expect_pane
    _, session, events, agy_transcript, _, _ = _locate_worker(agent, pane)

    if session is not None:
        line = _session_handoff_line(session)
        if line is not None:
            _emit_handoff_line(line, "session")
            return

    if events is not None:
        line = _copilot_handoff_line(events)
        if line is not None:
            _emit_handoff_line(line, "session")
            return

    if agy_transcript is not None:
        line = _agy_handoff_line(agy_transcript, agent=agent)
        if line is not None:
            _emit_handoff_line(line, "session")
            return

    line = _last_handoff_line(read_pane_text(pane, source="visible"))
    if line is not None:
        _emit_handoff_line(line, "pane")
        return

    found = session is not None or events is not None or agy_transcript is not None
    reason = (
        "no handoff line in the worker's session record or its visible pane"
        if found
        else "no worker session record, and no handoff line in the visible pane"
    )
    _answer_outcome(3, OutcomeState.NO_LINE, "needs_manual", "none", reason)


def _gate_outcome(state: OutcomeState, reason: str) -> NoReturn:
    _answer_outcome(3, state, "needs_manual", "none", reason)


def cmd_gate(args: argparse.Namespace) -> None:
    """Print a worker's open question, its options and the report before it.
    Reads the pi or Copilot record like ``handoff``, never the pane. Prints JSON with ``state``, ``harness``, ``questions`` and ``report``; exit 0 ``gate-open``, 3 ``needs_manual``, 2 unreadable/unrecognised record. Each state's next step:
    ``gate-open``: review the question, options and report, then answer.
    ``worker-not-asking``: no open question; check the worker before retrying.
    ``wrong-worker``: check ``<agent>``, ``--expect-pane`` and the record.
    ``agy-no-picker``: read the agy pane, then ``grant`` plus ``herdr agent prompt``.
    """
    with _outcome_exits():
        _run_gate(args)


def _run_gate(args: argparse.Namespace) -> None:
    require_herdr_env(os.environ)
    harness, session, events, _, _, _ = _locate_worker(
        args.agent, args.expect_pane, True
    )
    if harness == "agy":
        _gate_outcome(OutcomeState.AGY_NO_PICKER, "use grant and herdr agent prompt")
    if harness in ("pi", None) and session is not None:
        call = _open_pi_question(session, strict=True)
        if call is None:
            _gate_outcome(OutcomeState.WORKER_NOT_ASKING, "no open question call")
        try:
            specs = _pi_question_specs(call)
        except AnswerOutcome as oc:
            raise RefusedError(oc.reason) from oc
        harness = "pi"
        questions = [{"question": q, "options": labels} for q, labels in specs]
        report = call.report
    elif harness == "copilot" and events is not None:
        try:
            call = _open_copilot_ask_user(events)
        except (OSError, _CopilotEventError) as exc:
            raise RefusedError(f"could not read Copilot events.jsonl: {exc}") from exc
        if call is None:
            _gate_outcome(OutcomeState.WORKER_NOT_ASKING, "no open ask_user call")
        options = [o.label for o in _copilot_choice_options(call.requested_schema)]
        questions = [{"question": call.message, "options": options}]
        report = call.report
    else:
        raise RefusedError(f"no readable {harness or 'worker'} session record")
    payload = {"state": OutcomeState.GATE_OPEN, "harness": harness}
    payload |= {"questions": questions, "report": report}
    print(json.dumps(payload))


def _shorten(value: str, budget: int) -> str:
    """``value`` cut so its JSON form is at most ``budget`` bytes."""
    if len(value) <= budget and len(json.dumps(value)) <= budget:
        return value
    value = value[:budget]
    while (over := len(json.dumps(value + "…")) - budget) > 0:
        value = value[: -(over // 12 + 1)]  # one character is at most 12 bytes
    return value + "…"


def _progress_call(name: str, args: object) -> dict[str, str]:
    """One tool call as a short entry: its first text argument, still running."""
    vals = args.values() if isinstance(args, dict) else [args]
    text = next((v for v in vals if isinstance(v, str) and v.strip()), json.dumps(args))
    text = re.sub(r"^cd \S+ && ", "", " ".join(text.split()))
    return {
        "tool": _shorten(name, 80),
        "argument": _shorten(text, 160),
        "outcome": "running",
    }


def _pi_progress(path: Path) -> dict[str, object]:
    """Model, last activity, last text and tool calls from a pi session log."""
    model = text = stamp = None
    calls: dict[str, dict[str, str]] = {}
    for body in _iter_session_messages(path, strict=True):
        stamp = body["timestamp"]
        if isinstance(stamp, bool):
            raise TypeError("boolean timestamp")
        if body["role"] == "toolResult":
            if type(body["isError"]) is not bool:
                raise TypeError("non-boolean isError")
            outcome = {True: "error", False: "ok"}[body["isError"]]
            calls[body["toolCallId"]]["outcome"] = outcome
        elif body["role"] == "assistant":
            model = body["model"]
            for block in body["content"]:
                if block["type"] == "toolCall":
                    call = _progress_call(block["name"], block["arguments"])
                    calls[block["id"]] = call
                elif block["type"] == "text" and block["text"].strip():
                    text = block["text"]
    if stamp is None:
        raise ValueError("no message records")
    at = datetime.fromtimestamp(stamp / 1000, UTC)
    return _progress_fields(model, at, text, calls)


def _copilot_progress(path: Path) -> dict[str, object]:
    """Model, last activity, last text and tool calls from a Copilot event log."""
    model = text = at = None
    calls: dict[str, dict[str, str]] = {}
    with _open_copilot_events(path) as events:
        for event in events:
            record = event.record
            if record is None:
                raise ValueError(_COPILOT_EVENT_PROBLEM_MESSAGES[event.problem])
            kind, data = record["type"], record.get("data") or {}
            if kind in ("tool.execution_start", "tool.execution_complete"):
                call_id = _copilot_tool_call_id(record, data)
                if call_id is None:
                    raise ValueError(f"{kind} has no toolCallId")
            if kind == "user.message":
                at = record["timestamp"]
            elif kind == "assistant.message":
                at, model = record["timestamp"], data.get("model") or model
                text = data["content"].strip() or text
            elif kind == "tool.execution_start":
                at = record["timestamp"]
                name = _copilot_event_field(record, data, "toolName")
                args = _copilot_event_field(record, data, "arguments")
                calls[call_id] = _progress_call(name, args)
            elif kind == "tool.execution_complete":
                at = record["timestamp"]
                success = _copilot_event_field(record, data, "success")
                outcome = {True: "ok", False: "error"}.get(success, "unknown")
                calls[call_id]["outcome"] = outcome
            elif kind.startswith("tool."):
                raise ValueError(f"unknown tool event {kind!r}")
    if at is None:
        raise ValueError("no message records")
    return _progress_fields(model, datetime.fromisoformat(at), text, calls)


def _progress_fields(
    model: str | None,
    at: datetime,
    text: str | None,
    calls: dict[str, dict[str, str]],
) -> dict[str, object]:
    return {
        "model": model and _shorten(model, 120),
        "last_activity": at.astimezone(UTC).isoformat(timespec="seconds"),
        "last_assistant_text": text and _shorten(text, 800),
        "tool_calls": list(calls.values()),
    }


def _item_worktree(slug: str, roots: set[Path]) -> Path | None:
    """The item's existing worktree path across ``roots``; else None."""
    for root in sorted(roots):
        candidate = root.parent / f"{root.name}-{slug}"
        if candidate.is_dir():
            return candidate
    return None


def _progress_worktree(slug: str) -> dict[str, object] | None:
    """Commits since the merge target and uncommitted counts; None without one."""
    item = resolve_backlog_item(slug)
    path = _item_worktree(slug, resolve_item_repos(item)) if item else None
    if item is None or path is None:
        return None

    def git(*args: str) -> str:
        proc = cli_common.run_git([*args], cwd=path, env={"GIT_OPTIONAL_LOCKS": "0"})
        if proc is None or proc.returncode != 0:
            raise RefusedError(f"git {args[0]} failed in {path}")
        return proc.stdout

    top = git("rev-parse", "--show-toplevel").strip()
    if os.path.realpath(top) != os.path.realpath(path):
        raise RefusedError(f"{path} is not a git repository root")
    ref, why = worktree_provenance._merge_target(path, item.get("integration_branch"))
    if ref is None:
        raise RefusedError(f"cannot resolve the merge target for {slug!r}: {why}")
    rows = [r.split("\t")[:2] for r in git("diff", "--numstat", "HEAD").splitlines()]
    untracked = git("ls-files", "--others", "--exclude-standard", "-z")
    return {
        "path": str(path),
        "commits": int(git("rev-list", "--count", f"{ref}..HEAD")),
        "added": sum(int(added) for added, _ in rows if added != "-"),
        "removed": sum(int(removed) for _, removed in rows if removed != "-"),
        "untracked": untracked.count("\0"),
    }


def cmd_progress(args: argparse.Namespace) -> None:
    """Print what a pi or Copilot worker is doing, from its session record and git.

    Read-only JSON: ``status``, ``harness``, ``model``, ``spend`` in the harness's
    own unit, ``last_activity``, ``last_assistant_text``, recent ``tool_calls`` and
    the item's ``worktree`` (null without one). Long texts are cut. Exit 0; 3
    ``wrong-worker``; 2 for another harness, a record that cannot be read or is
    unrecognised, or a git failure.
    """
    with _outcome_exits():
        _run_progress(args)


def _run_progress(args: argparse.Namespace) -> None:
    require_herdr_env(os.environ)
    harness, session, events, _, info, launch = _locate_worker(
        args.agent, args.expect_pane, True
    )
    if harness not in ("pi", "copilot"):
        raise RefusedError(f"progress: unsupported harness {harness or 'unknown'}")
    path = session or events
    if path is None:
        raise RefusedError(f"no readable {harness} session record")
    try:
        fields = _pi_progress(path) if harness == "pi" else _copilot_progress(path)
    except RefusedError:
        raise
    except (
        AttributeError,
        LookupError,
        OSError,
        OverflowError,
        TypeError,
        ValueError,
    ) as exc:
        raise RefusedError(
            f"unrecognised {harness} session record {path}: {exc!r}"
        ) from exc
    fields["tool_calls"] = fields["tool_calls"][-args.last :]
    if harness == "pi":
        cost = analyze_sessions.pi_session_cost(path)
        unit, amount = "USD", cost.usd
    else:
        cost = copilot_session_aic(path.parent.name, allow_open_first_turn=True)
        unit, amount = "AIC", cost.aic
    problems = [_shorten(p, 140) for p in _truncate_problems(cost.problems[:5])]
    slug = launch.get("slug") if launch and launch.get("agent") == args.agent else None
    payload = {"agent": args.agent, "status": info["status"], "harness": harness}
    payload |= fields
    payload["spend"] = {
        "unit": unit,
        "amount": amount,
        "complete": cost.complete,
        "problems": problems,
    }
    payload["worktree"] = _progress_worktree(slug) if slug else None
    print(json.dumps(payload))


CLOSABLE_AGENT_STATUSES = frozenset({"idle", "done"})


def load_backlog_items() -> list[dict[str, object]]:
    """Every backlog item, archived ones included, read fresh from the store.

    The test seam for `close`: a worker's item may have been archived by the
    time its tab is closed, so live and archived items both count (live wins).
    """

    return [dict(item) for item in work_tracker_storage.load_all_items()]


def _items_for_agent(agent: str) -> list[dict[str, object]]:
    """Every backlog item whose launched agent name would be ``agent``.

    A full scan, not an id lookup: `agent_name_for` truncates to 32 characters,
    so a long slug's agent name is not its id, and two long slugs can collide.
    """
    return [
        item
        for item in load_backlog_items()
        if isinstance(item.get("id"), str) and agent_name_for(str(item["id"])) == agent
    ]


def parse_tab_get(listing: dict[str, object]) -> dict[str, object] | None:
    """Label and pane count out of a `herdr tab get` envelope; None if malformed."""
    result = listing.get("result")
    tab = result.get("tab") if isinstance(result, dict) else None
    if not isinstance(tab, dict):
        return None
    label = tab.get("label")
    pane_count = tab.get("pane_count")
    if not isinstance(label, str) or not isinstance(pane_count, int):
        return None
    return {"label": label, "pane_count": pane_count}


def _close_snapshot(
    agent: str, expect_pane: str, *, force: bool
) -> tuple[dict[str, str], dict[str, object], dict[str, object] | None]:
    """One read of everything `close` checks; refuses on the first failed check.

    Returns the agent record, the tab record and the resolved item (``None``
    only under ``--force`` when no single item matches the agent name).
    """
    try:
        info = parse_agent_get(herdr(build_agent_get_argv(agent)))
    except RefusedError as exc:
        raise RefusedError(
            f"no live agent {agent!r} ({exc}); nothing closed",
            state=QueueState.WRONG_TARGET,
        ) from exc
    if info is None:
        raise RefusedError(
            f"agent get for {agent!r} returned no recognizable status",
            state=QueueState.HERDR_DRIFT,
        )
    if not info["pane"] or info["pane"] != expect_pane:
        raise RefusedError(
            f"agent {agent!r} is in pane {info['pane']!r}, expected {expect_pane!r}; "
            "nothing closed",
            state=QueueState.WRONG_TARGET,
        )
    if not info["tab"]:
        raise RefusedError(
            f"agent {agent!r} reports no tab id; nothing closed",
            state=QueueState.WRONG_TARGET,
        )

    matches = _items_for_agent(agent)
    item = matches[0] if len(matches) == 1 else None
    if item is None and not force:
        what = "no backlog item" if not matches else f"{len(matches)} backlog items"
        raise RefusedError(
            f"{what} map to agent {agent!r}; refusing to guess (pass --force to "
            "close anyway)",
            state=QueueState.ITEM_STATE,
        )
    if not force:
        status = item.get("status") if item else None
        if status not in TERMINAL_STATUSES:
            raise RefusedError(
                f"item {item['id']!r} is {status!r}, not closed -- "  # type: ignore[index]
                "land and approve it (done), or close it as obe, "
                "before closing its worker",
                state=QueueState.ITEM_STATE,
            )
        if info["status"] not in CLOSABLE_AGENT_STATUSES:
            raise RefusedError(
                f"agent {agent!r} is {info['status']!r}; only an idle or done "
                "worker's tab is closed",
                state=QueueState.WRONG_TARGET,
            )

    try:
        tab = parse_tab_get(herdr(["tab", "get", info["tab"]]))
    except RefusedError as exc:
        raise RefusedError(
            f"tab {info['tab']!r} is gone ({exc}); nothing closed",
            state=QueueState.WRONG_TARGET,
        ) from exc
    if tab is None:
        raise RefusedError(
            f"tab get for {info['tab']!r} returned no recognizable tab",
            state=QueueState.HERDR_DRIFT,
        )
    if tab["pane_count"] != 1:
        raise RefusedError(
            f"tab {info['tab']!r} holds {tab['pane_count']} panes; closing it would "
            "take another pane with it",
            state=QueueState.WRONG_TARGET,
        )
    if item is not None and tab["label"] != item["id"]:
        raise RefusedError(
            f"tab {info['tab']!r} is labelled {tab['label']!r}, not {item['id']!r}; "
            "it is not this worker's tab",
            state=QueueState.WRONG_TARGET,
        )
    return info, tab, item


def cmd_close(args: argparse.Namespace) -> None:
    """Close a finished worker's tab: its item closed, the agent idle or done.

    Closed means done or obe.

    Everything is read twice and must agree before the one mutation, which
    closes exactly the tab the first read verified. herdr has no conditional
    close, and the item re-read takes no backlog lock, so a change landing
    between the second read and the close is a residual race; the foreman's
    landing order (close only after ``approve``) is what keeps it theoretical.
    """
    require_herdr_env(os.environ)
    first = _close_snapshot(args.agent, args.expect_pane, force=args.force)
    second = _close_snapshot(args.agent, args.expect_pane, force=args.force)
    info, tab, item = first
    again_info, again_tab, again_item = second
    item_id = item.get("id") if item else None
    again_id = again_item.get("id") if again_item else None
    identity_changed = again_info["tab"] != info["tab"] or again_tab != tab
    # --force waives the item and status checks, so it waives their
    # revalidation too; pane, tab and exclusivity are never waived.
    state_changed = not args.force and (
        again_info["status"] != info["status"]
        or again_id != item_id
        or (again_item or {}).get("status") != (item or {}).get("status")
    )
    if identity_changed or state_changed:
        raise RefusedError(
            f"agent {args.agent!r} changed between checks; nothing closed",
            state=QueueState.WRONG_TARGET,
        )
    herdr(["tab", "close", info["tab"]])
    print(
        json.dumps(
            {
                "agent": args.agent,
                "closed_tab": info["tab"],
                "item": item_id,
                "item_status": item.get("status") if item else None,
                "forced": bool(args.force),
            }
        )
    )


DEREGISTER_POLLS = 20
DEREGISTER_INTERVAL_S = 0.25


def wait_agent_deregistered(
    name: str,
    *,
    retry_advice: str,
) -> None:
    """Poll until no live agent carries ``name``, bounded; refuse if it persists.

    A just-closed tab's agent may take a moment to unregister, and relaunching
    into a still-registered name fails with agent_name_taken. Exhaustion is a
    refusal naming the recovery -- not a silent relaunch attempt.
    ``retry_advice`` names the caller's recovery in that refusal.
    """
    for _ in range(DEREGISTER_POLLS):
        listing = herdr(build_agent_list_argv())
        if name not in parse_agent_names(listing):
            return
        time.sleep(DEREGISTER_INTERVAL_S)
    raise RefusedError(
        f"agent '{name}' is still registered after its tab closed. "
        f"{retry_advice} or attach manually: herdr agent attach {name}",
        state=QueueState.PRECONDITION,
    )


AGENT_START_TIMEOUT_RETRIES = 2
"""Retries after the first `agent start` attempt, for herdr's own `timeout`
error only. Fixed and unconfigurable, matching DEREGISTER_POLLS'
style -- this is a narrow, low-frequency failure path, not a tuning knob."""

AGENT_START_RETRY_BACKOFF_BASE_S = 3.0
"""Backoff before retry n (0-indexed) is this times (n + 1): 3s, 6s, ...
A formula rather than a parallel list-of-durations, so raising
AGENT_START_TIMEOUT_RETRIES can never desync from a fixed-length backoff
list and index out of range."""


def resolve_worker_cwd(slug: str) -> str:
    """The item's repository main checkout, as a worker tab's starting cwd.

    Same resolution ``prepare_worker_worktree`` uses for an item's repository
    (``resolve_item_repos`` over the item's ``related_files``), but refuses
    instead of inheriting ``resolve_worktree_config``'s fallback to the
    caller's cwd: a worker tab must start somewhere stable that survives a
    host restart, and the caller's cwd is exactly what this fixes.
    """
    item = resolve_backlog_item(slug)
    if item is None:
        raise RefusedError(f"no backlog item matches {slug!r}")
    repos = resolve_item_repos(item)
    if len(repos) != 1:
        raise RefusedError(
            f"could not resolve a single repository for {slug!r} from "
            f"related_files ({len(repos)} found); pass --cwd explicitly"
        )
    return str(next(iter(repos)))


def prepare_worker_worktree(slug: str) -> str:
    """Validate one item and bootstrap its exact worktree before agent startup."""
    item = resolve_backlog_item(slug)
    if item is None:
        raise RefusedError(f"no backlog item matches {slug!r}")
    _require_worker_safe(item, slug)
    try:
        config = resolve_worktree_config(slug)
    except WorktreeError as exc:
        raise RefusedError(str(exc)) from exc
    result = subprocess.run(
        [sys.executable, str(WORK_TRACKER), "worktree", slug, "--json"],
        cwd=str(config.repo),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RefusedError(
            f"worktree setup failed for {slug!r}: "
            f"{_strip_child_footer(result.stderr).strip()}",
            state=QueueState.PRECONDITION,
        )
    try:
        payload = json.loads(result.stdout)
        actual = Path(payload["worktree_path"]).resolve()
    except (ValueError, KeyError, TypeError) as exc:
        raise RefusedError(
            "worktree setup returned no valid path",
            state=QueueState.PRECONDITION,
        ) from exc
    if actual != config.worktree_path:
        raise RefusedError(
            f"worktree setup returned {actual}, expected {config.worktree_path}",
            state=QueueState.PRECONDITION,
        )
    return str(actual)


def codex_writable_roots() -> list[str]:
    """Runtime paths a backlog worker writes outside its worktree."""
    cache = subprocess.run(
        ["uv", "cache", "dir"], capture_output=True, text=True, check=False
    )
    if cache.returncode != 0 or not cache.stdout.strip():
        raise RefusedError(
            f"cannot resolve uv cache: {cache.stderr.strip()}",
            state=QueueState.PRECONDITION,
        )
    return [
        str(agent_toolkit_paths.path_for("work-items").parent),
        str(cli_common.state_dir() / "agent-toolkit"),
        str(Path(cache.stdout.strip()).resolve()),
    ]


def spawn_in_new_tab(
    *,
    cwd: str,
    label: str,
    prompt: str,
    model: str | None,
    kind: str = "pi",
    session_id: str | None = None,
    allow_all_tools: bool = True,
    writable_roots: list[str] | None = None,
    handoff_slug: str | None = None,
    launch_slug: str | None = None,
    launch_kind: str = "worker",
    launch_budget: int | None = None,
    reasoning_effort: str | None = None,
) -> dict[str, object]:
    """Create a tab, start an agent in it, and hand it its prompt.

    The one launch sequence. A `timeout`-coded `agent start` failure is retried
    against a brand new tab/pane (never the one the timeout gave up on --
    herdr's own contract leaves that pane in unspecified, caller-owned state);
    every other failure, and a `timeout` once retries are exhausted, behaves
    exactly as before this existed. Only `agent start` is inside the retried
    section: `tab create` and `agent prompt` failures are different failure
    classes (a live-agent tab must never be closed, and a creation failure has
    no tab to clean up) and must never be retried here.
    """
    name = agent_name_for(label)
    worker_slug = launch_slug if launch_kind == "worker" else None
    if worker_slug and kind in WORKER_MARKED_KINDS:
        reset_worker_gh_config_dir()
    if worker_slug and launch_budget is not None:
        # Before agent start: a publish failure refuses the launch without
        # leaving a live, unprompted tab to clean up.
        try:
            worker_policy.write_launch_budget(worker_slug, launch_budget)
        except (OSError, ValueError, migration_lock.MigrationLockBusy) as exc:
            raise RefusedError(
                f"cannot publish the launch budget for {worker_slug!r}: {exc}"
            ) from exc
    for attempt in range(AGENT_START_TIMEOUT_RETRIES + 1):
        created = herdr(
            build_tab_argv(
                cwd=cwd,
                label=label,
                kind=kind,
                handoff_slug=handoff_slug,
                worker_slug=worker_slug,
            )
        )
        result = created["result"]
        pane = result["root_pane"]["pane_id"]  # type: ignore[index]
        tab = result["tab"]["tab_id"]  # type: ignore[index]

        try:
            herdr(
                build_agent_start_argv(
                    name=name,
                    pane=pane,
                    model=model,
                    kind=kind,
                    session_id=session_id,
                    allow_all_tools=allow_all_tools,
                    writable_roots=writable_roots,
                    reasoning_effort=reasoning_effort,
                )
            )
        except RefusedError as exc:
            refusal = trust_prompt_refusal(cwd=cwd, kind=kind, exc=exc)
            # No agent is running in the freshly created tab, and herdr leaves
            # pane cleanup to the caller on this failure -- so if we do nothing,
            # the tab leaks as a contentless, unknown-status pane (seen after a
            # failed 2026-09-07 launch). Close it best-effort and surface
            # the (possibly upgraded) launch error either way.
            with contextlib.suppress(RefusedError):
                herdr(["tab", "close", tab])
            if refusal.code != "timeout" or attempt == AGENT_START_TIMEOUT_RETRIES:
                if refusal.code == "timeout":
                    raise RefusedError(
                        f"gave up after {attempt + 1} attempt(s) waiting for "
                        f"agent startup across fresh tabs (name={name!r}); "
                        "check `herdr status`",
                        code=refusal.code,
                        state=QueueState.HERDR_REFUSED,
                    ) from refusal
                raise refusal
            print(
                f"[herdr_queue_runner] agent start timed out on attempt "
                f"{attempt + 1}; retrying after backoff",
                file=sys.stderr,
            )
            wait_agent_deregistered(
                name, retry_advice="This retry loop will try again shortly"
            )
            time.sleep(AGENT_START_RETRY_BACKOFF_BASE_S * (attempt + 1))
            continue
        # Only reached after a successful `agent start`. A failed `agent
        # prompt` here means the agent DID start -- the tab holds a live
        # agent, closing it would kill it, and it must never be retried.
        if launch_slug:
            try:
                worker_policy.write_launch_record(
                    agent=name, pane=pane, slug=launch_slug, cwd=cwd
                )
            except (OSError, ValueError, migration_lock.MigrationLockBusy) as exc:
                with contextlib.suppress(RefusedError):
                    herdr(["tab", "close", tab])
                raise RefusedError(
                    f"cannot write the durable launch record for "
                    f"{launch_slug!r}: {exc}; attempted to close the new tab "
                    "-- verify it is gone before relaunching"
                ) from exc
        if kind == "agy":
            # Taken here, in the same attempt as the send: a retried startup
            # must baseline its own fresh tab, never reuse an earlier offset.
            try:
                baseline = agy_history_baseline()
            except RefusedError as exc:
                # Before the send: a live but unprompted tab, which is a
                # different situation from an unconfirmed delivery.
                raise RefusedError(
                    f"cannot read agy's prompt history before submitting the "
                    f"prompt to tab {tab} (pane {pane}), so this launch has "
                    f"started an agent with no prompt: {exc}. Close that tab "
                    "or prompt it by hand.",
                    code=exc.code,
                    state=QueueState.LIVE_TAB,
                ) from exc
        try:
            herdr(["agent", "prompt", name, prompt])
        except RefusedError as exc:
            # A failed `agent prompt` means the agent DID start and the prompt
            # may or may not have been delivered. Never advise retrying the
            # launch; inspect the tab before relaunching.
            raise RefusedError(
                f"herdr agent prompt failed for {name!r}: {exc}; the tab "
                f"{tab} (pane {pane}) holds a live agent whose prompt delivery "
                "is unconfirmed -- inspect the tab, do not relaunch",
                code=exc.code,
                state=QueueState.PROMPT_UNCONFIRMED,
            ) from exc
        if kind == "agy":
            confirm_agy_prompt_receipt(
                pane=pane,
                tab=tab,
                prompt=prompt,
                workspace=cwd,
                baseline=baseline,
            )
        summary: dict[str, object] = {
            "tab": tab,
            "pane": pane,
            "agent": name,
            "prompt": prompt,
        }
        if session_id:
            summary["session_id"] = session_id
        with contextlib.suppress(Exception):
            _append_launch_record(
                kind=launch_kind,
                slug=launch_slug,
                model=model,
                agent=name,
                pane=pane,
                tab=tab,
                worker_session=session_id,
                worker_harness=kind,
                cwd=cwd,
            )
        return summary
    raise AssertionError("unreachable: loop always returns or raises")


def herdr(argv: list[str], *, timeout: float | None = None) -> dict[str, object]:
    """Run a herdr command; ``timeout`` bounds one call for deadline-bound callers."""
    result = subprocess.run(
        ["herdr", *argv],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    if result.returncode != 0:
        code = _parse_herdr_error_code(result.stderr)
        if code is None and _looks_like_json_object(result.stderr):
            # Valid JSON, but not the {"error": {"code": ...}} shape this
            # file knows how to read -- herdr's error envelope may have
            # drifted. Purely descriptive: this function has no notion of
            # what, if anything, a caller would have retried.
            print(
                failure_contract.redact_markers(
                    f"[herdr_queue_runner] herdr {argv[0]} {argv[1]} returned a "
                    f"JSON error with no recognized 'code' field: "
                    f"{result.stderr.strip()}",
                    "herdr_queue_runner",
                ),
                file=sys.stderr,
            )
        state = {
            "agent_not_ready": QueueState.PRECONDITION,
            "agent_name_taken": QueueState.WRONG_TARGET,
        }.get(code, QueueState.HERDR_REFUSED)
        raise RefusedError(
            f"herdr {' '.join(argv)} failed: {result.stderr.strip()}",
            code=code,
            state=state,
        )
    if len(argv) >= 2 and argv[0] == "pane" and argv[1] == "read":
        return {"result": {"text": result.stdout}}
    if (
        len(argv) >= 2
        and argv[0] == "pane"
        and argv[1] in ("send-keys", "send-text")
        and not result.stdout.strip()
    ):
        # These commands print nothing on success (herdr 0.x); an empty stdout
        # with exit 0 is success, never an unparseable-output failure.
        return {"result": {}}
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RefusedError(
            f"herdr {' '.join(argv)} returned unparseable output: {exc}",
            state=QueueState.HERDR_DRIFT,
        ) from exc


def read_pane_text(pane: str, *, source: str = "visible") -> str:
    """Read a pane's terminal snapshot via `herdr pane read`."""
    res = herdr(["pane", "read", pane, "--source", source])
    result = res.get("result")
    if isinstance(result, dict) and isinstance(result.get("text"), str):
        return result["text"]
    return ""


def trust_prompt_refusal(*, cwd: str, kind: str, exc: RefusedError) -> RefusedError:
    """Report an untrusted workspace as a *possible* cause of an agy startup block.

    Decides from agy's own state -- ``cwd``'s membership in
    ``settings.json``'s ``trustedWorkspaces`` -- never from the trust dialog's
    on-screen wording, which agy is free to rewrap or reword. Both callers run
    the fail-closed ``ensure_trusted`` for this directory immediately before
    ``agent start``, so an *absent* entry is a settings fact (a concurrent
    clobber, or trust bypassed) rather than proof of what the pane shows; a
    present entry means this check has nothing to add and the original refusal
    passes through. Best-effort: an unreadable or unrecognised settings file is
    named in the returned message, so the diagnosis failure stays visible while
    the launch failure is never masked.
    """
    if kind != "agy" or exc.code != "agent_not_ready":
        return exc
    settings = agy_workspace_trust.settings_path()
    try:
        trusted = agy_workspace_trust.trusted_entries(settings)
    except agy_workspace_trust.TrustSettingsError as settings_exc:
        return RefusedError(
            f"{exc}; cannot read agy trust settings to diagnose: {settings_exc}",
            code=exc.code,
            state=QueueState.PRECONDITION,
        )
    resolved = str(Path(cwd).resolve())
    if resolved in trusted:
        return exc
    return RefusedError(
        f"{exc}; agy refused to start and {resolved!r} is not in {settings} "
        "trustedWorkspaces, so its workspace-trust prompt is a possible cause "
        "(auto-trust did not take effect); check that file, then retry",
        code=exc.code,
        state=QueueState.PRECONDITION,
    )


AGY_CONFIG_DIR = Path.home() / ".gemini" / "antigravity-cli"
AGY_HISTORY_FILENAME = "history.jsonl"

# A network RPC (measured 1-2.5 s against the real endpoint), so this bounds a
# hung call without stalling a launch; it is not a local-command timeout.
AGY_LOGIN_PROBE_TIMEOUT_S = 20.0


def agy_history_path() -> Path:
    """agy's own record of submitted prompts (``AGY_CONFIG_DIR/history.jsonl``)."""
    return AGY_CONFIG_DIR / AGY_HISTORY_FILENAME


def _jsonl_baseline_at(
    path: Path,
) -> tuple[tuple[int, int], int, int]:
    """``(identity, size, offset)`` for ``path``; ``offset`` follows the last newline.

    One descriptor throughout: ``os.fstat`` sizes *that* file, and the backward
    scan reads only bytes below that size, so a concurrent append cannot move
    the record boundary. A window bigger than the file is never needed -- the
    scan walks back until it finds a newline, or reaches the start. Shared by
    agy's submission log and every structured prompt receipt.
    """
    with path.open("rb") as handle:
        st = os.fstat(handle.fileno())
        size = st.st_size
        position = size
        while position > 0:
            step = min(65536, position)
            position -= step
            handle.seek(position)
            chunk = handle.read(step)
            if not chunk:
                break
            cut = chunk.rfind(b"\n")
            if cut >= 0:
                return (st.st_dev, st.st_ino), size, position + cut + 1
    return (st.st_dev, st.st_ino), size, 0


def agy_history_baseline(
    path: Path | None = None,
) -> tuple[int, tuple[int, int] | None, int]:
    """``(offset, (st_dev, st_ino) | None, in_flight_bytes)``, taken pre-send.

    ``offset`` sits after the last newline present at baseline, so a read never
    starts mid-record on bytes agy was already writing; ``in_flight_bytes``
    reports that trailing fragment, and the first complete line starting at
    ``offset`` is that earlier record's completion -- skipped, never credited as
    this launch's delivery. ``None`` identity means the file did not exist.
    """
    p = path or agy_history_path()
    try:
        identity, size, offset = _jsonl_baseline_at(p)
    except FileNotFoundError:
        return (0, None, 0)
    except OSError as exc:
        raise RefusedError(f"cannot read agy history file {p}: {exc}") from exc
    return (offset, identity, size - offset)


def _jsonl_records(
    data: bytes, *, anchor: int, path: Path, label: str = "session log"
) -> list[tuple[int, dict[str, object]]]:
    """Terminated records in ``data`` with their absolute offsets.

    Every terminated line is validated, not just the first matching one: a
    blank line, undecodable bytes, non-JSON text or a non-object record is
    schema drift, and that refuses rather than reading as "not delivered".
    Format-specific field validation stays with each caller: agy records, for
    instance, have no ``type`` field.
    """
    records: list[tuple[int, dict[str, object]]] = []
    pos = 0
    while True:
        cut = data.find(b"\n", pos)
        if cut < 0:
            break
        raw = data[pos:cut]
        where = anchor + pos
        pos = cut + 1
        if not raw.strip():
            raise RefusedError(
                f"{label} file {path} has a blank line at offset {where}; "
                f"refusing to guess {label}'s schema"
            )
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RefusedError(
                f"{label} file {path} has non-UTF-8 bytes at offset {where}: {exc}"
            ) from exc
        try:
            record = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RefusedError(
                f"{label} file {path} has a non-JSON line at offset {where}: {exc}"
            ) from exc
        if not isinstance(record, dict):
            raise RefusedError(
                f"{label} file {path} has a non-object record at offset {where}"
            )
        records.append((where, record))
    return records


def _agy_record_submission(
    record: dict[str, object], *, path: Path, where: int
) -> tuple[str, str]:
    """``(display, workspace)`` of a history record, refusing an unknown shape."""
    values: list[str] = []
    for key in ("display", "workspace"):
        value = record.get(key)
        if not isinstance(value, str):
            raise RefusedError(
                f"agy history file {path} has a record at offset {where} whose "
                f"{key!r} is not a string (keys: {', '.join(sorted(record))}); "
                "refusing to guess agy's schema"
            )
        values.append(value)
    return values[0], values[1]


def agy_prompt_delivered(
    prompt: str,
    workspace: str,
    baseline: tuple[int, tuple[int, int] | None, int],
    *,
    path: Path | None = None,
) -> bool:
    """Whether agy recorded ``prompt`` for ``workspace`` after ``baseline``.

    The structured source is agy's own submission log: a record appended after
    the baseline, in this workspace, carrying exactly this prompt text. Rendered
    pane text is never consulted. Raises :class:`RefusedError` on a file that
    disappeared, shrank or was replaced, or on a record this code cannot read.
    """
    offset, identity, in_flight = baseline
    p = path or agy_history_path()
    try:
        try:
            with p.open("rb") as handle:
                st = os.fstat(handle.fileno())
                if identity is not None and (st.st_dev, st.st_ino) != identity:
                    raise RefusedError(
                        f"agy history file {p} was replaced during the prompt "
                        "check; cannot confirm delivery"
                    )
                if st.st_size < offset:
                    raise RefusedError(
                        f"agy history file {p} shrank during the prompt check "
                        f"({st.st_size} bytes, baseline at {offset}); cannot "
                        "confirm delivery"
                    )
                handle.seek(offset)
                data = handle.read()
        except FileNotFoundError:
            if identity is None:
                return False
            raise RefusedError(
                f"agy history file {p} disappeared during the prompt check; "
                "cannot confirm delivery"
            ) from None
        target = str(Path(workspace).resolve())
        matched = False
        for index, (where, record) in enumerate(
            _jsonl_records(data, anchor=offset, path=p, label="agy history")
        ):
            display, recorded_workspace = _agy_record_submission(
                record, path=p, where=where
            )
            # The first complete line finished a record that was already being
            # written before this launch sent anything -- validated like any
            # other, but never credited as this launch's delivery.
            if in_flight and index == 0:
                continue
            if display == prompt and str(Path(recorded_workspace).resolve()) == target:
                matched = True
        # Every record is validated before the answer is returned: a match
        # followed by a record this code cannot read is agy's schema drifting,
        # and a match elsewhere must not paper over that.
    except RefusedError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        # A workspace string the filesystem cannot resolve (a NUL, a symlink
        # loop) is a record this code cannot use, not a traceback out of a
        # launch that already submitted its prompt.
        raise RefusedError(f"cannot read agy history file {p}: {exc}") from exc
    return matched


def probe_agy_login(
    *,
    run_command: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    timeout_s: float = AGY_LOGIN_PROBE_TIMEOUT_S,
) -> None:
    """Refuse unless `agy usage` exits 0 -- exit status is the whole signal.

    An authenticated account read is the machine channel: ``agy usage`` exits 0
    when agy itself can authenticate and non-zero otherwise. Exit status alone
    cannot separate "logged out" from "endpoint unreachable", and neither may
    pass silently, so every other outcome refuses with the exit code when there
    is one plus a masked, bounded excerpt of agy's own output. The credential
    file is deliberately not inspected: its shape is agy-private, and coupling
    to it would refuse a launch agy itself would have accepted.
    """
    runner = run_command if run_command is not None else subprocess.run

    def _excerpt(*chunks: object) -> str:
        text = ""
        for chunk in chunks:
            if isinstance(chunk, str) and chunk.strip():
                text = chunk.strip()
                break
            if isinstance(chunk, bytes) and chunk.strip():
                text = chunk.decode("utf-8", errors="replace").strip()
                break
        return f": {cli_common.redacted_excerpt(text)}" if text else ""

    try:
        result = runner(
            ["agy", "usage"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        # A timeout still carries whatever agy managed to print before it hung.
        raise RefusedError(
            f"cannot confirm agy login: `agy usage` did not finish within "
            f"{timeout_s:g}s{_excerpt(exc.stderr, exc.stdout)}",
            state=QueueState.PRECONDITION,
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise RefusedError(
            f"cannot confirm agy login: `agy usage` exited {exc.returncode}"
            f"{_excerpt(exc.stderr, exc.stdout)}",
            state=QueueState.PRECONDITION,
        ) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise RefusedError(
            f"cannot confirm agy login: `agy usage` could not run: {exc}",
            state=QueueState.PRECONDITION,
        ) from exc
    if result.returncode == 0:
        return
    raise RefusedError(
        f"cannot confirm agy login: `agy usage` exited {result.returncode}"
        f"{_excerpt(result.stderr, result.stdout)}",
        state=QueueState.PRECONDITION,
    )


def check_agy_login() -> None:
    """Refuse launch unless agy can authenticate (see :func:`probe_agy_login`)."""
    probe_agy_login()


def trust_agy_dir(dir_path: str) -> None:
    """Ensure agy's trustedWorkspaces lists ``dir_path`` before an agy launch.

    Translates the trust module's own error into a :class:`RefusedError` so it
    surfaces as the usual ``[herdr_queue_runner] ...`` refusal (``main`` only catches
    ``RefusedError``), not a traceback.
    """
    try:
        agy_workspace_trust.ensure_trusted(dir_path)
    except agy_workspace_trust.TrustSettingsError as exc:
        raise RefusedError(str(exc), state=QueueState.PRECONDITION) from exc


def prune_agy_trust_entries() -> None:
    """Best-effort prune of vanished agy trusted-workspace entries.

    Runs before every agy launch/probe so entries for since-removed worktrees
    and probe dirs don't accumulate. Never blocks the launch: a failure warns
    on stderr and returns.
    """
    try:
        agy_workspace_trust.prune_trusted()
    except agy_workspace_trust.TrustSettingsError as exc:
        print(
            failure_contract.redact_markers(
                f"[herdr_queue_runner] warning: cannot prune agy trusted "
                f"workspaces: {exc}",
                "herdr_queue_runner",
            ),
            file=sys.stderr,
        )


PromptReceiptFile = tuple[Path, int, tuple[int, int] | None, int]
"""``(path, offset-after-last-newline, (st_dev, st_ino) | None, tail bytes)."""


@dataclass(frozen=True)
class PromptReceiptBaseline:
    """Pre-prompt log boundary: one file for pi/Copilot, rollout sizes for codex."""

    kind: str
    files: tuple[PromptReceiptFile, ...] = ()
    marker: str | None = None
    codex_sizes: tuple[tuple[Path, int], ...] = ()


def _prompt_receipt_file_baseline(path: Path) -> PromptReceiptFile:
    try:
        identity, size, offset = _jsonl_baseline_at(path)
    except FileNotFoundError:
        return (path, 0, None, 0)
    except OSError as exc:
        raise RefusedError(f"cannot read session log {path}: {exc}") from exc
    return (path, offset, identity, size - offset)


def _codex_rollout_files(home: Path) -> list[Path]:
    """Rollouts under the codex home; ``session_index.jsonl`` has no cwd."""
    root = home / "sessions"
    if not root.is_dir():
        return []
    return sorted(p for p in root.rglob("rollout-*.jsonl") if p.is_file())


def prompt_receipt_baseline(
    *,
    kind: str,
    name: str,
    session_id: str | None = None,
    marker: str | None = None,
    timeout_s: float = PROMPT_RECEIPT_TIMEOUT_S,
    poll_interval_s: float = PROMPT_RECEIPT_POLL_INTERVAL_S,
) -> PromptReceiptBaseline:
    """Capture log state before anything was submitted."""
    if kind == "pi":
        found: list[Path] = []

        def path_now() -> bool:
            info = parse_agent_get(herdr(build_agent_get_argv(name)))
            raw = info.get("session_path") if info is not None else ""
            if raw:
                found.append(Path(raw).expanduser())
            return bool(raw)

        _poll_until(path_now, timeout_s, poll_interval_s)
        if not found:
            # Nothing was submitted yet: this is not a prompt_unconfirmed.
            raise RefusedError(
                f"no pi session path for agent {name} after {timeout_s}s; "
                "prompt was not submitted"
            )
        return PromptReceiptBaseline(
            kind=kind, files=(_prompt_receipt_file_baseline(found[-1]),)
        )
    if kind == "copilot":
        path = copilot_events_path(session_id)
        if path is None:
            raise RefusedError(
                f"no valid copilot session id for agent {name}; prompt was not submitted"
            )
        return PromptReceiptBaseline(
            kind=kind, files=(_prompt_receipt_file_baseline(path),)
        )
    if kind == "codex":
        sizes: list[tuple[Path, int]] = []
        for rollout in _codex_rollout_files(llm_backends._codex_real_home()):
            try:
                sizes.append((rollout, rollout.stat().st_size))
            except OSError:
                continue
        return PromptReceiptBaseline(kind=kind, marker=marker, codex_sizes=tuple(sizes))
    raise RefusedError(f"unsupported prompt receipt kind {kind!r}")


def _prompt_receipt_region(entry: PromptReceiptFile) -> tuple[bytes, int]:
    """Bytes after the baseline offset, refusing a replaced or shrunk file."""
    path, offset, identity, in_flight = entry
    try:
        with path.open("rb") as handle:
            if identity is not None:
                st = os.fstat(handle.fileno())
                if (
                    st.st_dev,
                    st.st_ino,
                ) != identity or st.st_size < offset + in_flight:
                    raise RefusedError(
                        f"session log {path} shrank or was replaced during the "
                        "prompt check; cannot confirm delivery"
                    )
            handle.seek(offset)
            return handle.read(), offset
    except FileNotFoundError:
        if identity is None:
            return b"", offset
        raise RefusedError(
            f"session log {path} disappeared during the prompt check; "
            "cannot confirm delivery"
        ) from None
    except OSError as exc:
        raise RefusedError(f"cannot read session log {path}: {exc}") from exc


def _record_type(
    record: dict[str, object], *, path: Path, where: int, label: str
) -> str:
    """A string ``type`` is required by pi/Copilot/codex, not by agy."""
    value = record.get("type")
    if not isinstance(value, str):
        raise RefusedError(
            f"{label} file {path} has a record at offset {where} with no string "
            f"'type' (keys: {', '.join(sorted(record))}); refusing to guess "
            f"{label}'s schema"
        )
    return value


def _user_text(content: object, *, path: Path, where: int, label: str) -> str:
    """Readable user text from a string or from text-block dicts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = [
            block["text"]
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        if texts:
            return "\n".join(texts)
    raise RefusedError(
        f"{label} file {path} has a user record at offset {where} with no "
        f"readable text content; refusing to guess {label}'s schema"
    )


def _pi_prompt_text(record: dict[str, object], path: Path, where: int) -> str | None:
    label = "pi session"
    kind = _record_type(record, path=path, where=where, label=label)
    body = record.get("message")
    if kind != "message":
        if isinstance(body, dict) and body.get("role") == "user":
            raise RefusedError(
                f"pi session {path} has a user message under type {kind!r} at "
                f"offset {where}; refusing to guess pi's schema"
            )
        return None
    if not isinstance(body, dict) or not isinstance(body.get("role"), str):
        raise RefusedError(f"pi session {path} has a malformed message at {where}")
    if body["role"] != "user":
        return None
    return _user_text(body.get("content"), path=path, where=where, label=label)


_COPILOT_NON_PROMPT_TYPES = frozenset({"assistant.message", "system.message"})


def _copilot_prompt_text(
    record: dict[str, object], path: Path, where: int
) -> str | None:
    label = "copilot events"
    kind = _record_type(record, path=path, where=where, label=label)
    data = record.get("data")
    if kind != "user.message":
        if (
            isinstance(data, dict)
            and "content" in data
            and kind not in _COPILOT_NON_PROMPT_TYPES
        ):
            raise RefusedError(
                f"copilot events {path} has event content under type {kind!r} at "
                f"offset {where}; refusing to guess copilot's schema"
            )
        return None
    if not isinstance(data, dict) or not isinstance(data.get("content"), str):
        raise RefusedError(f"copilot events {path} has no string content at {where}")
    return str(data["content"])


def _session_log_match(
    prompt: str,
    baseline: PromptReceiptBaseline,
    extractor: Callable[[dict[str, object], Path, int], str | None],
    label: str,
) -> bool:
    """Validate a single log's region, never crediting a pre-submission tail."""
    if not baseline.files:
        return False
    entry = baseline.files[0]
    data, anchor = _prompt_receipt_region(entry)
    matched = False
    for index, (where, record) in enumerate(
        _jsonl_records(data, anchor=anchor, path=entry[0], label=label)
    ):
        if entry[3] and index == 0:
            # Validate the completed pre-submission record, but never credit it.
            extractor(record, entry[0], where)
            continue
        text = extractor(record, entry[0], where)
        if text is not None and prompt in text:
            matched = True
    return matched


def pi_prompt_delivered(prompt: str, baseline: PromptReceiptBaseline) -> bool:
    """Whether pi's own session log carries the prompt after the baseline."""
    return _session_log_match(prompt, baseline, _pi_prompt_text, "pi session")


def copilot_prompt_delivered(prompt: str, baseline: PromptReceiptBaseline) -> bool:
    """Whether Copilot's event log carries the prompt after the baseline."""
    return _session_log_match(prompt, baseline, _copilot_prompt_text, "copilot events")


def codex_prompt_delivered(prompt: str, baseline: PromptReceiptBaseline) -> bool:
    """Whether a new or grown rollout carries this probe's unique marker."""
    if not baseline.marker:
        raise RefusedError("codex prompt receipt has no per-invocation marker")
    sizes = dict(baseline.codex_sizes)
    delivered = False
    for path in _codex_rollout_files(llm_backends._codex_real_home()):
        try:
            data = path.read_bytes()
        except OSError:
            # An unreadable or vanished foreign rollout cannot carry our
            # marker; it must not fail a healthy probe.
            continue
        if path in sizes and len(data) <= sizes[path]:
            continue
        if baseline.marker.encode("utf-8") not in data:
            continue
        for where, record in _jsonl_records(
            data, anchor=0, path=path, label="codex rollout"
        ):
            if (
                _record_type(record, path=path, where=where, label="codex rollout")
                != "response_item"
            ):
                continue
            payload = record.get("payload")
            if not isinstance(payload, dict):
                raise RefusedError(
                    f"codex rollout {path} has a non-object payload at {where}"
                )
            if payload.get("type") != "message" or payload.get("role") != "user":
                continue
            content = payload.get("content")
            if not isinstance(content, list):
                raise RefusedError(
                    f"codex rollout {path} has no content list at {where}"
                )
            text = _user_text(content, path=path, where=where, label="codex rollout")
            if baseline.marker in text and prompt in text:
                delivered = True
        # Every terminated line in a matching rollout is validated first.
    return delivered


PROMPT_RECEIPT_PREDICATES: dict[str, Callable[[str, PromptReceiptBaseline], bool]] = {
    "pi": pi_prompt_delivered,
    "copilot": copilot_prompt_delivered,
    "codex": codex_prompt_delivered,
}


def confirm_session_prompt_receipt(
    *,
    kind: str,
    tab: str,
    prompt: str,
    baseline: PromptReceiptBaseline,
    timeout_s: float = PROMPT_RECEIPT_TIMEOUT_S,
    poll_interval_s: float = PROMPT_RECEIPT_POLL_INTERVAL_S,
) -> None:
    """Wait for a structured receipt; never resend or read a pane."""
    predicate = PROMPT_RECEIPT_PREDICATES.get(kind)
    if predicate is None:
        raise RefusedError(f"unsupported prompt receipt kind {kind!r}")
    try:
        if _poll_until(lambda: predicate(prompt, baseline), timeout_s, poll_interval_s):
            return
    except RefusedError as exc:
        cause = str(exc)
    else:
        paths = [entry[0] for entry in baseline.files]
        if kind == "codex":
            paths += [
                p
                for p in _codex_rollout_files(llm_backends._codex_real_home())
                if p not in paths
            ]
        missing = [str(path) for path in paths if not path.exists()]
        cause = f"{kind} session record has none matching"
        if missing:
            cause += f"; missing session file(s): {', '.join(missing)}"
        if any(entry[3] for entry in baseline.files):
            cause += "; incomplete tail still pending"
    raise RefusedError(
        f"prompt delivery to tab {tab} cannot be confirmed: {cause}. The "
        "prompt was already submitted and is not being re-sent here; inspect "
        "the tab before relaunching (prompt_unconfirmed).",
        code="prompt_unconfirmed",
        state=QueueState.PROMPT_UNCONFIRMED,
    )


def confirm_agy_prompt_receipt(
    *,
    pane: str,
    tab: str,
    prompt: str,
    workspace: str,
    baseline: tuple[int, tuple[int, int] | None, int],
    timeout_s: float = PROMPT_RECEIPT_TIMEOUT_S,
    poll_interval_s: float = PROMPT_RECEIPT_POLL_INTERVAL_S,
    history_path: Path | None = None,
) -> None:
    """Wait for agy to record the prompt it was handed; never re-send it.

    Confirmation comes from agy's own submission log (see
    :func:`agy_prompt_delivered`), so a wrapped, recoloured or reflowed pane
    echo cannot change the outcome -- and no rendered text is read at all. A
    delivery that cannot be confirmed is a distinct refusal
    (``code="prompt_unconfirmed"``) that says the prompt was already submitted
    and is not being re-sent: a second submission is impossible by construction,
    not by configuration.
    """
    path = history_path or agy_history_path()
    try:
        confirmed = _poll_until(
            lambda: agy_prompt_delivered(prompt, workspace, baseline, path=path),
            timeout_s,
            poll_interval_s,
        )
    except RefusedError as exc:
        # A history read that fails (replaced, shrunk, unrecognised shape) is
        # still a delivery that cannot be confirmed, so it carries the same
        # operator context as a timeout: the prompt was already submitted.
        raise RefusedError(
            f"prompt delivery to tab {tab} (pane {pane}) cannot be confirmed: "
            f"{exc}. The prompt was already submitted and is not being re-sent "
            "here; inspect the tab before relaunching (prompt_unconfirmed).",
            code="prompt_unconfirmed",
            state=QueueState.PROMPT_UNCONFIRMED,
        ) from exc
    if confirmed:
        return
    gained = 0
    complete = 0
    try:
        with path.open("rb") as handle:
            gained = max(0, os.fstat(handle.fileno()).st_size - baseline[0])
            handle.seek(baseline[0])
            complete = handle.read().count(b"\n")
    except OSError:
        pass
    raise RefusedError(
        f"prompt delivery to tab {tab} (pane {pane}) could not be confirmed: "
        f"agy history {path} gained {gained} byte(s) / {complete} complete "
        f"record(s) for {str(Path(workspace).resolve())!r} since byte "
        f"{baseline[0]}, none matching. The prompt was already submitted and is "
        "not being re-sent here; inspect the tab before relaunching "
        "(prompt_unconfirmed).",
        code="prompt_unconfirmed",
        state=QueueState.PROMPT_UNCONFIRMED,
    )


def _looks_like_json_object(text: str) -> bool:
    """Whether ``text`` parses as a JSON object (used only to decide whether
    a missing/unrecognized ``error.code`` is worth a drift warning)."""
    try:
        return isinstance(json.loads(text), dict)
    except (json.JSONDecodeError, ValueError):
        return False


def cmd_launch(args: argparse.Namespace) -> None:
    """Create a tab, start a single-item worker, and hand it its prompt.

    ``--launch-budget N`` publishes the counted-launch cap in the protected
    question-answers area before tab creation (failure refuses the launch); it
    is per slug and survives relaunch. Omitting it leaves the prior cap.
    """
    require_herdr_env(os.environ)
    run = getattr(args, "run", None)
    if run is not None:
        _foreman_call(lambda: foreman_authority.validate_run(run))
    resolve_launch_target(args)
    kind = args.kind
    reasoning_effort = getattr(args, "reasoning_effort", None)
    _validate_reasoning_effort(kind, reasoning_effort)
    # copilot: --session-id belongs on every copilot `agent start` so the
    # launch is nameable for a later --resume=<id>.
    session_id = str(uuid.uuid4()) if kind == "copilot" else None
    handoff_slug = args.slug if args.handoff else None
    check_launchable(slug=args.slug)
    # After check_launchable, before any worktree/tab/pane mutation: the cheap
    # local refusal goes first, and the catalogue read (which spawns a process
    # for agy and copilot) never runs for an item this launch would refuse
    # anyway.
    if args.model and kind in ("pi", "agy", "copilot"):
        try:
            cli_common.validate_pinned_model(kind, args.model)
        except cli_common.ModelCatalogueError as exc:
            state = (
                QueueState.INVALID
                if exc.code == "model_not_in_catalogue"
                else QueueState.PRECONDITION
            )
            raise RefusedError(str(exc), code=exc.code, state=state) from exc

    cwd = args.cwd or os.getcwd()
    writable_roots: list[str] | None = None
    if kind in ("agy", "codex", "copilot"):
        cwd = prepare_worker_worktree(args.slug)
        if kind == "agy":
            check_agy_login()
            prune_agy_trust_entries()
            trust_agy_dir(cwd)
        elif kind == "codex":
            writable_roots = codex_writable_roots()
    elif args.cwd is None:
        cwd = resolve_worker_cwd(args.slug)

    # Built after the worktree resolution: Copilot is told the path launch
    # prepared, so the worker never rebuilds it from the slug.
    label = args.slug
    prompt = worker_prompt(
        args.slug,
        kind=kind,
        handoff=args.handoff,
        worktree=cwd if kind == "copilot" else None,
    )

    if handoff_slug:
        _clear_foreman_capture(handoff_slug)
    if run is not None:
        _foreman_call(lambda: foreman_queue.add(run, [args.slug]))
        _record_coordinator_for_run(run)

    summary = spawn_in_new_tab(
        cwd=cwd,
        label=label,
        prompt=prompt,
        model=args.model,
        kind=kind,
        session_id=session_id,
        writable_roots=writable_roots,
        handoff_slug=handoff_slug,
        launch_slug=args.slug,
        launch_kind="worker",
        launch_budget=getattr(args, "launch_budget", None),
        reasoning_effort=reasoning_effort,
    )
    named_worktree = (
        cwd if kind in ("agy", "codex", "copilot") else _WORKTREE_FROM_RUN_STATUS
    )
    summary["commit_approval"] = _format_commit_approval(
        kind,
        agent=summary["agent"],
        pane=summary["pane"],
        worktree=shlex.quote(named_worktree),
    )
    print(json.dumps(summary))


def cmd_probe(args: argparse.Namespace) -> None:
    """Launch an agent in a scratch tab to confirm readiness and prompt receipt."""
    require_herdr_env(os.environ)
    scratch_dir: str | None = None
    if args.cwd:
        explicit_cwd = Path(args.cwd).resolve()
        if is_inside_git_repo(explicit_cwd):
            raise RefusedError(
                f"probe --cwd cannot be inside a git repository: {args.cwd}"
            )
        cwd = str(explicit_cwd)
    else:
        scratch_dir = tempfile.mkdtemp(prefix="herdr-probe-")
        cwd = scratch_dir

    kind = args.kind
    label = f"probe-{kind}-{uuid.uuid4().hex[:6]}"
    name = agent_name_for(label)
    session_id = str(uuid.uuid4()) if kind == "copilot" else None
    writable_roots = codex_writable_roots() if kind == "codex" else None
    # cwd is not a codex session identity: two probes can share --cwd. The
    # per-invocation marker is what lets a rollout prove which probe it serves.
    marker = uuid.uuid4().hex if kind == "codex" else None
    trivial_prompt = f"{PROBE_PROMPT}\nprobe-token-{marker}" if marker else PROBE_PROMPT

    tab_id: str | None = None
    try:
        if kind == "agy":
            check_agy_login()
            prune_agy_trust_entries()
            agy_workspace_trust.ensure_trusted(cwd)
        created = herdr(build_tab_argv(cwd=cwd, label=label, kind=kind))
        result = created["result"]
        pane = result["root_pane"]["pane_id"]  # type: ignore[index]
        tab_id = result["tab"]["tab_id"]  # type: ignore[index]

        try:
            herdr(
                build_agent_start_argv(
                    name=name,
                    pane=pane,
                    model=args.model,
                    kind=kind,
                    session_id=session_id,
                    writable_roots=writable_roots,
                )
            )
        except RefusedError as exc:
            # Same upgrade as spawn_in_new_tab: an agy startup blocked on the
            # trust dialog surfaces as a distinct reason rather than a generic
            # startup failure.
            raise trust_prompt_refusal(cwd=cwd, kind=kind, exc=exc)
        if kind == "agy":
            agy_baseline = agy_history_baseline()
        else:
            baseline = prompt_receipt_baseline(
                kind=kind,
                name=name,
                session_id=session_id,
                marker=marker,
            )
        herdr(["agent", "prompt", name, trivial_prompt])
        if kind == "agy":
            confirm_agy_prompt_receipt(
                pane=pane,
                tab=tab_id,
                prompt=trivial_prompt,
                workspace=cwd,
                baseline=agy_baseline,
            )
        else:
            confirm_session_prompt_receipt(
                kind=kind,
                tab=tab_id,
                prompt=trivial_prompt,
                baseline=baseline,
            )
        print(f"probe {kind}: PASS")
    except Exception as exc:
        # The probe's contract is PASS/FAIL: it has already closed the scratch
        # tab in ``finally``, so an inner state's recovery (inspect the tab)
        # would point at a closed tab. Flatten to one probe state; the FAIL
        # line above carries the specific cause.
        _die(f"probe {kind}: FAIL ({exc})", state=QueueState.PROBE_FAILED)
    finally:
        if tab_id:
            with contextlib.suppress(RefusedError):
                herdr(["tab", "close", tab_id])
        if scratch_dir is not None:
            shutil.rmtree(scratch_dir, ignore_errors=True)
            if kind == "agy":
                try:
                    agy_workspace_trust.remove_trusted(scratch_dir)
                except Exception as exc:
                    print(
                        failure_contract.redact_markers(
                            f"[herdr_queue_runner] warning: failed to untrust "
                            f"probe dir {scratch_dir}: {exc}",
                            "herdr_queue_runner",
                        ),
                        file=sys.stderr,
                    )


def _foreman_call[Result](call: Callable[[], Result]) -> Result:
    """Run a foreman_authority/foreman_queue call, refusals as RefusedError."""
    try:
        return call()
    except foreman_queue.LedgerError as exc:
        raise RefusedError(str(exc), state=QueueState.STORE_UNREADABLE) from exc
    except (foreman_authority.AuthorityError, foreman_queue.QueueError) as exc:
        raise RefusedError(str(exc)) from exc


def _watch_lock_held(state_path: Path) -> bool:
    """Whether ``state_path``'s watcher lock is held; never creates the lock."""
    path = state_path.with_name(state_path.name + ".lock")
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def _repo_status(root: Path) -> dict[str, object]:
    """One repository's local/remote main refs and CI state."""

    def ref(name: str) -> str | None:
        proc = cli_common.run_git(
            ["rev-parse", "--verify", "--quiet", f"{name}^{{commit}}"], cwd=root
        )
        return proc.stdout.strip() or None if proc and proc.returncode == 0 else None

    try:
        code, _ = ci_status.describe(ci_status.fetch_runs(str(root), "main"))
        ci = {0: "green", 1: "red"}.get(code, "unknown")
    except ci_status.UnknownStatusError:
        ci = "unknown"
    return {
        "path": str(root),
        "main": ref("refs/heads/main"),
        "origin_main": ref("refs/remotes/origin/main"),
        "ci": ci,
    }


def build_run_status(run: str) -> dict[str, object]:
    """The run's live state as JSON, with each item's ``commit_approval``.

    ``commit_approval`` is the launch-style command for that item's live
    worker, or null when no live worker or launch record supplies one.
    """
    members = _foreman_call(lambda: foreman_queue.members(run))
    parked = _foreman_call(lambda: foreman_queue.parked(run))
    names = {agent_name_for(slug) for slug in _foreman_call(foreman_queue.all_members)}
    state_path = _foreman_call(lambda: run_watch_state_path(run))
    items = work_tracker_storage.load_all_items()
    for item in items:
        if (
            not isinstance(item, Mapping)
            or not isinstance(item.get("id"), str)
            or not isinstance(item.get("status"), str)
            or not isinstance(item.get("related_files", []), list)
            or not isinstance(item.get("blocked_by", []), list)
            or any(
                not isinstance(blocker, str) for blocker in item.get("blocked_by", [])
            )
        ):
            raise RefusedError(
                "backlog store holds an unreadable item",
                state=QueueState.STORE_UNREADABLE,
            )
    items = {item["id"]: item for item in items}
    agents = {
        record["name"]: record
        for record in parse_agent_listing_strict(herdr(build_agent_list_argv()))
    }
    import worker_run_metrics

    scan = worker_run_metrics._sendback_events(work_tracker_storage.journal_file())
    if scan is None:
        raise RefusedError(
            "cannot read the send-back journal", state=QueueState.STORE_UNREADABLE
        )
    sendbacks = Counter(event.slug for event in scan[0])
    repos: dict[Path, dict[str, object]] = {}
    rows: list[dict[str, object]] = []
    for slug in members:
        item = items.get(slug)
        if item is None:
            raise RefusedError(
                f"run {run!r} names {slug!r}, not in the backlog store",
                state=QueueState.ITEM_STATE,
            )
        item_repos = resolve_item_repos(item)
        for root in sorted(item_repos):
            if root not in repos:
                repos[root] = _repo_status(root)
        unmet = [
            str(blocker)
            for blocker in item.get("blocked_by", [])
            if not blocker_resolved(items.get(str(blocker)))
        ]
        worktree: str | None = None
        uncommitted: bool | None = None
        candidate = _item_worktree(slug, item_repos)
        if candidate is not None:
            status = cli_common.run_git(
                ["status", "--porcelain", "--untracked-files=all"],
                cwd=candidate,
                env={"GIT_OPTIONAL_LOCKS": "0"},
            )
            if status is None or status.returncode != 0:
                raise RefusedError(
                    f"cannot read worktree status for {slug!r}",
                    state=QueueState.STORE_UNREADABLE,
                )
            worktree, uncommitted = str(candidate), bool(status.stdout.strip())
        live = agents.get(agent_name_for(slug))
        commit_approval: str | None = None
        if live is not None:
            agent = live["name"]
            pane = live.get("pane_id")
            if isinstance(pane, str) and pane.strip():
                record = _ledger_record(pane)
                if record is not None:
                    harness = record.get("worker_harness")
                    if (
                        record.get("agent") == agent
                        and record.get("slug") == slug
                        and isinstance(harness, str)
                        and harness in COMMIT_APPROVAL_STEPS
                    ):
                        named = worktree or _WORKTREE_FROM_RUN_STATUS
                        commit_approval = _format_commit_approval(
                            harness,
                            agent=agent,
                            pane=pane,
                            worktree=shlex.quote(named),
                        )
        rows.append(
            {
                "slug": slug,
                "status": item.get("status"),
                "acceptance_set": bool(item.get("acceptance")),
                "unmet_blockers": unmet,
                "sendbacks": sendbacks.get(slug, 0),
                "park_reason": parked.get(slug),
                "agent": live["name"] if live else None,
                "pane": live.get("pane_id") if live else None,
                "agent_status": live["status"] if live else None,
                "worktree": worktree,
                "uncommitted": uncommitted,
                "commit_approval": commit_approval,
            }
        )
    unassigned = [
        {"agent": name, "pane": record.get("pane_id"), "agent_status": record["status"]}
        for name, record in sorted(agents.items())
        if name not in names
    ]
    return {
        "run": run,
        "watch_lock_held": _watch_lock_held(state_path),
        "repos": [repos[root] for root in sorted(repos)],
        "items": rows,
        "unassigned_workers": unassigned,
    }


def cmd_authority_grant(args: argparse.Namespace) -> None:
    """Write the operator's grant for an unattended run; print it."""
    actions = [part.strip() for part in args.actions.split(",") if part.strip()]
    record = _foreman_call(
        lambda: foreman_authority.grant(
            args.run,
            args.repo,
            actions,
            args.expires,
            cost_cap_total=args.cost_cap_total,
        )
    )
    print(json.dumps(record, indent=2))


def cmd_authority_check(args: argparse.Namespace) -> None:
    """Exit 0 only when the run's grant covers every action for the item.

    A denied check (any :class:`foreman_authority.AuthorityError`: expired,
    expiring, no item, wrong repo, uncovered action, or an unreadable grant
    file) is an answer, not a failure: the reason is printed to stderr and the
    command exits 1 with no failure footer.
    """
    try:
        _foreman_call(lambda: foreman_authority.check(args.run, args.slug, args.action))
    except RefusedError as exc:
        print(
            failure_contract.redact_markers(
                f"[herdr_queue_runner] {exc}", "herdr_queue_runner"
            ),
            file=sys.stderr,
        )
        raise failure_contract.DeclaredResult(1) from exc


def cmd_authority_show(args: argparse.Namespace) -> None:
    """Print the run's grant as JSON, expired or not."""
    print(json.dumps(_foreman_call(lambda: foreman_authority.load(args.run)), indent=2))


def cmd_authority_revoke(args: argparse.Namespace) -> None:
    """Delete the run's grant."""
    path = _foreman_call(lambda: foreman_authority.revoke(args.run))
    print(json.dumps({"revoked": str(path)}))


def cmd_next(args: argparse.Namespace) -> None:
    """Print the run's next picks, deferred, skipped, unresolved and parked items."""
    result = _foreman_call(
        lambda: foreman_queue.next_items(
            args.run, args.repo, args.running, limit=args.max
        )
    )
    print(json.dumps(result, indent=2))


def cmd_park(args: argparse.Namespace) -> None:
    """Record an item as parked in the run's ledger."""
    _foreman_call(lambda: foreman_queue.park(args.run, args.slug, args.reason))


def cmd_unpark(args: argparse.Namespace) -> None:
    """Release a parked item so ``next`` may pick it again."""
    _foreman_call(lambda: foreman_queue.unpark(args.run, args.slug))


def cmd_run_status(args: argparse.Namespace) -> None:
    """Print the run's live state as JSON only (read-only)."""
    print(json.dumps(build_run_status(args.run), indent=2))


def cmd_run_add(args: argparse.Namespace) -> None:
    """Record backlog items as members of a run, in order."""
    _foreman_call(lambda: foreman_queue.add(args.run, args.slug))


def cmd_run_remove(args: argparse.Namespace) -> None:
    """Remove items from a run's membership."""
    _foreman_call(lambda: foreman_queue.remove(args.run, args.slug))


def _add_foreman_parsers(sub: argparse._SubParsersAction) -> None:
    """The unattended-run subcommands: authority, next, park/unpark, run membership and status."""
    authority = sub.add_parser(
        "authority", help="the operator's grant for an unattended foreman run"
    )
    verbs = authority.add_subparsers(dest="verb", required=True)
    grant = verbs.add_parser(
        "grant", help="operator only: write the run's grant (agents are denied)"
    )
    grant.add_argument("--run", required=True, help="the run's name")
    grant.add_argument(
        "--repo", required=True, help="any path in the repository the run covers"
    )
    grant.add_argument(
        "--actions",
        required=True,
        help=f"comma-separated, from: {','.join(foreman_authority.ACTIONS)}",
    )
    grant.add_argument(
        "--expires", required=True, help="ISO timestamp; no offset means local time"
    )
    grant.add_argument(
        "--cost-cap-total",
        type=float,
        required=True,
        help="the run's pi spend cap (USD), for watch --cost-cap-total",
    )
    grant.set_defaults(func=cmd_authority_grant)
    check = verbs.add_parser(
        "check", help="exit 0 only when the grant covers every action for the item"
    )
    check.add_argument("--run", required=True)
    check.add_argument("--slug", required=True)
    check.add_argument(
        "--action",
        required=True,
        nargs="+",
        choices=foreman_authority.ACTIONS,
        help="every action the next step needs",
    )
    check.set_defaults(func=cmd_authority_check)
    show = verbs.add_parser("show", help="print the run's grant as JSON")
    show.add_argument("--run", required=True)
    show.set_defaults(func=cmd_authority_show)
    revoke = verbs.add_parser(
        "revoke", help="operator only: delete the run's grant (agents are denied)"
    )
    revoke.add_argument("--run", required=True)
    revoke.set_defaults(func=cmd_authority_revoke)

    pick = sub.add_parser(
        "next", help="the run's next non-conflicting READY items for one repository"
    )
    pick.add_argument("--run", required=True, help="the run whose park ledger applies")
    pick.add_argument("--repo", required=True, help="any path in the repository")
    pick.add_argument(
        "--running",
        nargs="*",
        default=[],
        help="slugs whose workers are running or parked in this run",
    )
    pick.add_argument("--max", type=int, default=1, help="picks to return")
    pick.set_defaults(func=cmd_next)

    park = sub.add_parser("park", help="record an item as parked in the run")
    park.add_argument("--run", required=True)
    park.add_argument("--slug", required=True)
    park.add_argument("--reason", required=True)
    park.set_defaults(func=cmd_park)
    unpark = sub.add_parser("unpark", help="release a parked item")
    unpark.add_argument("--run", required=True)
    unpark.add_argument("--slug", required=True)
    unpark.set_defaults(func=cmd_unpark)


def _add_worker_arguments(parser: argparse.ArgumentParser) -> None:
    """The worker a grant, answer, approve, gate or progress names."""
    parser.add_argument("agent", help="the worker's herdr agent name")
    parser.add_argument(
        "--expect-pane", required=True, help="the pane this worker is parked in"
    )


def _add_decision_arguments(parser: argparse.ArgumentParser) -> None:
    """How answer and approve name the decision."""
    parser.add_argument(
        "--option",
        help="match a listed option label; for Copilot, an exact schema label or value",
    )
    parser.add_argument("--index", type=int, help="select by 1-based option index")
    parser.add_argument(
        "--other", action="store_true", help="select the free-text escape option"
    )
    parser.add_argument("--text", help="free-text to send (only with --other)")
    parser.add_argument(
        "--settle-s",
        type=float,
        default=5.0,
        help="seconds per wait for a cancellation, the worker's status, or the "
        "pi tool result once the answer is taken (default 5)",
    )
    parser.add_argument(
        "--channel-timeout-s",
        type=_positive_finite,
        default=ANSWER_CHANNEL_TIMEOUT_S,
        help="seconds to wait for pi's question tool to take the answer before "
        "falling back to esc-then-prompt (default 10)",
    )


def _add_approval_arguments(parser: argparse.ArgumentParser) -> None:
    """What grant and approve allow once."""
    parser.add_argument(
        "--class",
        dest="approval_class",
        required=True,
        choices=worker_policy.APPROVAL_CLASSES,
        help="the approval-tier action to allow once",
    )
    parser.add_argument(
        "--worktree",
        help="for --class commit, the real path of the worktree the foreman "
        "reviewed; required, and refused if left as the run-status placeholder",
    )
    parser.add_argument(
        "--frozen-reviewed",
        action="store_true",
        help="for --class commit, acknowledge staged edits to declared frozen "
        "files after review; a malformed declaration is still refused",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser; usage errors carry ``reason=usage`` via the
    contract parser class."""
    parser = failure_contract.ContractArgumentParser(
        script="herdr_queue_runner", description=__doc__
    )
    sub = parser.add_subparsers(dest="command", required=True)

    launch = sub.add_parser("launch", help="start a worker on one backlog item")
    launch.add_argument(
        "--slug", required=True, help="the backlog item the worker runs"
    )
    launch.add_argument(
        "--run",
        help="record the launched item as a member of this foreman run",
    )
    launch.add_argument(
        "--model",
        help=(
            "pinned model; pi/agy/copilot are preflighted against their "
            "catalogues before launch"
        ),
    )
    launch.add_argument(
        "--reasoning-effort",
        choices=COPILOT_REASONING_EFFORTS,
        help="Copilot reasoning effort (default: high)",
    )
    launch.add_argument(
        "--cwd",
        help="working directory for pi (--slug launches default to the item's "
        "repository main checkout; agy, codex and copilot resolve the item's "
        "worktree instead)",
    )
    launch.add_argument(
        "--kind",
        choices=LAUNCH_KINDS,
        help="agent harness (default: the backlog config's default_worker_kind, "
        "else pi; its default_worker_model applies only to that kind)",
    )
    launch.add_argument(
        "--handoff",
        action="store_true",
        help="worker stops after its commit gate and prints the FOREMAN-HANDOFF "
        "line, leaving the landing to the foreman (--slug --kind pi|copilot|agy "
        "only)",
    )
    launch.add_argument(
        "--launch-budget",
        type=_nonnegative_int,
        metavar="N",
        help="number of repo-counted launch commands the worker may run before "
        "each further one needs a foreman approval (class launch); per item, "
        "survives relaunch",
    )
    launch.set_defaults(func=cmd_launch)

    watch = sub.add_parser(
        "watch", help="report the first of N agents that needs attention"
    )
    watch.add_argument("agents", nargs="+", help="agent names to watch")
    watch.add_argument(
        "--prefix", help="also watch agents whose name has this slug-head prefix"
    )
    watch_state = watch.add_mutually_exclusive_group(required=True)
    watch_state.add_argument("--state", help="watch state file")
    watch_state.add_argument(
        "--run", help="the run whose fixed watch-state file to use"
    )
    watch.add_argument(
        "--ack",
        action="append",
        metavar="NAME=SEQ",
        help="acknowledge NAME at SEQ before polling (repeatable)",
    )
    watch.add_argument(
        "--ack-gone",
        action="append",
        metavar="NAME",
        help="acknowledge a gone agent before polling (repeatable)",
    )
    watch.add_argument(
        "--ack-error",
        action="append",
        metavar="TOKEN",
        help="acknowledge a reported Copilot turn failure or worker guard "
        "error before polling (repeatable; pass the report's error ack token "
        "verbatim)",
    )
    watch.add_argument(
        "--grace-s",
        type=float,
        default=WATCH_DEFAULT_GRACE_S,
        help="suppress idle reports for this long after first sight (default 60)",
    )
    watch.add_argument(
        "--timeout-s",
        type=float,
        required=True,
        help="exit 124 after this long with nothing to report",
    )
    watch.add_argument(
        "--poll-s",
        type=float,
        default=WATCH_DEFAULT_POLL_S,
        help="seconds between polls (default 15)",
    )
    watch.add_argument(
        "--strict",
        action="store_true",
        help="reject positional names absent from the first listing",
    )
    watch.add_argument(
        "--cost-cap-agent",
        type=_positive_finite,
        metavar="USD",
        help="alert when a watched pi agent's session cost reaches USD "
        "(pi's price-table estimate, not provider billing)",
    )
    watch.add_argument(
        "--cost-cap-total",
        type=_positive_finite,
        metavar="USD",
        help="alert when every pi session's cost since local midnight reaches USD",
    )
    watch.add_argument(
        "--cost-cap-watched",
        type=_positive_finite,
        metavar="USD",
        help="alert when the summed pi session cost of the watched agents reaches USD "
        "(pi's price-table estimate; pi sessions only, never summed across harnesses)",
    )
    watch.add_argument(
        "--aic-cap-agent",
        type=_positive_finite,
        metavar="AIC",
        help="alert when a watched Copilot agent's session spend reaches AIC",
    )
    watch.add_argument(
        "--aic-cap-watched",
        type=_positive_finite,
        metavar="AIC",
        help="alert when the summed watched Copilot session spend reaches AIC",
    )
    watch.add_argument(
        "--aic-cost-step",
        type=_positive_finite,
        default=1.0,
        metavar="AIC",
        help="an acked AIC over-cap alert re-fires after this much more AIC",
    )
    watch.add_argument(
        "--cost-step",
        type=_positive_finite,
        default=COST_DEFAULT_STEP,
        metavar="USD",
        help="an acked cost alert re-fires after this much more spend (default 1.0)",
    )
    watch.add_argument(
        "--cost-remind-s",
        type=_positive_finite,
        default=COST_DEFAULT_REMIND_S,
        metavar="N",
        help="an acked alert whose spend is not observable (unmeasured, "
        "incomplete, overflow) re-fires after N seconds (default 900)",
    )
    watch.add_argument(
        "--call-cap-agent",
        type=_positive_int,
        metavar="CALLS",
        help="alert when a watched agy agent's recorded-session call count "
        "reaches CALLS (child agy sessions are not counted)",
    )
    watch.add_argument(
        "--call-cap-total",
        type=_positive_int,
        metavar="CALLS",
        help="alert when the aggregate recorded-session calls across watched "
        "agy agents reaches CALLS (child agy sessions are not counted)",
    )
    watch.add_argument(
        "--elapsed-cap-agent",
        type=_positive_finite,
        metavar="SECONDS",
        help="elapsed-time cap (seconds) fallback for a watched agy agent with an unreadable database",
    )
    watch.add_argument(
        "--elapsed-cap-total",
        type=_positive_finite,
        metavar="SECONDS",
        help="aggregate elapsed-time cap (seconds) fallback for watched agy agents with unreadable databases",
    )
    watch.add_argument(
        "--planning-note-usd",
        type=_positive_finite,
        metavar="USD",
        help="report a one-line planning note for a watched pi worker whose session "
        "spend reaches USD with no file written yet (report-only, acked via --ack-cost)",
    )
    watch.add_argument(
        "--compact",
        action="store_true",
        help="print one-line reports without per-agent session paths",
    )
    watch.add_argument(
        "--ack-cost",
        action="append",
        metavar="TOKEN",
        help="acknowledge a cost/call/elapsed/planning alert by the 'ack' token its "
        "report printed (repeatable; needs the cap or flag that produced it)",
    )
    watch.set_defaults(func=cmd_watch)

    answer = sub.add_parser(
        "answer",
        description=inspect.cleandoc(cmd_answer.__doc__ or ""),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help="answer a pi question call or a Copilot ask_user call by option, "
        "index or --other; an unmatched --option or out-of-range --index lists "
        "the option labels",
    )
    _add_worker_arguments(answer)
    _add_decision_arguments(answer)
    answer.set_defaults(func=cmd_answer)

    grant = sub.add_parser(
        "grant",
        description=inspect.cleandoc(cmd_grant.__doc__ or ""),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help="grant a marked worker one approval-tier action (commit, "
        "dependency, outside-write, frozen-edit or launch); exit 3 on "
        "wrong-worker, record-unreadable or frozen-files",
    )
    _add_worker_arguments(grant)
    _add_approval_arguments(grant)
    grant.set_defaults(func=cmd_grant)

    approve = sub.add_parser(
        "approve",
        description=inspect.cleandoc(cmd_approve.__doc__ or ""),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help="grant a worker an approval class, then answer its open question",
    )
    _add_worker_arguments(approve)
    _add_approval_arguments(approve)
    _add_decision_arguments(approve)
    approve.set_defaults(func=cmd_approve)

    handoff = sub.add_parser(
        "handoff",
        description=inspect.cleandoc(cmd_handoff.__doc__ or ""),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help="print a worker's last FOREMAN-HANDOFF line from the record of "
        "the harness it ran as (pi session, copilot events.jsonl, agy "
        "transcript), else its pane; exit 3 on no-line, stale-line (commit "
        "is not the worktree HEAD) or wrong-worker; exit 2 when the agy "
        "transcript cannot be read or a pi session log has a malformed line",
    )
    handoff.add_argument("agent", help="the worker's herdr agent name")
    handoff.add_argument(
        "--expect-pane", required=True, help="the pane this worker runs in"
    )
    handoff.set_defaults(func=cmd_handoff)

    gate = sub.add_parser(
        "gate",
        description=inspect.cleandoc(cmd_gate.__doc__ or ""),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help="print a worker's open question, its options and the report before it from its session record",
    )
    _add_worker_arguments(gate)
    gate.set_defaults(func=cmd_gate)

    progress = sub.add_parser(
        "progress",
        description=inspect.cleandoc(cmd_progress.__doc__ or ""),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help="print a worker's live progress from its session record and worktree",
    )
    _add_worker_arguments(progress)
    progress.add_argument(
        "--last",
        type=_positive_int,
        default=10,
        help="number of recent tool calls to show",
    )
    progress.set_defaults(func=cmd_progress)

    close = sub.add_parser(
        "close",
        help=(
            "close a finished worker's tab (its item closed: done or obe; the agent "
            "idle or done)"
        ),
    )
    close.add_argument("agent", help="the worker's herdr agent name")
    close.add_argument(
        "--expect-pane", required=True, help="the pane this worker runs in"
    )
    close.add_argument(
        "--force",
        action="store_true",
        help="operator override: skip the item-done and agent-status checks "
        "(never the pane, tab or exclusivity checks)",
    )
    close.set_defaults(func=cmd_close)

    probe = sub.add_parser(
        "probe",
        help="verify agent readiness and prompt receipt in a scratch tab",
    )
    probe.add_argument(
        "--kind",
        choices=["pi", "copilot", "agy", "codex"],
        required=True,
        help="agent harness to probe",
    )
    probe.add_argument(
        "--model", help="model passed through to harness after a bare --"
    )
    probe.add_argument("--cwd", help="scratch tab working directory")
    probe.set_defaults(func=cmd_probe)

    status = sub.add_parser("run-status", help="print a run's live state as JSON only")
    status.add_argument("--run", required=True)
    status.set_defaults(func=cmd_run_status)
    run_add = sub.add_parser("run-add", help="record items as members of a run")
    run_add.add_argument("run")
    run_add.add_argument("slug", nargs="+")
    run_add.set_defaults(func=cmd_run_add)
    run_remove = sub.add_parser("run-remove", help="remove items from a run")
    run_remove.add_argument("run")
    run_remove.add_argument("slug", nargs="+")
    run_remove.set_defaults(func=cmd_run_remove)

    _add_foreman_parsers(sub)

    return parser


def _check_answer_selectors(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    """The shared exactly-one-decision rule for ``answer`` and ``approve``."""
    selectors = (
        int(args.option is not None) + int(args.index is not None) + int(args.other)
    )
    if selectors != 1:
        parser.error("pass exactly one of --option, --index, or --other")
    if args.other and not args.text:
        parser.error("--other requires --text")
    if args.text and not args.other:
        parser.error("--text is only valid with --other")


def _run_main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if args.command == "launch":
        try:
            resolve_launch_target(args)
        except RefusedError as exc:
            _die(str(exc), state=exc.state, code=2)
        if args.kind in ("agy", "codex", "copilot") and args.cwd is not None:
            parser.error(f"--kind {args.kind} resolves the worktree; omit --cwd")
        if args.handoff and args.kind not in ("pi", "agy", "copilot"):
            parser.error(
                f"--handoff is pi, agy or copilot only; {args.kind} does not run "
                "the FOREMAN-HANDOFF path"
            )
    if args.command in ("answer", "approve"):
        _check_answer_selectors(parser, args)
    try:
        args.func(args)
    except work_tracker_storage.StoreLoadError as exc:
        _die(str(exc), state=QueueState.STORE_UNREADABLE)
    except RefusedError as exc:
        _die(str(exc), state=exc.state)


def main() -> None:
    """Parse arguments and dispatch; a failure ends stderr with one footer."""
    try:
        failure_contract.run_command(
            "herdr_queue_runner",
            _run_main,
            advice=_ADVICE,
            passthrough=(migration_lock.MigrationLockBusy,),
        )
    except migration_lock.MigrationLockBusy as exc:
        failure_contract.print_migration_lock_refusal(
            "herdr_queue_runner", str(exc), state=exc.state
        )


if __name__ == "__main__":
    main()
