#!/usr/bin/env python3
"""Claude Code UserPromptSubmit hook: stop one prompt that would resend a
large context whose prompt cache has certainly expired.

Reads the hook input (JSON on stdin), then the end of the session
transcript it names, and looks at the last main-session API call's usage.
When at least ``STALE_CACHE_MIN_TOKENS`` of that call's context was cached
and the cache has certainly expired -- more than an hour idle, or more than
five minutes after a call that rebuilt that much at the 5-minute TTL -- it
prints a ``{"decision": "block"}`` object. Claude Code then keeps the prompt
in the input box, so the user can ``/compact`` or ``/clear`` first, or press
Enter to send it anyway: the next prompt for the same cached call is
allowed. A queued background-task report -- a prompt whose text starts with
Claude Code's ``<task-notification>`` tag -- has no input box: Claude Code
drops a blocked report instead of keeping it, so it is let through too,
without using that one-block allowance. The tag match is structural (the
leading tag plus a boundary after its name); if Claude Code changes that
report format, reports read as typed prompts again. A prompt with no readable
text allows with the diagnostic below, so a changed input shape shows up. It
never blocks on its own failure; an unreadable input or an unrecognised
transcript shape allows the prompt with a one-line ``systemMessage``.

Usage:
    stale_cache_check.py [--quiet | --verbose] < hook-input.json

Flags: --quiet/-q, --verbose/-v.
Env vars: STALE_CACHE_CHECK (``0`` disables the check),
STALE_CACHE_MIN_TOKENS (cached-token threshold, default 200000),
STALE_CACHE_STATE_DIR (where already-warned calls are recorded, default
``<tempdir>/agent-toolkit-stale-cache-<uid>``).
Files read: the hook input's ``transcript_path`` (its last 4 MB).
Files written: one empty marker per warned call under STALE_CACHE_STATE_DIR.
Exit codes: 0 always (the decision is in the JSON on stdout).

Requires Python 3.12+.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TextIO

import cli_common

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
# Its markers live in a per-user temp directory, not the toolkit home.
TOOLKIT_DATA = "none"

TAIL_BYTES = 4 * 1024 * 1024
DEFAULT_MIN_TOKENS = 200_000
LONGEST_TTL = timedelta(hours=1)
SHORT_TTL = timedelta(minutes=5)
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]+")
# Claude Code's queued background-task report opens with this tag; requiring
# a boundary after the name keeps a typed "<task-notification-example>" from
# matching.
_TASK_REPORT_TAG = re.compile(r"<task-notification(?=[>\s/]|$)")


class Unrecognised(Exception):
    """The input or transcript has a shape this check does not understand."""


@dataclass(frozen=True)
class Snapshot:
    """The last main-session API call in the transcript tail."""

    message_id: str
    at: datetime
    cached: int
    written_5m: int


def _int_field(usage: dict[str, object], key: str) -> int:
    value = usage.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise Unrecognised(f"usage.{key} is not an integer")
    return value


def _snapshot(entry: dict[str, object]) -> Snapshot:
    message = entry["message"]
    assert isinstance(message, dict)
    usage = message["usage"]
    assert isinstance(usage, dict)
    message_id = message.get("id")
    if not isinstance(message_id, str) or not _SAFE_ID.fullmatch(message_id):
        raise Unrecognised("assistant message has no usable id")
    stamp = entry.get("timestamp")
    try:
        at = datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
    except ValueError:
        at = None
    if at is None or at.tzinfo is None:
        raise Unrecognised("assistant timestamp is not a zoned ISO time")
    split = usage.get("cache_creation")
    written_5m = 0
    if split is not None:
        if not isinstance(split, dict):
            raise Unrecognised("usage.cache_creation is not an object")
        written_5m = split.get("ephemeral_5m_input_tokens", 0)
        if not isinstance(written_5m, int) or isinstance(written_5m, bool):
            raise Unrecognised("ephemeral_5m_input_tokens is not an integer")
    _int_field(usage, "input_tokens")
    cached = _int_field(usage, "cache_read_input_tokens") + _int_field(
        usage, "cache_creation_input_tokens"
    )
    try:
        at = at.astimezone(UTC)
    except OverflowError:
        raise Unrecognised("assistant timestamp is out of range") from None
    return Snapshot(message_id, at, cached, written_5m)


def read_snapshot(transcript: Path) -> Snapshot | None:
    """The last main-session call in the transcript's tail, or None when the
    whole transcript holds none yet. Raises :class:`Unrecognised` when the
    tail cannot be trusted to answer."""
    try:
        mode = transcript.stat().st_mode
    except FileNotFoundError:
        return None  # a first prompt: Claude Code has not written it yet
    if not stat.S_ISREG(mode):
        raise Unrecognised("transcript_path is not a regular file")
    with transcript.open("rb") as f:
        size = f.seek(0, os.SEEK_END)
        start = max(0, size - TAIL_BYTES)
        f.seek(start)
        chunk = f.read(size - start)
    # Split on newline bytes only: JSONL records end at "\n", while
    # str.splitlines() would also split inside strings at U+2028 and the like.
    lines = chunk.split(b"\n")
    if start > 0 and lines:
        lines = lines[1:]  # begins mid-line
    entries: list[dict[str, object]] = []
    for index, raw in enumerate(lines):
        if not raw.strip():
            continue
        try:
            entry = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            if index == len(lines) - 1:
                continue  # a write still in progress
            raise Unrecognised("transcript has an unparseable line") from None
        if not isinstance(entry, dict):
            raise Unrecognised("transcript line is not a JSON object")
        entries.append(entry)
    for entry in reversed(entries):
        if entry.get("type") != "assistant" or entry.get("isSidechain"):
            continue
        # The newest main-session call decides: an older row is never used
        # in place of a newer one the check cannot read.
        message = entry.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
            raise Unrecognised("assistant lines carry no usage")
        return _snapshot(entry)
    if entries and not any("type" in entry for entry in entries):
        raise Unrecognised("transcript lines have no type")
    if start > 0:
        raise Unrecognised("no assistant call in the last 4 MB")
    return None


def is_cold(snapshot: Snapshot, now: datetime, min_tokens: int) -> bool:
    """Whether the snapshot's cache has certainly expired, on a large context."""
    if snapshot.cached < min_tokens:
        return False
    idle = now - snapshot.at
    if idle > LONGEST_TTL:
        return True
    return idle > SHORT_TTL and snapshot.written_5m >= min_tokens


