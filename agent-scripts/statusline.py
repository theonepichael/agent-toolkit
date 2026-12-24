#!/usr/bin/env python3
"""Claude Code status line: render the model name and a color-coded context
window usage bar with the used percentage, from the JSON session payload
Claude Code pipes to this script on stdin.

This script is wired into Claude Code via the ``statusLine`` setting in
~/.claude/settings.json. It runs on every assistant message, so it must
stay fast: stdlib-only, no subprocess, no network, nothing beyond stdin
and stdout except one test-only clock override read from the environment
(normal/production use leaves it unset, so the real clock is used) and one
best-effort cache write (see ``Files written``).

Stdin:  JSON session payload from Claude Code's statusline contract —
        ``model.display_name`` and ``context_window.used_percentage``
        drive the left bar; ``rate_limits.five_hour.{used_percentage,
        resets_at}`` (optional) drives a 5-hour quota countdown segment
        appended when present and well-formed.
Stdout: One line, e.g. ``[Opus] ▓▓▓▓░░░░░░ 42%``, with ANSI color wrapping
        only the 10-cell bar (green <70, yellow 70-89, red >=90 on the
        rounded displayed percent) and a trailing reset. When a valid
        ``rate_limits.five_hour`` is present, a ``5h: <colored %> (resets
        in <countdown>)`` segment is appended after a ``" | "`` separator.
        Always compact, never padded to the terminal width — Claude Code's
        reported ``COLUMNS`` reflects the raw terminal size, not the actual
        width its own TUI renders the status-line row at (confirmed: a
        fullscreen session with a session-name badge showing truncates a
        COLUMNS-padded line well short of the reported width), so COLUMNS
        is not used for layout. Always emitted (including 0%) except when
        stdin is empty, not valid JSON, or parses to a non-dict — those
        cases print nothing.
Flags:  none.
Env vars: ``AGENT_TOOLKIT_STATUSLINE_NOW`` — test-only epoch-seconds float
        that freezes the 5-hour countdown clock; absent, empty, malformed or
        non-finite values are ignored. Documented here because an inherited
        value can change production output too.
Files written: ``$XDG_CACHE_HOME/agent-toolkit/claude-rate-limit.json``
        (default ``~/.cache/agent-toolkit/...``) — a best-effort cache of
        the latest ``rate_limits.five_hour``, written only when a
        well-formed value is present; a write failure is silent and never
        changes the rendered line or the exit-0 contract. Files read: none.
Exit codes: 0 (always succeeds; failures produce empty output, never a
nonzero exit or a traceback).
"""

import json
import math
import os
import sys
import time
from pathlib import Path

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "none"

GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
RESET = "\033[0m"

BAR_WIDTH = 10
GREEN_MAX = 70.0
YELLOW_MAX = 90.0


def _bar(pct: float) -> tuple[str, int, int]:
    """Return ``(color_code, filled_cells, displayed_percent)`` for a
    clamped percentage in [0.0, 100.0]. Color is chosen from the rounded
    displayed integer so the color never contradicts the printed number
    (e.g. 69.6 displays ``70%`` and colors yellow, not green). Fill is
    one cell per 10 points via ``round``, capped at 9 whenever ``pct``
    is below 100 so the bar never reads as full before the account is
    actually at 100% (99% -> 9 cells)."""
    displayed = round(pct)
    if displayed < GREEN_MAX:
        color = GREEN
    elif displayed < YELLOW_MAX:
        color = YELLOW
    else:
        color = RED
    filled = round(pct / 10)
    if pct < 100:
        filled = min(BAR_WIDTH - 1, filled)
    filled = min(BAR_WIDTH, filled)
    return color, filled, displayed


