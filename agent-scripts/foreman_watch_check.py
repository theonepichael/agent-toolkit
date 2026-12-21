#!/usr/bin/env python3
"""Claude Stop / Copilot agentStop hook: warn about a busy, unwatched run.

Silent without a coordinated run; otherwise one block decision naming the run
and its working workers. ``stop_hook_active`` ends the loop. Exits 0 always.
Flags: --quiet/-q, --verbose/-v. Reads hook JSON on stdin; writes no files.
"""

from __future__ import annotations

import argparse
import json
import sys
from types import ModuleType
from typing import TextIO

import cli_common
import foreman_queue

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "reader"
TOOLKIT_DATA_VIA = ("foreman_queue", "herdr_queue_runner")

# A worker in one of these has stopped; any other status counts as running.
SETTLED = frozenset({"blocked", "done", "idle"})
HERDR_TIMEOUT_S = 4.0


def inspect(run: str, runner: ModuleType) -> str | None:
    """One run's warning, or None when armed or without a running worker."""
    if runner._watch_lock_held(runner.run_watch_state_path(run)):
        return None
    names = {runner.agent_name_for(s) for s in foreman_queue.members(run)}
    listing = runner.herdr(runner.build_agent_list_argv(), timeout=HERDR_TIMEOUT_S)
    running = sorted(
        f"{record['name']} ({record['status']})"
        for record in runner.parse_agent_listing_strict(listing)
        if record["name"] in names and record["status"] not in SETTLED
    )
    if not running:
        return None
    return f"run {run!r} has no watcher but is running {', '.join(running)}"


def decide(hook_input: object) -> dict[str, str] | None:
    """The block decision for this hook input, or None to stay silent."""
    if not isinstance(hook_input, dict) or hook_input.get("stop_hook_active") is True:
        return None
    sid = hook_input.get("session_id") or hook_input.get("sessionId")
    if not isinstance(sid, str):
        return None
    try:
        runs = foreman_queue.coordinated_runs(sid)
    except foreman_queue.QueueError:
        return None  # coordination is not proven: never block this turn
    if not runs:
        return None
    warnings: list[str] = []
    for run in runs:
        try:
            import herdr_queue_runner as runner  # costly: only past the ordinary path

            message = inspect(run, runner)
        except Exception as exc:  # noqa: BLE001 -- a hook must always answer
            warnings.append(f"run {run!r} could not be checked: {exc}")
            continue
        if message:
            warnings.append(message)
    if not warnings:
        return None
    return {
        "decision": "block",
        "reason": "; ".join(warnings)
        + ". Re-arm with `herdr_queue_runner.py watch --run <run> --timeout-s <s> <agent>...` before ending this turn.",
    }


def main(
    argv: list[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    """Read the hook input, print the decision (if any), and return 0."""
    parser = argparse.ArgumentParser(description="Warn about a busy, unwatched run.")
    cli_common.add_verbosity_args(parser)
    args = parser.parse_args(argv)
    try:
        result = decide(json.loads((stdin or sys.stdin).read()))
    except Exception as exc:  # noqa: BLE001 -- a hook failure must never block
        cli_common.vprint(
            f"foreman-watch check: {type(exc).__name__}: {exc}", verbose=args.verbose
        )
        return 0
    if result is not None:
        (stdout or sys.stdout).write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