def claim(state_dir: Path, session_id: str, message_id: str) -> bool:
    """Record that this call was warned about; False if it already was."""
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        fd = os.open(
            state_dir / f"{session_id}.{message_id}",
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o600,
        )
    except FileExistsError:
        return False
    os.close(fd)
    return True


def _state_dir() -> Path:
    configured = os.environ.get("STALE_CACHE_STATE_DIR")
    if configured:
        return Path(configured)
    return Path(tempfile.gettempdir()) / f"agent-toolkit-stale-cache-{os.getuid()}"


def _min_tokens() -> int:
    raw = os.environ.get("STALE_CACHE_MIN_TOKENS")
    if raw is None:
        return DEFAULT_MIN_TOKENS
    try:
        value = int(raw)
    except ValueError:
        raise Unrecognised("STALE_CACHE_MIN_TOKENS is not an integer") from None
    if value < 1:
        raise Unrecognised("STALE_CACHE_MIN_TOKENS must be positive")
    return value


def _idle_text(idle: timedelta) -> str:
    minutes = int(idle.total_seconds() // 60)
    if minutes < 120:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60} min"


def _is_task_report(prompt: object) -> bool:
    """Whether the prompt is a queued background-task report (Claude Code's
    leading ``<task-notification>`` tag). Raises :class:`Unrecognised` for a
    prompt the check cannot read as text, so a changed shape shows up."""
    if not isinstance(prompt, str):
        raise Unrecognised("hook input has no prompt text")
    return _TASK_REPORT_TAG.match(prompt.lstrip()) is not None


def _evaluate(hook_input: object, now: datetime) -> tuple[Snapshot, timedelta] | None:
    """The cold snapshot to warn about, or None. Raises :class:`Unrecognised`
    (or ``OSError``) when the check cannot trust what it read."""
    if not isinstance(hook_input, dict):
        raise Unrecognised("hook input is not a JSON object")
    session_id = hook_input.get("session_id")
    transcript = hook_input.get("transcript_path")
    if not isinstance(session_id, str) or not _SAFE_ID.fullmatch(session_id):
        raise Unrecognised("hook input has no usable session_id")
    if not isinstance(transcript, str) or not transcript:
        raise Unrecognised("hook input has no transcript_path")
    min_tokens = _min_tokens()
    snapshot = read_snapshot(Path(transcript))
    if snapshot is None or not is_cold(snapshot, now, min_tokens):
        return None
    if _is_task_report(hook_input.get("prompt")):
        return None
    if not claim(_state_dir(), session_id, snapshot.message_id):
        return None
    return snapshot, now - snapshot.at


def _diagnostic(exc: BaseException) -> dict[str, str]:
    what = str(exc) if isinstance(exc, Unrecognised) else repr(exc)
    return {"systemMessage": f"stale-cache check: {what} -- prompt allowed"}


def decide(hook_input: object, now: datetime) -> dict[str, str] | None:
    """The JSON object to print for this hook input, or None to stay silent."""
    try:
        cold = _evaluate(hook_input, now)
    except Exception as exc:  # noqa: BLE001 -- a hook failure must never block
        return _diagnostic(exc)
    if cold is None:
        return None
    snapshot, idle = cold
    return {
        "decision": "block",
        "reason": (
            f"Paused: this session has been idle {_idle_text(idle)}, so its "
            "prompt cache has expired. Sending now resends about "
            f"{snapshot.cached:,} tokens of context without the cache. Run "
            "/compact or /clear first, or press Enter to send the prompt "
            "anyway."
        ),
    }


def main(
    argv: list[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    now: datetime | None = None,
) -> int:
    """Read the hook input, print the decision (if any), and return 0."""
    parser = argparse.ArgumentParser(
        description="Claude Code UserPromptSubmit hook: block one prompt that "
        "would resend a large context whose prompt cache has expired."
    )
    cli_common.add_verbosity_args(parser)
    parser.parse_args(argv)
    if os.environ.get("STALE_CACHE_CHECK") == "0":
        return 0
    try:
        hook_input: object = json.loads((stdin or sys.stdin).read())
    except Exception as exc:  # noqa: BLE001 -- a hook failure must never block
        result: dict[str, str] | None = _diagnostic(
            Unrecognised(f"hook input is not readable JSON ({type(exc).__name__})")
        )
    else:
        result = decide(hook_input, now or datetime.now(UTC))
    if result is not None:
        (stdout or sys.stdout).write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