def _format_countdown(seconds_remaining: float) -> str:
    """Format seconds remaining until reset as ``Hh Mm`` when there is at
    least one hour, else just ``Mm``. Floors at zero (a past ``resets_at``
    renders ``0m``, never negative) and truncates minutes with floor
    division so a minute is never rounded up (3599.9s -> ``59m``, not
    ``1h0m``)."""
    total_seconds = max(0.0, seconds_remaining)
    total_minutes = int(total_seconds // 60)
    hours, minutes = divmod(total_minutes, 60)
    if hours > 0:
        return f"{hours}h{minutes}m"
    return f"{minutes}m"


def _now_from_env() -> float | None:
    """Return the test-only ``AGENT_TOOLKIT_STATUSLINE_NOW`` override, or
    ``None`` when absent or unusable. Guard the empty/absent value before
    calling ``float`` (``float(None)`` raises ``TypeError``); conversion
    errors are caught defensively, and over-large decimal strings simply
    parse to ``inf`` and are rejected by ``isfinite`` below. Bad values
    degrade to the caller's real-clock default, so this stays total and
    never breaks the script's exit-0 contract."""
    raw = os.environ.get("AGENT_TOOLKIT_STATUSLINE_NOW")
    if not raw:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _render_rate_limit(payload: object, now: float | None = None) -> str:
    """Render the right-side 5-hour quota countdown segment from a parsed
    payload dict, or an empty string when ``rate_limits.five_hour`` is
    absent or any required field is unusable. Mirrors ``_render``'s
    defend-every-level pattern: every missing or wrong-typed level degrades
    to ``""``. ``now`` defaults to ``time.time()`` at call time; ``main()``
    passes the test-only override when one is set, and tests pass it for
    deterministic countdown assertions."""
    if not isinstance(payload, dict):
        return ""
    rate_limits = payload.get("rate_limits")
    if not isinstance(rate_limits, dict):
        return ""
    five_hour = rate_limits.get("five_hour")
    if not isinstance(five_hour, dict):
        return ""

    raw_pct = five_hour.get("used_percentage")
    if isinstance(raw_pct, bool):
        return ""
    try:
        pct = float(raw_pct)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(pct):
        return ""
    pct = max(0.0, min(100.0, pct))

    raw_resets = five_hour.get("resets_at")
    if isinstance(raw_resets, bool):
        return ""
    try:
        resets_at = float(raw_resets)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(resets_at):
        return ""

    if now is None:
        now = time.time()
    displayed = round(pct)
    if displayed < GREEN_MAX:
        color = GREEN
    elif displayed < YELLOW_MAX:
        color = YELLOW
    else:
        color = RED
    remaining = resets_at - now
    # A past reset still renders 0m (even when the subtraction underflows to
    # -inf); only +inf/NaN would break _format_countdown's int conversion.
    if math.isnan(remaining) or remaining == math.inf:
        return ""
    countdown = _format_countdown(remaining)
    return f"5h: {color}{displayed}%{RESET} (resets in {countdown})"


def _combine_segments(left: str, right: str) -> str:
    """Combine the rendered left and right segments with a compact ``" | "``
    separator, or return ``left`` unchanged when ``right`` is empty
    (degraded 5h segment). Never pads to any terminal width: Claude Code's
    reported terminal size is not a reliable proxy for the width its own
    TUI actually renders the status-line row at, so attempting
    right-alignment risks silent truncation there instead."""
    if right == "":
        return left
    return f"{left} | {right}"


def _render(payload: object) -> str:
    """Render the status line from a parsed payload dict, or an empty
    string when the payload isn't a dict (top-level parse failure is
    handled by the caller). Never raises on malformed shapes — every
    missing or wrong-typed field degrades to a safe default."""
    if not isinstance(payload, dict):
        return ""

    name: str | None = None
    model = payload.get("model")
    if isinstance(model, dict):
        candidate = model.get("display_name")
        if isinstance(candidate, str) and candidate.strip():
            name = candidate

    raw_pct: object = 0.0
    context_window = payload.get("context_window")
    if isinstance(context_window, dict):
        raw_pct = context_window.get("used_percentage", 0.0)

    pct = 0.0
    if isinstance(raw_pct, bool):
        pct = 0.0
    else:
        try:
            value = float(raw_pct)
        except (TypeError, ValueError):
            pct = 0.0
        else:
            pct = value if math.isfinite(value) else 0.0
    pct = max(0.0, min(100.0, pct))

    color, filled, display = _bar(pct)
    empty = BAR_WIDTH - filled
    bar = f"{color}{'▓' * filled}{'░' * empty}{RESET}"
    prefix = f"[{name}] " if name is not None else ""
    return f"{prefix}{bar} {display}%"


def _sidecar_payload(payload: object, now: float) -> dict[str, float] | None:
    """Extract the clamped ``rate_limits.five_hour`` values for the sidecar,
    or ``None`` when absent or unusable. Mirrors ``_render_rate_limit``'s
    defend-every-level parsing and clamps the percentage identically, so the
    saved value never disagrees with the rendered segment. ``now`` is the
    epoch-seconds clock (real, or the test override) stamped as
    ``saved_at``."""
    if not isinstance(payload, dict):
        return None
    rate_limits = payload.get("rate_limits")
    if not isinstance(rate_limits, dict):
        return None
    five_hour = rate_limits.get("five_hour")
    if not isinstance(five_hour, dict):
        return None

    raw_pct = five_hour.get("used_percentage")
    if isinstance(raw_pct, bool):
        return None
    try:
        pct = float(raw_pct)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(pct):
        return None
    pct = max(0.0, min(100.0, pct))

    raw_resets = five_hour.get("resets_at")
    if isinstance(raw_resets, bool):
        return None
    try:
        resets_at = float(raw_resets)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(resets_at):
        return None

    return {"used_percentage": pct, "resets_at": resets_at, "saved_at": now}


def claude_sidecar_path() -> Path:
    """The claude quota sidecar path: ``$XDG_CACHE_HOME`` or ``~/.cache``."""
    cache = os.environ.get("XDG_CACHE_HOME")
    base = (
        Path(cache) if cache and Path(cache).is_absolute() else Path.home() / ".cache"
    )
    return base / "agent-toolkit" / "claude-rate-limit.json"


def _write_sidecar(record: dict[str, float]) -> None:
    """Write the sidecar record best-effort; never raises, never changes
    output or exit code. A cache, not durable state: a torn or malformed
    read degrades to ``"unknown"`` in quota_status, so no fsync is needed."""
    try:
        path = claude_sidecar_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record), encoding="utf-8")
    except Exception:  # noqa: BLE001 — a cache write must never fail the line
        return


def main() -> None:
    """Read stdin, parse the payload, print the rendered line, write the
    quota sidecar when a well-formed value is present, and exit 0 — never
    raising, regardless of what stdin contained."""
    try:
        text = sys.stdin.read()
        payload = json.loads(text)
    except Exception:
        sys.exit(0)
    now = _now_from_env()
    left = _render(payload)
    right = _render_rate_limit(payload, now=now)
    line = _combine_segments(left, right)
    if line:
        sys.stdout.write(line + "\n")
    record = _sidecar_payload(payload, time.time())
    if record is not None:
        _write_sidecar(record)
    sys.exit(0)


if __name__ == "__main__":
    main()
