#!/usr/bin/env python3
"""copilot_author_model.py — the model a Copilot CLI session is routed to.

Copilot never tells its own agent which model it is running: the shell tool's
environment carries `COPILOT_AGENT_SESSION_ID` and no model variable, while
the session's own `events.jsonl` records a `session.usage_record` event for
every API call, whose `data.usage.model` names the model that call ran on.
This prints the latest one, which is the `--author-model` value a review needs
so its reviewer is never the author's own model family
(`adversarial_review.py --author-model`).

A `--model auto` session is the case that needs it: Copilot routes `auto` at
session start (`session.auto_mode_resolved`) and can re-route it mid-session,
so "auto" is not a model id and excludes no reviewer.

Three event types can name the model, and the last one in the file wins, so a
re-route or a user pinning a model later is followed: `session.usage_record`
(`data.usage.model`, every API call), `session.auto_mode_resolved`
(`data.chosenModel`, written when routing is decided — before that turn's call,
which is why a first-turn auto session needs it), and `session.start`
(`data.selectedModel`, the pinned id at launch, skipped when it reads `auto`).
Reading only `session.usage_record` would answer nothing on the first turn of
a fresh session, observed 2026-12-07: the current turn's record is appended
after its shell tool call runs.

Finding the file is not this script's job: `herdr_queue_runner` already
resolves a Copilot session id to its `events.jsonl` (same blank/`.`/`..`/
separator guard, `None` when unreadable), and this reuses it rather than
carrying a second copy of that path logic.

Usage:
    copilot_author_model.py          # print the routed model

Flags: --help.
Env vars: COPILOT_AGENT_SESSION_ID (required, this session's own id, exported
to the shell tool).
Files read: ~/.copilot/session-state/<session id>/events.jsonl.
Files written: none.
Exit codes: 0 the model was printed; 1 unresolved (no session id, no readable
event file, no model recorded yet), with the reason line and a failure-contract
footer naming `unresolved` on stderr; 2 bad usage.

Requires Python 3.12+; standard library only.
"""

from __future__ import annotations

import json
import os
import sys
from enum import StrEnum
from functools import partial
from pathlib import Path

import failure_contract
import herdr_queue_runner

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "none"

USAGE_EVENT = "session.usage_record"
AUTO_RESOLVED_EVENT = "session.auto_mode_resolved"
SESSION_START_EVENT = "session.start"
MODEL_EVENTS = (USAGE_EVENT, AUTO_RESOLVED_EVENT, SESSION_START_EVENT)
AUTO = "auto"
"""What Copilot's own records call the routing mode, never a model id."""


class ResolutionError(LookupError):
    """The session's routed model could not be resolved, and why."""


class ResolutionState(StrEnum):
    """Why this session's routed model could not be resolved."""

    UNRESOLVED = "unresolved"


_ADVICE: dict[ResolutionState | failure_contract.SharedState, str] = {
    ResolutionState.UNRESOLVED: "drop --author-model and state author family unknown",
    failure_contract.SharedState.USAGE: "run it with --help, correct the arguments, then rerun",
    failure_contract.SharedState.INTERRUPTED: "rerun unless it was deliberate",
    failure_contract.SharedState.UNCLASSIFIED: "stop and report the error above",
}


def session_events_file() -> Path:
    """This session's own event log, via herdr_queue_runner's resolver."""
    session_id = os.environ.get("COPILOT_AGENT_SESSION_ID", "")
    if not session_id.strip():
        raise ResolutionError("COPILOT_AGENT_SESSION_ID is not set")
    events = herdr_queue_runner.copilot_events_file(session_id)
    if events is None:
        raise ResolutionError(
            f"no readable events.jsonl for {session_id!r} under "
            f"{herdr_queue_runner.copilot_session_dir()}"
        )
    return events


def _record_model(record: dict[str, object]) -> str | None:
    """The model id one event record names, or None when it names none.

    Every shape is checked for a dict before reading into it: these files are
    appended to by a live process, so a truncated or foreign record is normal
    traffic, not an error. ``auto`` is the routing mode, never an id — passing
    it as ``--author-model`` would exclude nothing while looking like it did.
    """
    kind = record.get("type")
    data = record.get("data")
    if not isinstance(data, dict):
        return None
    model: object = None
    if kind == USAGE_EVENT:
        usage = data.get("usage")
        model = usage.get("model") if isinstance(usage, dict) else None
    elif kind == AUTO_RESOLVED_EVENT:
        model = data.get("chosenModel")
    elif kind == SESSION_START_EVENT:
        model = data.get("selectedModel")
    if not isinstance(model, str):
        return None
    ident = model.strip()
    return None if not ident or ident == AUTO else ident


def last_routed_model(path: Path) -> str:
    """``path``'s latest model id, or raise why it has none.

    One streaming pass with a substring pre-filter: a busy session's log runs
    to tens of megabytes, most of it prose and tool output that never parses,
    and the last model-bearing record is what matters (routing can change
    mid-session). Malformed, truncated and model-less records are skipped, not
    fatal.
    """
    found: str | None = None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if not any(event in line for event in MODEL_EVENTS):
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                model = _record_model(record)
                if model is not None:
                    found = model
    except OSError as exc:
        raise ResolutionError(f"cannot read {path}: {exc}") from exc
    except ValueError as exc:
        # A path the OS refuses outright (an embedded NUL, say) is still a
        # failure to resolve, not a traceback.
        raise ResolutionError(f"cannot read {path}: {exc}") from exc
    if found is None:
        raise ResolutionError(f"no routed model recorded in {path}")
    return found


def main(argv: list[str] | None = None) -> int:
    """Print this session's routed model, or raise the unresolved failure."""
    parser = failure_contract.ContractArgumentParser(
        prog="copilot_author_model",
        script="copilot_author_model",
        description="Print the model this Copilot CLI session is routed to, "
        "for --author-model.",
    )
    parser.parse_args(argv)
    try:
        print(last_routed_model(session_events_file()))
    except ResolutionError as exc:
        print(
            failure_contract.redact_markers(
                f"copilot_author_model: {exc}", "copilot_author_model"
            ),
            file=sys.stderr,
        )
        raise failure_contract.FailureExit(1, ResolutionState.UNRESOLVED) from None
    return 0


def _cli(argv: list[str] | None = None) -> None:
    """CLI entry: :func:`main` under the failure-contract wrapper."""
    failure_contract.run_command(
        "copilot_author_model", partial(main, argv), advice=_ADVICE
    )


if __name__ == "__main__":
    _cli()
