#!/usr/bin/env python3
"""ci_status.py — is CI green on a branch, and if not, since when.

Asks GitHub (through the `gh` CLI) for the last 100 push runs on a branch
and prints one line per workflow, so a landing shows a red target
branch. It only reports: what a caller does about red is the caller's choice.
A push that repairs CI lands on a red branch too.

Only a successful run counts as green. Runs that were cancelled or skipped say
nothing and are passed over. When GitHub cannot be asked, or answers in a shape
this script does not know, the result is "unknown", never green. Each line
names the commit it is about, because the newest push may still be running.

Usage:
    ci_status.py --repo <checkout> --branch <branch>

Env vars: none of its own (`gh` reads its own).
Files read/written: none.
Exit codes: 0 every workflow is green; 1 at least one is red; 2 no answer
(unknown, nothing conclusive, or bad usage).

Requires Python 3.12+; standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

import cli_common

TOOLKIT_DATA = "none"

WINDOW = 100
_TIMEOUT_SECONDS = 20
_FIELDS = ("workflowName", "status", "conclusion", "createdAt", "headSha")
_RED = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
_UNFINISHED = frozenset({"queued", "in_progress", "requested", "waiting", "pending"})
_SILENT = frozenset({"cancelled", "skipped", "neutral", "stale"})


class UnknownStatusError(RuntimeError):
    """GitHub could not be asked, or its answer was not understood."""


def fetch_runs(repo: str, branch: str) -> list[dict[str, str]]:
    """The branch's last ``WINDOW`` push runs, newest first."""
    remote = cli_common.run_git(["remote", "get-url", "origin"], cwd=repo)
    url = str(remote.stdout).strip() if remote and remote.returncode == 0 else ""
    # gh drops a blank value and answers for every branch, or for the repository
    # it picks itself (the upstream one, on a fork).
    if not url or not branch.strip():
        raise UnknownStatusError(f"no origin remote in {repo}, or no branch named")
    argv = ["gh", "run", "list", "--repo", url]
    argv += ["--branch", branch, "--event", "push", "--limit", str(WINDOW)]
    # No `--status completed`: GitHub's answer to that filter omits some runs.
    argv += ["--json", ",".join(_FIELDS)]
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_TIMEOUT_SECONDS,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "GH_PROMPT_DISABLED": "1"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise UnknownStatusError(f"cannot run gh: {type(exc).__name__}") from exc
    if done.returncode != 0:
        detail = " ".join(cli_common.redacted_excerpt(done.stderr).split())
        raise UnknownStatusError(f"gh exited {done.returncode}: {detail}")
    try:
        runs = json.loads(done.stdout)
    except ValueError as exc:
        raise UnknownStatusError("gh did not print JSON") from exc
    if not isinstance(runs, list) or not all(
        isinstance(run, dict) and all(isinstance(run.get(key), str) for key in _FIELDS)
        for run in runs
    ):
        raise UnknownStatusError("gh's answer has an unfamiliar shape")
    return runs


def describe(runs: list[dict[str, str]]) -> tuple[int, list[str]]:
    """The exit code and one line per workflow for ``runs``, newest first."""
    by_workflow: dict[str, list[dict[str, str]]] = {}
    for run in runs:
        if run["status"] in _UNFINISHED:
            continue
        if run["status"] != "completed":
            raise UnknownStatusError(f"unfamiliar status {run['status']!r}")
        if run["conclusion"] not in _RED | _SILENT | {"success"}:
            raise UnknownStatusError(f"unfamiliar conclusion {run['conclusion']!r}")
        if run["conclusion"] not in _SILENT:
            by_workflow.setdefault(run["workflowName"], []).append(run)
    if not by_workflow:
        return 2, ["no completed push run passed or failed"]
    code, lines = 0, []
    for workflow, history in by_workflow.items():
        streak = []
        for run in history:
            if run["conclusion"] == "success":
                break
            streak.append(run)
        if not streak:
            lines.append(f"{workflow} green at {history[0]['headSha'][:7]}")
            continue
        code = 1
        first = streak[-1]
        cut_off = len(streak) == len(history) and len(runs) >= WINDOW
        lines.append(
            f"{workflow} RED for {'at least ' if cut_off else ''}{len(streak)} runs, "
            f"{first['headSha'][:7]} ({first['createdAt'][:10]}) to "
            f"{streak[0]['headSha'][:7]}"
        )
    return code, lines


def main(argv: list[str] | None = None) -> int:
    """Print the branch's CI state and return the exit code."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repo", required=True, help="a checkout of the repository")
    parser.add_argument("--branch", required=True, help="the branch to report on")
    args = parser.parse_args(argv)
    try:
        code, lines = describe(fetch_runs(args.repo, args.branch))
    except UnknownStatusError as exc:
        code, lines = 2, [f"unknown ({exc})"]
    for line in lines:
        print(f"CI on {args.branch}: {line}")
    return code


if __name__ == "__main__":
    sys.exit(main())
