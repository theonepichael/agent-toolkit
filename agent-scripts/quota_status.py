#!/usr/bin/env python3
"""quota_status.py — report every harness's account quota as one JSON shape.

Reads each supported harness's machine-readable quota source once and prints a
single JSON object to stdout, keyed by harness (``agy``, ``codex``,
``copilot``, ``claude``, ``opencode``, ``pi``). Each value is either a list of
bucket objects or the string ``"unknown"``. A bucket object is exactly::

    {"pool": <string>, "window": <string|null>, "percent_used": <float|null>,
     "resets_at": <ISO8601 string|null>, "credits": <string|null>}

``null`` means "unknown/not applicable" for that field. ``"unknown"`` means the
harness has no on-demand machine source (copilot, opencode, pi, and claude
when its sidecar is absent or stale) or its recognized source produced zero
buckets. A recognized source whose output shape the adapter cannot map is a
classified format-changed failure, never a silently reported ``"unknown"`` and
never a guessed percentage. No account identifier, token, credit id/title,
plan name, or vendor prose is ever printed.

Sources (probed, read-only, no model calls): ``agy usage --json``
(``command.data.groups[].buckets[]``); codex ``app-server --stdio`` JSON-RPC
``account/rateLimits/read`` (``rateLimits.primary``/``secondary`` windows and
``credits.balance``); claude via a statusline sidecar (see ``statusline.py``).
Copilot's ``account.getQuota`` is named in its npm SDK schema but a live
``copilot --acp`` probe returned ``Method not found`` and no CLI subcommand
exposes it, so copilot reports ``"unknown"``. opencode's ``stats`` is usage
history, not a quota window, and pi's ``after_provider_response`` headers fire
only during a live model call, so both report ``"unknown"``.

Flags: none (``--help`` only).
Env vars: ``XDG_CACHE_HOME`` — base for the claude sidecar path (default
``~/.cache``).
Files read: the claude statusline sidecar at
``$XDG_CACHE_HOME/agent-toolkit/claude-rate-limit.json``.
Files written: none.
Exit codes: 0 success (including ``"unknown"`` results); 2 classified failure
with a failure-contract footer naming ``agy-format-changed`` or
``codex-format-changed``; 1 unexpected error via the wrapper.

Requires Python 3.12+.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import NoReturn

import cli_common
import failure_contract

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "none"

HARNESSES: tuple[str, ...] = ("agy", "codex", "copilot", "claude", "opencode", "pi")

_AGY_USAGE = ["agy", "usage", "--json"]
_CODEX_APP_SERVER = ["codex", "app-server", "--stdio"]
_CODEX_TIMEOUT_S = 15.0
_AGY_TIMEOUT_S = 30.0

_POOL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_CREDITS_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")

# ``datetime.fromtimestamp``'s ceiling (9999-12-31T23:59:59Z). An epoch beyond
# this cannot be serialized to an ISO timestamp; it is rejected at parse time
# so neither the CLI serializer nor the cooldown consult can overflow on it.
_MAX_EPOCH = 253402300799.0

# The claude sidecar's sample is stale once it predates its own five-hour
# window: a used_percentage saved more than one window ago no longer describes
# current usage even if its resets_at is still in the future.
_CLAUDE_STALE_SECONDS = 5 * 3600


class QuotaState(StrEnum):
    """Failure states for quota_status's CLI boundary."""

    AGY_FORMAT_CHANGED = "agy-format-changed"
    CODEX_FORMAT_CHANGED = "codex-format-changed"


class QuotaFormatError(Exception):
    """A vendor quota source answered with a shape the adapter cannot map.

    The single signal for every recognized-but-unmappable output — a wrong
    type, a wrong value, a missing required field, or invalid JSON. Distinct
    from ``None`` ("unknown": the source did not answer), and raised only
    from the adapter functions, never as a ``FailureExit``/``SystemExit`` so
    a library caller can catch it plainly."""


_ADVICE: dict[QuotaState | failure_contract.SharedState, str] = {
    QuotaState.AGY_FORMAT_CHANGED: (
        "report that agy usage --json no longer matches its known shape, "
        "re-probe it once, and stop — never infer quota from the new shape"
    ),
    QuotaState.CODEX_FORMAT_CHANGED: (
        "report that codex app-server account/rateLimits/read no longer "
        "matches its known shape, re-probe it once, and stop — never infer "
        "quota from the new shape"
    ),
    failure_contract.SharedState.USAGE: (
        "run it with --help, correct the arguments, then rerun"
    ),
    failure_contract.SharedState.INTERRUPTED: "rerun unless it was deliberate",
    failure_contract.SharedState.UNCLASSIFIED: "stop and report the error above",
}

