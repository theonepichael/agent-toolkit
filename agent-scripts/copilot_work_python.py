#!/usr/bin/env python3
"""Run the fixed set of toolkit scripts used by Copilot skills.

Usage: copilot-work-python [--work-tracker-agent] SCRIPT [ARGS...]

The script name must be in ``ALLOWED_SCRIPTS``. All arguments after its name
are passed through unchanged. ``--work-tracker-agent`` sets
``WORK_TRACKER_AGENT=1`` for ``work_tracker.py`` only. Subcommands in
``REFUSED_SUBCOMMANDS`` (``work_tracker.py run``, ``work_tracker.py worktree``,
``foreman_land.py land``, ``foreman_land.py mutants``, and
``foreman_land.py checks``) are refused because they execute caller-supplied
commands or code, or repository bootstrap scripts.
The launcher reads the selected script under ``agent-scripts/`` and writes nothing itself. Exit codes: child exit status
(128 + signal number when signalled), or 2 for an invalid script name, path,
or refused subcommand.
"""

import argparse
import os
import subprocess
import sys
from pathlib import Path

import failure_contract

TOOLKIT_DATA = "none"

ALLOWED_SCRIPTS = frozenset(
    {
        "adversarial_review.py",
        "analyze_sessions.py",
        "ci_status.py",
        "copilot_author_model.py",
        "decision_registry.py",
        "foreman_land.py",
        "grill.py",
        "guidance_audit.py",
        "herdr_queue_runner.py",
        "notify.py",
        "quota_status.py",
        "setup_check.py",
        "standup.py",
        "ticket_artifacts.py",
        "to_tickets_runner.py",
        "toolkit_checkout.py",
        "work_tracker.py",
        "worker_run_metrics.py",
    }
)
REFUSED_SUBCOMMANDS: dict[tuple[str, str], str] = {
    ("work_tracker.py", "run"): "executes arbitrary commands",
    ("work_tracker.py", "worktree"): "runs repository bootstrap scripts",
    ("foreman_land.py", "land"): "runs evidence commands through bash -c",
    (
        "foreman_land.py",
        "mutants",
    ): "writes caller-supplied code into a copy and runs pytest/bun",
    (
        "foreman_land.py",
        "checks",
    ): "runs repository-declared landing checks through bash -c",
}
SCRIPTS_DIR = Path(__file__).resolve().parent


def main(argv: list[str] | None = None) -> int:
    """Run one allowlisted toolkit script and return its exit status."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--work-tracker-agent",
        action="store_true",
        help="set WORK_TRACKER_AGENT=1 for work_tracker.py",
    )
    parser.add_argument("script", choices=sorted(ALLOWED_SCRIPTS))
    remaining = list(sys.argv[1:] if argv is None else argv)
    wrapper_arg_count = 2 if remaining and remaining[0] == "--work-tracker-agent" else 1
    args = parser.parse_args(remaining[:wrapper_arg_count])
    if args.work_tracker_agent and args.script != "work_tracker.py":
        parser.error("--work-tracker-agent is only valid for work_tracker.py")
    script_args = remaining[wrapper_arg_count:]
    first_index = 0
    while first_index < len(script_args) and script_args[first_index] == "--":
        first_index += 1
    if first_index < len(script_args):
        subcommand = script_args[first_index]
        reason = REFUSED_SUBCOMMANDS.get((args.script, subcommand))
        if reason is not None:
            parser.error(
                f"{args.script} {subcommand} {reason} and is not allowed via "
                "copilot-work-python; run "
                f"python3 ~/.agent-toolkit/scripts/{args.script} {subcommand} ... "
                "directly"
            )

    scripts_dir = SCRIPTS_DIR.resolve()
    try:
        script_path = (scripts_dir / args.script).resolve()
    except (OSError, RuntimeError):  # Python 3.12 raises on a symlink loop
        script_path = None
    if (
        script_path is None
        or script_path.parent != scripts_dir
        or not script_path.is_file()
    ):
        parser.error(f"not an executable allowlisted script: {args.script}")

    command = [sys.executable, str(script_path), *script_args]
    child_env: dict[str, str] | None = None
    if args.work_tracker_agent:
        child_env = os.environ.copy()
        child_env["WORK_TRACKER_AGENT"] = "1"
    result = subprocess.run(command, check=False, env=child_env)
    return 128 + abs(result.returncode) if result.returncode < 0 else result.returncode


if __name__ == "__main__":
    exit_code = main()
    if exit_code:
        raise failure_contract.DeclaredResult(exit_code)
