#!/usr/bin/env python3
"""ci_status.py — is CI green on a branch, and if not, since when.

Asks GitHub (through the `gh` CLI) for the last 100 push runs on a branch
and prints one line per workflow, so a landing shows a red target
branch. It only reports: what a caller does about red is the caller's choice.
A push that repairs CI lands on a red branch too. The branch report can show
the previous commit's green right after a push; commit mode waits for one
commit and reports only that commit.

Only a successful run counts as green. Runs that were cancelled or skipped say
nothing and are passed over. When GitHub cannot be asked, or answers in a shape
this script does not know, the result is "unknown", never green. Each line
names the commit it is about, because the newest push may still be running.

Usage:
    ci_status.py --repo <checkout> --branch <branch>
    ci_status.py --repo <checkout> --commit <sha> [--timeout-s <n>] [--poll-s <n>]

Env vars: none of its own (`gh` reads its own).
Files read/written: none.
Exit codes: 0 every workflow is green; 1 at least one is red (a declared
result: stdout lines, no footer); 2 no answer (unknown, nothing conclusive, or
bad usage), on stderr with a failure-contract footer; 3 runs still unfinished
at the timeout; 4 no push run for the commit (3 and 4 are declared results:
stdout lines with no footer).

Requires Python 3.12+; standard library only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from enum import StrEnum
from functools import partial

import cli_common
import failure_contract

TOOLKIT_DATA = "none"


class CiState(StrEnum):
    """Why ci_status printed no answer.

    "Could not ask GitHub" and "nothing conclusive" (no completed push run)
    leave the caller the same next step, so they share one state; the line
    above the footer says which cause it was.
    """

    UNKNOWN = "unknown"


_ADVICE: dict[CiState | failure_contract.SharedState, str] = {
    CiState.UNKNOWN: "report CI as unknown (never green) and continue the landing",
    failure_contract.SharedState.USAGE: "run it with --help, correct the arguments, then rerun",
    failure_contract.SharedState.INTERRUPTED: "rerun unless it was deliberate",
    failure_contract.SharedState.UNCLASSIFIED: "stop and report the error above",
}

WINDOW = 100
_TIMEOUT_SECONDS = 20
_APPEAR_SECONDS = 120
_MAX_FAILURES = 3
_FIELDS = ("workflowName", "status", "conclusion", "createdAt", "headSha")
_RED = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
_UNFINISHED = frozenset({"queued", "in_progress", "requested", "waiting", "pending"})
_SILENT = frozenset({"cancelled", "skipped", "neutral", "stale"})


class UnknownStatusError(RuntimeError):
    """GitHub could not be asked, or its answer was not understood."""


def fetch_runs(repo: str, branch: str) -> list[dict[str, str]]:
    """The branch's last ``WINDOW`` push runs, newest first."""
    return _push_runs(repo, "--branch", branch)


def _push_runs(repo: str, flag: str, value: str) -> list[dict[str, str]]:
    """One push-run query for a branch or a full commit id."""
    remote = cli_common.run_git(["remote", "get-url", "origin"], cwd=repo)
    url = str(remote.stdout).strip() if remote and remote.returncode == 0 else ""
    # gh drops a blank value and answers for every branch, or for the repository
    # it picks itself (the upstream one, on a fork).
    if not url or not value.strip():
        raise UnknownStatusError(f"no origin remote in {repo}, or no target named")
    argv = ["gh", "run", "list", "--repo", url]
    argv += [flag, value, "--event", "push", "--limit", str(WINDOW)]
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


def wait_for_commit(
    repo: str, commit: str, timeout_s: float, poll_s: float
) -> tuple[int, list[str]]:
    """``describe`` for one commit's push runs, once every one has finished."""
    done = cli_common.run_git(
        ["rev-parse", "--verify", f"{commit}^{{commit}}"], cwd=repo
    )
    if done is None or done.returncode != 0:
        raise UnknownStatusError(f"no commit {commit!r} in {repo}")
    sha = str(done.stdout).strip()
    start, failures, seen = time.monotonic(), 0, False
    while True:
        runs = None
        try:
            runs = _push_runs(repo, "--commit", sha)
            failures = 0
        except UnknownStatusError:
            failures += 1
            if failures == _MAX_FAILURES:
                raise
        waited = time.monotonic() - start
        seen = seen or bool(runs)
        if runs and not any(run["status"] in _UNFINISHED for run in runs):
            return describe(runs)
        if runs == [] and not seen and waited >= min(_APPEAR_SECONDS, timeout_s):
            return 4, [f"no push run for {sha[:7]}"]
        if waited >= timeout_s:
            if runs is None:
                raise UnknownStatusError("no answer from GitHub at the timeout")
            return 3, [f"still running at {sha[:7]} after {timeout_s:g} s"]
        time.sleep(min(poll_s, timeout_s - waited))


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
    """Print a branch's or waited-for commit's CI state and its exit code."""
    parser = failure_contract.ContractArgumentParser(
        script="ci_status",
        description=(__doc__ or "").splitlines()[0],
        epilog="Exit codes: 0 green; 1 red; 2 unknown; 3 unfinished; 4 no CI.",
    )
    parser.add_argument("--repo", required=True, help="a checkout of the repository")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--branch", help="the branch to report on")
    target.add_argument("--commit", help="the commit to wait for")
    parser.add_argument("--timeout-s", type=float, default=1200, help="wait limit")
    parser.add_argument("--poll-s", type=float, default=15, help="poll interval")
    args = parser.parse_args(argv)
    try:
        if args.commit is not None:
            code, lines = wait_for_commit(
                args.repo, args.commit, args.timeout_s, args.poll_s
            )
        else:
            code, lines = describe(fetch_runs(args.repo, args.branch))
    except UnknownStatusError as exc:
        code, lines = 2, [f"unknown ({exc})"]
    label = args.commit or args.branch
    if code == 2:
        print(
            failure_contract.redact_markers(f"CI on {label}: {lines[0]}", "ci_status"),
            file=sys.stderr,
        )
        raise failure_contract.FailureExit(2, CiState.UNKNOWN)
    for line in lines:
        print(f"CI on {label}: {line}")
    if code == 1:
        raise failure_contract.DeclaredResult(1)
    if code == 3:
        raise failure_contract.DeclaredResult(3)
    if code == 4:
        raise failure_contract.DeclaredResult(4)
    return 0


def _cli(argv: list[str] | None = None) -> None:
    """CLI entry: :func:`main` under the failure-contract wrapper."""
    failure_contract.run_command("ci_status", partial(main, argv), advice=_ADVICE)


if __name__ == "__main__":
    _cli()