_FORMAT_STATE: dict[str, QuotaState] = {
    "agy": QuotaState.AGY_FORMAT_CHANGED,
    "codex": QuotaState.CODEX_FORMAT_CHANGED,
}


def _fail(message: str, state: QuotaState | failure_contract.SharedState) -> NoReturn:
    print(failure_contract.redact_markers(message, "quota_status"), file=sys.stderr)
    raise failure_contract.FailureExit(2, state)


def _iso(epoch: float | None) -> str | None:
    """Format an epoch-seconds value as an ISO 8601 UTC string, or None.

    Defensive: an unrepresentable epoch (beyond ``datetime.fromtimestamp``'s
    range) returns None rather than raising, though parse-time validation via
    :func:`_finite_epoch` should already have rejected it."""
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(epoch, tz=UTC).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


def _finite(value: object) -> float | None:
    """Return ``value`` as a finite float, or None for bool/non-number/non-finite.

    Accepts only real numbers (int/float); a string such as ``"0.5"`` is a
    wrong-typed value and is rejected, never coerced. An integer too large
    to represent as a float (``float()`` raises ``OverflowError``) is also
    rejected."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except OverflowError:
        return None
    return result if math.isfinite(result) else None


def _finite_epoch(value: object) -> float | None:
    """Return ``value`` as a finite, datetime-representable epoch, or None."""
    result = _finite(value)
    if result is None or result < -_MAX_EPOCH or result > _MAX_EPOCH:
        return None
    return result


def _bucket(
    pool: str,
    window: str | None,
    percent_used: float | None,
    resets_at: float | None,
    credits: str | None,
) -> dict[str, object]:
    return {
        "pool": pool,
        "window": window,
        "percent_used": percent_used,
        "resets_at": resets_at,  # epoch seconds; serialized to ISO at output
        "credits": credits,
    }


def _serialize(bucket: dict[str, object]) -> dict[str, object]:
    """Return the output form of one bucket (epoch ``resets_at`` → ISO)."""
    return {
        "pool": bucket["pool"],
        "window": bucket["window"],
        "percent_used": bucket["percent_used"],
        "resets_at": _iso(
            bucket["resets_at"]
            if isinstance(bucket["resets_at"], (int, float))
            else None
        ),
        "credits": bucket["credits"],
    }


# ── agy adapter ──────────────────────────────────────────────────────────


def _read_agy(
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[dict[str, object]] | None:
    """Return agy's quota buckets, None (unknown), or raise QuotaFormatError.

    ``None`` means the source did not answer (missing CLI, nonzero exit, or
    timeout); a ``QuotaFormatError`` means it answered with a shape the
    adapter cannot map (format changed). Zero buckets is a real empty
    result: the caller reports ``"unknown"``.
    """
    try:
        result = run(
            _AGY_USAGE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_AGY_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout or "")
    except json.JSONDecodeError as exc:
        raise QuotaFormatError("agy usage --json printed non-JSON output") from exc
    if not isinstance(payload, dict):
        raise QuotaFormatError("agy usage --json top level is not an object")
    command = payload.get("command")
    if not isinstance(command, dict):
        raise QuotaFormatError("agy usage --json has no command object")
    data = command.get("data")
    if not isinstance(data, dict):
        raise QuotaFormatError("agy usage --json has no command.data object")
    groups = data.get("groups")
    if not isinstance(groups, list):
        raise QuotaFormatError("agy usage --json command.data.groups is not a list")
    if not groups:
        return []
    buckets: list[dict[str, object]] = []
    for group in groups:
        if not isinstance(group, dict):
            raise QuotaFormatError("agy group is not an object")
        group_buckets = group.get("buckets")
        if not isinstance(group_buckets, list):
            raise QuotaFormatError("agy group has no buckets list")
        for entry in group_buckets:
            if not isinstance(entry, dict):
                raise QuotaFormatError("agy bucket is not an object")
            buckets.append(_agy_bucket(entry))
    return buckets


def _agy_bucket(entry: dict[str, object]) -> dict[str, object]:
    pool = entry.get("id")
    if not isinstance(pool, str) or _POOL_RE.fullmatch(pool) is None:
        raise QuotaFormatError("agy bucket id is missing or not a safe identifier")
    window = entry.get("window")
    if window not in ("weekly", "5h"):
        raise QuotaFormatError("agy bucket window is not weekly/5h")
    # ``remaining_fraction`` is required and must be a number in [0, 1] even
    # on a disabled bucket: the observed shape always carries it, so a missing
    # or wrong-typed value is a format change, not something the disabled
    # branch may silently skip.
    remaining = _finite(entry.get("remaining_fraction"))
    if remaining is None or not (0.0 <= remaining <= 1.0):
        raise QuotaFormatError("agy bucket remaining_fraction is not in [0, 1]")
    disabled = entry.get("disabled")
    if disabled is True:
        return _bucket(pool, window, None, None, None)
    percent_used = (1.0 - remaining) * 100.0
    reset_time = entry.get("reset_time")
    resets_at: float | None = None
    if reset_time is not None:
        parsed = cli_common.parse_utc_timestamp(reset_time)
        if parsed is None:
            raise QuotaFormatError("agy bucket reset_time is not an ISO timestamp")
        resets_at = parsed.timestamp()
    return _bucket(pool, window, percent_used, resets_at, None)


# ── codex adapter ────────────────────────────────────────────────────────


def _spawn_codex() -> subprocess.Popen[str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("HERDR_")
    }
    return subprocess.Popen(
        _CODEX_APP_SERVER,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )


def _send(proc: subprocess.Popen[str], message: dict[str, object]) -> bool:
    stdin = proc.stdin
    if stdin is None:
        return False
    try:
        stdin.write(json.dumps(message) + "\n")
        stdin.flush()
    except (OSError, ValueError):
        return False
    return True


def _next_response(
    lines: queue.Queue[str | None],
    want_id: int,
    deadline: float,
) -> dict[str, object] | None:
    """Read until the response with ``want_id``.

    Returns the response message, ``None`` on EOF/timeout (the source did not
    answer), or raises ``QuotaFormatError`` on a frame the adapter cannot map
    (format changed).
    """
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            line = lines.get(timeout=remaining)
        except queue.Empty:
            return None
        if line is None:
            return None
        if not line.strip():
            continue
        try:
            frame = json.loads(line)
        except json.JSONDecodeError as exc:
            raise QuotaFormatError("codex app-server stream carried non-JSON") from exc
        if not isinstance(frame, dict):
            raise QuotaFormatError("codex app-server stream carried a non-object frame")
        if "id" in frame:
            frame_id = frame.get("id")
            if isinstance(frame_id, bool) or not isinstance(frame_id, int):
                raise QuotaFormatError("codex app-server response id is not an integer")
            if frame_id != want_id:
                raise QuotaFormatError(
                    "codex app-server returned an unexpected response id"
                )
            return frame
        if "method" in frame:
            continue  # notification
        raise QuotaFormatError("codex app-server frame has neither id nor method")


def _shutdown_codex(
    proc: subprocess.Popen[str], terminate_timeout: float = 0.5
) -> None:
    stdin = proc.stdin
    if stdin is not None:
        with contextlib.suppress(OSError, ValueError):
            stdin.close()
    try:
        proc.wait(timeout=terminate_timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=terminate_timeout)


def _drive_codex(
    spawn: Callable[[], subprocess.Popen[str]] = _spawn_codex,
    *,
    timeout: float = _CODEX_TIMEOUT_S,
) -> object | None:
    """Drive codex app-server to ``account/rateLimits/read``.

    Returns the response ``result``, ``None`` (unknown) when the source does
    not answer (missing CLI, nonzero exit, JSON-RPC error, EOF, or timeout),
    or raises ``QuotaFormatError`` (format changed).
    """
    try:
        proc = spawn()
    except (OSError, subprocess.SubprocessError):
        return None  # missing codex CLI: no source on this machine
    lines: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        stdout = proc.stdout
        try:
            if stdout is not None:
                for line in stdout:
                    lines.put(line)
        finally:
            lines.put(None)

    reader = threading.Thread(target=pump, name="codex-app-server-reader", daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    try:
        if not _send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "agent-toolkit-quota", "version": "1.0.0"}
                },
            },
        ):
            return None
        init = _next_response(lines, 1, deadline)
        if init is None:
            return None
        if "error" in init and "result" not in init:
            return None  # JSON-RPC error: the source is not providing quota
        if "result" not in init:
            raise QuotaFormatError(
                "codex initialize response has neither result nor error"
            )
        if not _send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"}):
            return None
        if not _send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "account/rateLimits/read",
                "params": {},
            },
        ):
            return None
        resp = _next_response(lines, 2, deadline)
        if resp is None:
            return None
        has_result = "result" in resp
        has_error = "error" in resp
        if has_error and not has_result:
            return None  # JSON-RPC error: the source is not providing quota
        if has_result and has_error:
            raise QuotaFormatError(
                "codex rateLimits/read carried both result and error"
            )
        if not has_result and not has_error:
            raise QuotaFormatError(
                "codex rateLimits/read carried neither result nor error"
            )
        result = resp["result"]
        if result is None:
            raise QuotaFormatError("codex rateLimits/read result is null")
        return result
    finally:
        _shutdown_codex(proc)
        reader.join(timeout=0.5)


def _codex_buckets(result: object) -> list[dict[str, object]]:
    """Map a codex ``rateLimits/read`` result to normalized buckets."""
    if not isinstance(result, dict):
        raise QuotaFormatError("codex rateLimits/read result is not an object")
    rate_limits = result.get("rateLimits")
    if not isinstance(rate_limits, dict):
        raise QuotaFormatError("codex rateLimits/read result has no rateLimits object")
    pool = rate_limits.get("limitId")
    if pool is not None and (
        not isinstance(pool, str) or _POOL_RE.fullmatch(pool) is None
    ):
        raise QuotaFormatError("codex limitId is not a safe identifier")
    if pool is None:
        pool = "codex"
    credits: str | None = None
    credits_obj = rate_limits.get("credits")
    if credits_obj is not None:
        if not isinstance(credits_obj, dict):
            raise QuotaFormatError("codex credits is not an object")
        balance = credits_obj.get("balance")
        if isinstance(balance, str) and _CREDITS_RE.fullmatch(balance) is not None:
            credits = balance
    windows: list[dict[str, object]] = []
    for key in ("primary", "secondary"):
        window_obj = rate_limits.get(key)
        if window_obj is None:
            continue
        if not isinstance(window_obj, dict):
            raise QuotaFormatError(f"codex {key} window is not an object")
        used_percent = window_obj.get("usedPercent")
        if isinstance(used_percent, bool) or not isinstance(used_percent, int):
            raise QuotaFormatError(f"codex {key}.usedPercent is not an integer")
        if not (0 <= used_percent <= 100):
            raise QuotaFormatError(f"codex {key}.usedPercent is outside [0, 100]")
        resets_at_raw = window_obj.get("resetsAt")
        resets_at: float | None = None
        if resets_at_raw is not None:
            resets_at = _finite_epoch(resets_at_raw)
            if resets_at is None:
                raise QuotaFormatError(
                    f"codex {key}.resetsAt is not a representable integer"
                )
        windows.append(_bucket(pool, key, float(used_percent), resets_at, credits))
    if not windows and credits is not None:
        return [_bucket(pool, None, None, None, credits)]
    return windows


def _read_codex(
    spawn: Callable[[], subprocess.Popen[str]] = _spawn_codex,
    *,
    timeout: float = _CODEX_TIMEOUT_S,
) -> list[dict[str, object]] | None:
    """Return codex's quota buckets, None (unknown), or raise QuotaFormatError."""
    result = _drive_codex(spawn, timeout=timeout)
    if result is None:
        return None
    return _codex_buckets(result)


def codex_account_at_limit(
    *,
    spawn: Callable[[], subprocess.Popen[str]] = _spawn_codex,
    timeout: float = _CODEX_TIMEOUT_S,
) -> bool | None:
    """Whether the codex account is at its rate limit, or None if unknown.

    Reads the app-server rateLimits snapshot once. An account whose credits
    are usable — ``credits.hasCredits`` or ``credits.unlimited`` is True and
    ``spendControlReached`` is not True — is not at its limit and answers
    False. Credits absent or null means no credits, so the reached type
    (``rateLimitReachedType``) or an exhausted window (``usedPercent >= 100``)
    decides. A ``credits`` value of an unrecognised shape, or a snapshot the
    source does not answer or whose shape cannot be mapped, answers None.
    Never raises.
    """
    try:
        result = _drive_codex(spawn=spawn, timeout=timeout)
    except Exception:  # noqa: BLE001 — a classifier must never raise
        return None
    if not isinstance(result, dict):
        return None
    rate_limits = result.get("rateLimits")
    if not isinstance(rate_limits, dict):
        return None
    credits = rate_limits.get("credits")
    if credits is not None:
        if not isinstance(credits, dict):
            return None  # unrecognised credits shape
        has_credits = credits.get("hasCredits")
        unlimited = credits.get("unlimited")
        spend_control = rate_limits.get("spendControlReached")
        if (has_credits is True or unlimited is True) and spend_control is not True:
            return False  # usable credits: the account is not at its limit
    if rate_limits.get("rateLimitReachedType") is not None:
        return True
    for key in ("primary", "secondary"):
        window = rate_limits.get(key)
        if isinstance(window, dict):
            used = window.get("usedPercent")
            if isinstance(used, int) and not isinstance(used, bool) and used >= 100:
                return True
    return False


# ── claude adapter (statusline sidecar) ─────────────────────────────────


def _claude_sidecar_path() -> Path:
    cache = os.environ.get("XDG_CACHE_HOME")
    base = (
        Path(cache) if cache and Path(cache).is_absolute() else Path.home() / ".cache"
    )
    return base / "agent-toolkit" / "claude-rate-limit.json"


def _read_claude(
    *,
    now: float | None = None,
    path: Path | None = None,
) -> list[dict[str, object]] | None:
    """Return claude's quota bucket from the sidecar, None (unknown) when
    absent, unreadable, malformed, or stale."""
    current = now if now is not None else time.time()
    sidecar = path or _claude_sidecar_path()
    try:
        text = sidecar.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    used = _finite(payload.get("used_percentage"))
    resets_at = _finite_epoch(payload.get("resets_at"))
    saved_at = _finite_epoch(payload.get("saved_at"))
    if used is None or resets_at is None or saved_at is None:
        return None
    if not (0.0 <= used <= 100.0):
        return None
    if resets_at <= current:
        return None  # the window it described has already reset
    if current - saved_at > _CLAUDE_STALE_SECONDS:
        return None  # the sample predates its own window
    return [_bucket("5h", "5h", used, resets_at, None)]


# ── cooldown consult ─────────────────────────────────────────────────────


def soonest_reset_remaining_seconds(
    backend: str,
    now: datetime,
    *,
    spawn: Callable[[], subprocess.Popen[str]] = _spawn_codex,
    timeout: float = _CODEX_TIMEOUT_S,
) -> int | None:
    """Seconds until ``backend``'s binding quota window resets, or None.

    Consults only codex (the one backend whose source describes a single
    account with unambiguous primary/secondary windows). Returns
    ``ceil(resets_at - now)`` only when exactly one window is exhausted
    (``percent_used >= 100``) with a future reset; None otherwise, including
    on any failure. Never raises.
    """
    if backend != "codex":
        return None
    try:
        buckets = _read_codex(spawn=spawn, timeout=timeout)
    except Exception:  # noqa: BLE001 — the consult must never raise
        return None
    if not buckets:
        return None
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    current = now.timestamp()
    exhausted: list[float | None] = []
    for bucket in buckets:
        percent = bucket.get("percent_used")
        if isinstance(percent, bool) or not isinstance(percent, (int, float)):
            continue
        if float(percent) < 100.0:
            continue
        resets = bucket.get("resets_at")
        if isinstance(resets, bool) or not isinstance(resets, (int, float)):
            exhausted.append(None)  # exhausted, but no usable reset
        else:
            exhausted.append(float(resets))
    # The override applies only when exactly one window is exhausted. A second
    # exhausted window — even one with a missing/past reset — makes the
    # binding window ambiguous, so the guess applies.
    if len(exhausted) != 1:
        return None
    resets_at = exhausted[0]
    if resets_at is None or resets_at <= current:
        return None
    return max(0, math.ceil(resets_at - current))


# ── CLI ──────────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = failure_contract.ContractArgumentParser(
        script="quota_status",
        description="Report every harness's account quota as one JSON shape.",
    )
    return parser


def _read_harness(harness: str) -> list[dict[str, object]] | None:
    """Return one harness's buckets, None (unknown), or raise QuotaFormatError."""
    if harness == "agy":
        return _read_agy()
    if harness == "codex":
        return _read_codex()
    if harness == "claude":
        return _read_claude()
    # copilot, opencode, pi: no on-demand machine source.
    return None


def _run_main() -> None:
    parser = build_parser()
    parser.parse_args()
    report: dict[str, object] = {}
    for harness in HARNESSES:
        try:
            buckets = _read_harness(harness)
        except QuotaFormatError as exc:
            state = _FORMAT_STATE.get(harness)
            if state is None:
                raise
            _fail(f"{harness} quota source format changed: {exc}", state)
        report[harness] = [_serialize(b) for b in buckets] if buckets else "unknown"
    sys.stdout.write(json.dumps(report, indent=2) + "\n")


def main() -> None:
    failure_contract.run_command("quota_status", _run_main, advice=_ADVICE)


if __name__ == "__main__":
    main()
