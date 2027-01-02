#!/usr/bin/env python3
"""foreman_land.py — the foreman's landing, mutant and staged-size checks.

Usage:
    foreman_land.py land <slug> --sha <reviewed> --agent <agent> --pane <pane> \
        --coverage <file> --verifier-token-file <file> [--evidence <cmd>]... \
        [--worktree <path>]
    foreman_land.py mutants --worktree <path> --tests <file> \
        [--tests <file> ...] --mutant <file> <old> <new> [--mutant ...] \
        [--runner {pytest,bun,command}] [--build <cmd>] [--test-cmd <cmd>] [--staged] [--serial]
    foreman_land.py mutants --worktree <path> --tests <file> --generate
    foreman_land.py size-check --worktree <path> --budget <file> --budget-sha256 <digest> [--expect-fingerprint <digest>]
    foreman_land.py checks --worktree <path>
    foreman_land.py landing-route --worktree <path>

Flags: --evidence and --tests/--mutant are repeatable; --worktree overrides
the worktree path (still attributable to the slug) and makes land use that
worktree's repository; --staged snapshots the staged index instead of refusing
a dirty worktree (it still needs committer identity); --serial runs pytest in
one process (``-n 0``), in --tests order, so a failure that depends on test
order is caught where parallel workers would split the tests; --runner command runs --build (optional) then --test-cmd (required, nonblank) with bash -c in the copy, deciding by exit status (build-error/test-error; see --help); --generate replaces
--mutant: it flips comparisons, and/or, True/False and 0/1 on the lines the
staged diff adds to Python files, at most 20 mutants in 120 seconds, and only
reports what survived; --quiet/-q, --verbose/-v.
``size-check`` reads a JSON budget with ``base`` (full commit SHA),
``production_added`` and ``test_added`` (nonnegative limits), ``test_roots``
(repository-relative directories), and optional ``no_new_test_files`` (boolean).
It reports staged additions since base, unmeasured binary paths, new test files,
and a fingerprint of the budget and staged diff as JSON. A valid report exits
0, including when its status is ``needs-justification``, ``far-over-target``
(production or test additions over their limit by more than half of it and by
more than 20 lines) or ``prohibited-test-files``. An invalid budget or
snapshot, or a changed ``--expect-fingerprint``, exits 2.
``landing-route`` prints the ``landing_route`` (``bundle``, ``separate`` or
``pull-request``; ``separate`` when unset, malformed or unknown) the worktree
declares, or the main checkout's when the worktree declares none, so an ignored
or uncommitted marker there works. ``land`` refuses a ``pull-request``
repository before it merges anything. In a repository with no git remote,
``land`` skips the push, says so, and finishes the landing; one that has remotes
but no ``origin`` still fails at the push.
Env vars: FOREMAN_LAND_CHECKING is set for each landing check, to its worktree;
a check run inside one for the same worktree refuses.
Files read: the backlog config and item stores, the coverage template, the
digest, the item's foreman artifacts and folder listing, the size budget, the
worktree's ``.guard-rails.json`` for declared landing checks and landing
route, the main checkout's for a landing route the worktree does not declare,
and the worktree's index for staged checks.
Files written: the foreman artifacts are deleted on cleanup (after cited-by),
and ``work_tracker.py run --result-file`` is handed a temp path. Staged mode
writes a temporary index copy outside the repo; its tree and commit are
unreferenced objects in the worktree's repository, with no ref or index write.
Exit codes: 0 success, or any finished ``--generate`` run; 1 a surviving
``--mutant`` (no footer); 2 a
classified failure with a failure-contract footer on stderr; 75 a
migration-lock refusal — during evidence recording the refused write may
follow the evidence command's execution, so an exit-75 evidence outcome
reports that the command may have run and must not be rerun.

Requires Python 3.12+.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from itertools import zip_longest
from pathlib import Path
from typing import NoReturn

import agent_toolkit_paths
import cli_common
import failure_contract
import guard_rails
import migration_lock
import worktree_provenance
from work_tracker_impl import (
    BacklogConfigError,
    load_backlog_config,
    named_repo_root_for_path,
)
from work_tracker_storage import StoreLoadError, load_all_items

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "writer"

_SCRIPTS_DIR = Path(__file__).resolve().parent
_GIT_TIMEOUT = 30
_MUTANT_TIMEOUT = 600.0
_GENERATED_LIMIT = 20
_GENERATED_SECONDS = 120.0
_CHECK_TIMEOUT = 1800.0
_CHECK_TAIL_LINES = 40
_CHECKING_ENV = "FOREMAN_LAND_CHECKING"


class LandState(StrEnum):
    """Failure states for ``land``'s step boundary."""

    WRONG_CHECKOUT = "wrong-checkout"
    WORKTREE_DIRTY = "worktree-dirty"
    COVERAGE_MISMATCH = "coverage-mismatch"
    REPO_NOT_ALLOWED = "repo-not-allowed"
    ITEM_UNREADY = "item-unready"
    RUN_REFUSED = "run-refused"
    RUN_NOT_RECORDED = "run-not-recorded"
    RUN_RESULT_UNREADABLE = "run-result-unreadable"
    RUN_OUTCOME_UNKNOWN = "run-outcome-unknown"
    EVIDENCE_FAILED = "evidence-failed"
    VERIFIER_TOKEN_INVALID = "verifier-token-invalid"
    GATE_PASS_FAILED = "gate-pass-failed"
    MERGE_FAILED = "merge-failed"
    PUSH_FAILED = "push-failed"
    REVIEW_FAILED = "review-failed"
    APPROVE_FAILED = "approve-failed"
    PROVENANCE_UNVERIFIED = "provenance-unverified"
    WORKTREE_REMOVE_FAILED = "worktree-remove-failed"
    BRANCH_DELETE_FAILED = "branch-delete-failed"
    CLOSE_FAILED = "close-failed"
    PULL_REQUEST_ROUTE = "pull-request-route"


class MutantState(StrEnum):
    """Failure states for ``mutants``'s script-level boundary."""

    BASELINE_FAILED = "baseline-failed"
    SNAPSHOT_FAILED = "snapshot-failed"
    REPORT_UNREADABLE = "report-unreadable"
    MUTANT_TIMEOUT = "mutant-timeout"
    RUNNER_MISSING = "runner-missing"


class SizeState(StrEnum):
    INVALID_SIZE_BUDGET = "invalid-size-budget"
    SIZE_SNAPSHOT_UNREADABLE = "size-snapshot-unreadable"
    SIZE_SNAPSHOT_CHANGED = "size-snapshot-changed"


class ChecksState(StrEnum):
    """Failure states for ``checks``'s script-level boundary."""

    MALFORMED_DECLARATION = "malformed-declaration"
    CHECK_FAILED = "check-failed"


_ADVICE: dict[
    failure_contract.SharedState | LandState | MutantState | SizeState | ChecksState,
    str,
] = {
    LandState.WRONG_CHECKOUT: "confirm the main checkout is on the merge target and the worktree HEAD is the reviewed commit, then rerun",
    LandState.WORKTREE_DIRTY: "settle the worktree's uncommitted or untracked changes (shunt or commit them) before rerunning",
    LandState.COVERAGE_MISMATCH: "fix the coverage file so its keys are 1..N and every run:<N> index is inside the evidence list, then rerun",
    LandState.REPO_NOT_ALLOWED: (
        "stop at the reviewed local branch and report the refusal to the operator; "
        "land_allowed_repos could not confirm this repository is allowed, so do not "
        "merge, push, clean up or complete the landing manually"
    ),
    LandState.ITEM_UNREADY: "start or review the item so it is in-progress or in-review with a required gate before landing",
    LandState.RUN_REFUSED: "the work_tracker run exited nonzero without a run result; read the error above, correct it, and rerun (the command may not have run)",
    LandState.RUN_NOT_RECORDED: "the command ran but its run evidence was not recorded; report that and do not rerun the command",
    LandState.RUN_RESULT_UNREADABLE: "the run result could not be read; report that and do not rerun the command",
    LandState.RUN_OUTCOME_UNKNOWN: "the work_tracker run may have executed the command before failing; report that the outcome is unknown and do not rerun the command",
    LandState.EVIDENCE_FAILED: "the evidence command failed (nonzero exit); fix the underlying failure and rerun",
    LandState.VERIFIER_TOKEN_INVALID: (
        "pass the path acceptance-set printed "
        "(~/.agent-toolkit/data/backlog/verifier/<slug>.token) and rerun"
    ),
    LandState.GATE_PASS_FAILED: "gate-pass failed; read the error above and rerun from gate-pass",
    LandState.MERGE_FAILED: "the fast-forward merge failed; nothing was pushed; resolve in the main checkout and rerun",
    LandState.PUSH_FAILED: "the push may not have happened; inspect 'git rev-parse main origin/main' and retry the push or fix forward — never reset or force-push",
    LandState.REVIEW_FAILED: "review failed; read the error above and rerun from review",
    LandState.APPROVE_FAILED: "approve failed; read the error above and rerun from approve",
    LandState.PROVENANCE_UNVERIFIED: "an ignored file under a provenance root is not byte-identical in the main checkout; confirm the copy before removing the worktree",
    LandState.WORKTREE_REMOVE_FAILED: "the worktree could not be removed; inspect the error above and remove it manually",
    LandState.BRANCH_DELETE_FAILED: "the branch could not be deleted; inspect the error above and delete it manually (never -D)",
    LandState.CLOSE_FAILED: "the worker tab could not be closed; inspect the error above and close it manually (never --force)",
    LandState.PULL_REQUEST_ROUTE: "push the branch and open the pull request with gh pr create instead of merging locally",
    MutantState.BASELINE_FAILED: "the named tests did not pass a clean baseline; fix the tests or the test list and rerun",
    MutantState.SNAPSHOT_FAILED: "the worktree could not be snapshotted; inspect the error above and rerun",
    MutantState.REPORT_UNREADABLE: "the test runner's junitxml report could not be read; inspect it and rerun",
    MutantState.MUTANT_TIMEOUT: "a mutant run timed out; inspect the mutant and rerun",
    MutantState.RUNNER_MISSING: (
        "install bun on PATH, or rerun with --runner pytest if this repository "
        "has a pytest suite, then rerun"
    ),
    SizeState.INVALID_SIZE_BUDGET: "use the budget file and SHA-256 recorded by the foreman",
    SizeState.SIZE_SNAPSHOT_UNREADABLE: "check the worktree, pinned base and Git output before retrying",
    SizeState.SIZE_SNAPSHOT_CHANGED: "remeasure and review the new staged diff before requesting approval",
    ChecksState.MALFORMED_DECLARATION: "fix the repository's .guard-rails.json declaration, then rerun",
    ChecksState.CHECK_FAILED: "fix the failing landing check shown above, then rerun",
    failure_contract.SharedState.USAGE: "run it with --help, correct the arguments, then rerun",
    failure_contract.SharedState.INTERRUPTED: "rerun unless it was deliberate",
    failure_contract.SharedState.UNCLASSIFIED: "stop and report the error above",
}


def _fail(
    message: str,
    state: failure_contract.SharedState
    | LandState
    | MutantState
    | SizeState
    | ChecksState,
    *,
    code: int = 2,
) -> NoReturn:
    print(failure_contract.redact_markers(message, "foreman_land"), file=sys.stderr)
    raise failure_contract.FailureExit(code, state)


@dataclass(frozen=True)
class ToolPaths:
    """Executable paths ``land`` shells out to, injectable for tests."""

    work_tracker: Path
    herdr: Path


def default_tool_paths() -> ToolPaths:
    return ToolPaths(
        _SCRIPTS_DIR / "work_tracker.py", _SCRIPTS_DIR / "herdr_queue_runner.py"
    )


def foreman_dir() -> Path:
    return agent_toolkit_paths.path_for("work-items").parent / "foreman"


def _run_tool(
    path: Path, argv: list[str], *, capture: bool
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(path), *argv], capture_output=capture, text=True
    )


def _raise_on_child_75(tool: str, returncode: int) -> None:
    if returncode == failure_contract.REFUSAL_EXIT_CODE:
        raise migration_lock.MigrationLockBusy(
            f"{tool} exited 75 (migration lock held)",
            state=failure_contract.SharedState.MIGRATION_LOCK,
        )


def _git(
    argv: Sequence[str], cwd: Path, *, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str] | None:
    return cli_common.run_git(list(argv), cwd=cwd, timeout=_GIT_TIMEOUT, env=env)


def _git_ok(argv: Sequence[str], cwd: Path, state: LandState, what: str) -> None:
    proc = _git(argv, cwd)
    if proc is None or proc.returncode != 0:
        detail = "" if proc is None else (proc.stderr.strip() or proc.stdout.strip())
        _fail(f"{what}: {detail}", state)


def _current_branch(cwd: Path) -> str:
    proc = _git(["symbolic-ref", "--short", "HEAD"], cwd)
    if proc is None or proc.returncode != 0 or not proc.stdout.strip():
        _fail(f"cannot read the current branch in {cwd}", LandState.WRONG_CHECKOUT)
    return proc.stdout.strip()


def _merge_target(cwd: Path, integration_branch: str | None) -> str:
    """Bare merge-target branch name, or refuse. Reuses
    ``worktree_provenance._merge_target`` so the resolver matches what
    review/approve's ancestry check uses."""
    ref, problem = worktree_provenance._merge_target(cwd, integration_branch)
    if problem is not None or ref is None:
        _fail(problem or "no merge target could be resolved", LandState.WRONG_CHECKOUT)
    return ref.removeprefix("refs/heads/")


def _resolve_worktree(
    cwd: Path, slug: str, worktree_opt: Path | None
) -> tuple[Path, str | None]:
    """(worktree path, branch name) for ``slug``. The dev_status marker wins:
    a marker naming another slug refuses even when the branch matches; without
    a marker the branch must be ``slug``."""
    records, problem = worktree_provenance._worktree_records(cwd)
    if problem is not None:
        _fail(
            f"git worktree list: {problem} (searched {cwd})", LandState.WRONG_CHECKOUT
        )
    by_branch = {p.resolve(): b for p, b, _prunable in records if b}
    candidate = worktree_opt
    if candidate is None:
        for path, branch, _prunable in records:
            if branch == slug and path.is_dir() and path.resolve() != cwd.resolve():
                candidate = path
                break
    if candidate is None or not candidate.is_dir():
        _fail(
            f"no worktree found for {slug} (searched {cwd})", LandState.WRONG_CHECKOUT
        )
    branch = by_branch.get(candidate.resolve())
    marker = worktree_provenance.read_marker_for_worktree(candidate)
    if marker is not None:
        if marker != slug:
            _fail(
                f"worktree {candidate} is marked for {marker!r}, not {slug}",
                LandState.WRONG_CHECKOUT,
            )
    elif branch != slug:
        _fail(
            f"worktree {candidate} is not attributed to {slug}",
            LandState.WRONG_CHECKOUT,
        )
    return candidate, branch


def _full_sha(cwd: Path, sha: str) -> str:
    proc = _git(["rev-parse", "--verify", f"{sha}^{{commit}}"], cwd)
    if proc is None or proc.returncode != 0 or not proc.stdout.strip():
        _fail(
            f"cannot resolve {sha!r} to a commit (searched {cwd})",
            LandState.WRONG_CHECKOUT,
        )
    return proc.stdout.strip()


def _worktree_clean(worktree: Path) -> bool:
    proc = _git(["status", "--porcelain", "--untracked-files=all"], worktree)
    if proc is None:
        _fail("git status failed in the worktree", LandState.WORKTREE_DIRTY)
    return proc.returncode == 0 and not proc.stdout.strip()


def _assert_reviewed(worktree: Path, full_sha: str) -> None:
    """Refuse unless ``worktree`` HEAD is ``full_sha`` and the tree is clean."""
    head, head_problem = worktree_provenance.read_head(worktree)
    if head_problem is not None or head != full_sha:
        _fail(
            f"worktree HEAD is {head!r}, not the reviewed commit {full_sha!r}",
            LandState.WRONG_CHECKOUT,
        )
    if not _worktree_clean(worktree):
        _fail("worktree is not clean", LandState.WORKTREE_DIRTY)


def _show_item(tool_paths: ToolPaths, slug: str) -> dict:
    proc = _run_tool(tool_paths.work_tracker, ["show", slug], capture=True)
    _raise_on_child_75("work_tracker show", proc.returncode)
    if proc.returncode != 0:
        _fail(
            f"work_tracker show failed: {proc.stderr.strip()}", LandState.ITEM_UNREADY
        )
    try:
        item = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        _fail(f"work_tracker show returned non-JSON: {exc}", LandState.ITEM_UNREADY)
    if not isinstance(item, dict):
        _fail("work_tracker show returned a non-object", LandState.ITEM_UNREADY)
    return item


def _validate_item(item: dict) -> list:
    status = item.get("status")
    gate = item.get("gate")
    if status not in ("in-progress", "in-review"):
        _fail(
            f"item is {status!r}, not in-progress or in-review", LandState.ITEM_UNREADY
        )
    if not isinstance(gate, dict) or not gate.get("required"):
        _fail("item has no required gate", LandState.ITEM_UNREADY)
    criteria = gate.get("criteria")
    if not isinstance(criteria, list) or not criteria:
        _fail("item gate has no criteria", LandState.ITEM_UNREADY)
    return criteria


def _validate_coverage(coverage: dict, evidence_count: int, criteria: list) -> dict:
    cov = coverage.get("coverage") if isinstance(coverage, dict) else None
    if not isinstance(cov, dict):
        _fail(
            "coverage file must be a {'coverage': {...}} object",
            LandState.COVERAGE_MISMATCH,
        )
    expected = {str(i) for i in range(1, len(criteria) + 1)}
    if set(cov) != expected:
        _fail(
            f"coverage keys {sorted(cov)!r} do not match criteria {sorted(expected)!r}",
            LandState.COVERAGE_MISMATCH,
        )
    for key, value in cov.items():
        if not isinstance(value, str):
            _fail(f"coverage {key} is not a string", LandState.COVERAGE_MISMATCH)
        if value.startswith("manual:"):
            if not value[len("manual:") :].strip():
                _fail(
                    f"coverage {key} has an empty manual note",
                    LandState.COVERAGE_MISMATCH,
                )
        elif value.startswith("run:"):
            try:
                index = int(value[4:])
            except ValueError:
                _fail(
                    f"coverage {key} has a bad run index {value!r}",
                    LandState.COVERAGE_MISMATCH,
                )
            if index < 0 or index >= evidence_count:
                _fail(
                    f"coverage {key} cites run:{index} but there are only "
                    f"{evidence_count} evidence commands",
                    LandState.COVERAGE_MISMATCH,
                )
        else:
            _fail(
                f"coverage {key} must be run:<N> or manual:<note>",
                LandState.COVERAGE_MISMATCH,
            )
    return cov


_LANDING_ROUTE_DEFAULT = "separate"
_LANDING_ROUTES = ("bundle", "separate", "pull-request")


def _route_marker(directory: str) -> tuple[dict[str, object] | None, str | None]:
    """Read a marker, warning about unknown keys and clearing that problem."""
    data, problem = cli_common.guard_marker_data(directory)
    if data is not None and problem is not None:
        message = f"landing_route: {cli_common.GUARD_MARKER}: {problem}"
        print(
            failure_contract.redact_markers(message, "foreman_land"),
            file=sys.stderr,
        )
        return data, None
    return data, problem


def _landing_route(worktree: Path) -> str:
    """The declared ``landing_route``, or ``separate``.

    A worktree that declares none uses the main checkout's marker, because git
    never copies an ignored or uncommitted file into a new worktree.
    """
    data, problem = _route_marker(str(worktree))
    if problem is None and (data is None or "landing_route" not in data):
        records, list_problem = worktree_provenance._worktree_records(worktree)
        if list_problem is not None or not records:
            _fail(
                f"cannot find the main checkout of {worktree}: "
                f"{list_problem or 'git listed no worktrees'}",
                LandState.WRONG_CHECKOUT,
            )
        if data is None or Path(records[0][0]).resolve() != worktree.resolve():
            data, problem = _route_marker(str(records[0][0]))
    if problem is not None:
        print(
            f"landing_route: ignoring {cli_common.GUARD_MARKER} ({problem}); "
            f"using {_LANDING_ROUTE_DEFAULT}",
            file=sys.stderr,
        )
        return _LANDING_ROUTE_DEFAULT
    if data is None or "landing_route" not in data:
        return _LANDING_ROUTE_DEFAULT
    raw = data["landing_route"]
    if isinstance(raw, str) and raw in _LANDING_ROUTES:
        return raw
    print(
        f"landing_route: unknown value {raw!r}; using {_LANDING_ROUTE_DEFAULT}",
        file=sys.stderr,
    )
    return _LANDING_ROUTE_DEFAULT


def _load_landing_checks(worktree: Path) -> list[tuple[str, str]]:
    """The ``landing_checks`` declared in ``worktree``'s .guard-rails.json.

    No file or no key is an empty list; anything malformed refuses.
    """
    data, problem = cli_common.guard_marker_data(str(worktree))
    raw = [] if data is None else data.get("landing_checks", [])
    if problem is None and not (
        isinstance(raw, list)
        and all(
            isinstance(entry, dict)
            and set(entry) == {"name", "command"}
            and all(isinstance(v, str) and v.strip() for v in entry.values())
            for entry in raw
        )
    ):
        problem = "landing_checks must be a list of {name, command} objects"
    if problem is not None:
        _fail(
            f"{cli_common.GUARD_MARKER}: {problem}", ChecksState.MALFORMED_DECLARATION
        )
    return [(entry["name"], entry["command"]) for entry in raw]


def _worktree_root(worktree: str) -> Path | None:
    """The git top-level of ``worktree``, or None when it is not a worktree."""
    root = _git(["rev-parse", "--show-toplevel"], Path(worktree))
    if root is None or root.returncode != 0 or not root.stdout.strip():
        return None
    return Path(root.stdout.rstrip("\n"))


def _run_landing_checks(worktree: Path) -> bool:
    """Run every declared landing check at once; refuse if any fails.

    Each check gets its own process group, so a timeout or an interrupt also
    stops what its shell started. A check is told which worktree it is for, so
    one that ends up back here refuses instead of starting them all again.
    Returns whether any check ran.
    """
    root = _worktree_root(str(worktree))
    if root is not None:
        worktree = root
    checks = _load_landing_checks(worktree)
    if not checks:
        return False
    if os.environ.get(_CHECKING_ENV) == str(worktree):
        _fail(
            f"a landing check of {worktree} tried to run its landing checks",
            ChecksState.CHECK_FAILED,
        )
    failures: list[str] = []
    deadline = time.monotonic() + _CHECK_TIMEOUT
    with tempfile.TemporaryDirectory(prefix="foreman-land-checks-") as tmp:
        started: list[tuple[str, subprocess.Popen[bytes], Path]] = []
        try:
            for index, (name, command) in enumerate(checks):
                log = Path(tmp) / f"{index}.log"
                with log.open("wb") as handle:
                    proc = subprocess.Popen(
                        ["bash", "-c", command],
                        cwd=worktree,
                        env={**os.environ, _CHECKING_ENV: str(worktree)},
                        stdin=subprocess.DEVNULL,
                        stdout=handle,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                started.append((name, proc, log))
            for name, proc, log in started:
                try:
                    code = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
                    outcome = f"exit {code}"
                except subprocess.TimeoutExpired:
                    code, outcome = 1, "timed out"
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                if code != 0:
                    lines = log.read_text(errors="replace").splitlines()
                    tail = "\n".join(lines[-_CHECK_TAIL_LINES:])
                    failures.append(
                        f"landing check {name!r} failed ({outcome}):\n{tail}"
                    )
        finally:
            for _name, proc, _log in started:
                if proc.poll() is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
    if failures:
        _fail("\n".join(failures), ChecksState.CHECK_FAILED)
    return True


def _record_evidence(
    tool_paths: ToolPaths,
    slug: str,
    worktree: Path,
    evidence: list[str],
    full_sha: str,
) -> list[str]:
    run_ids: list[str] = []
    for index, cmd in enumerate(evidence):
        with tempfile.TemporaryDirectory(prefix="foreman-land-run-") as tmp:
            result_path = Path(tmp) / "result.json"
            proc = _run_tool(
                tool_paths.work_tracker,
                [
                    "run",
                    slug,
                    "--cwd",
                    str(worktree),
                    "--result-file",
                    str(result_path),
                    "--",
                    "bash",
                    "-c",
                    cmd,
                ],
                capture=False,
            )
            if proc.returncode == failure_contract.REFUSAL_EXIT_CODE:
                _fail(
                    f"work_tracker run exited 75 for evidence #{index} "
                    f"({cmd!r}); it may have executed the command before failing",
                    LandState.RUN_OUTCOME_UNKNOWN,
                    code=proc.returncode,
                )
            if proc.returncode != 0:
                _fail(
                    f"work_tracker run exited {proc.returncode} without a run "
                    f"result for evidence #{index} ({cmd!r})",
                    LandState.RUN_REFUSED,
                )
            try:
                result = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                _fail(
                    f"run result file for evidence #{index} is missing or malformed",
                    LandState.RUN_RESULT_UNREADABLE,
                )
            if not isinstance(result, dict):
                _fail(
                    f"run result file for evidence #{index} is not an object",
                    LandState.RUN_RESULT_UNREADABLE,
                )
            if result.get("appended") is not True:
                _fail(
                    f"evidence #{index} ran but its run evidence was not recorded",
                    LandState.RUN_NOT_RECORDED,
                )
            exit_code = result.get("exit_code")
            if result.get("timed_out") or type(exit_code) is not int or exit_code != 0:
                _fail(
                    f"evidence command #{index} failed ({cmd!r})",
                    LandState.EVIDENCE_FAILED,
                )
            run_id = result.get("run_id")
            if not isinstance(run_id, str) or not run_id:
                _fail(
                    f"run result for evidence #{index} has no run_id",
                    LandState.RUN_RESULT_UNREADABLE,
                )
            run_ids.append(run_id)
        _assert_reviewed(worktree, full_sha)
    return run_ids


def _fill_coverage(cov: dict, run_ids: list[str]) -> dict:
    filled: dict[str, str] = {}
    for key, value in cov.items():
        if value.startswith("run:"):
            filled[key] = f"run:{run_ids[int(value[4:])]}"
        else:
            filled[key] = value
    return {"coverage": filled}


def _run_work_tracker_step(
    tool_paths: ToolPaths, argv: list[str], state: LandState
) -> None:
    proc = _run_tool(tool_paths.work_tracker, argv, capture=True)
    _raise_on_child_75("work_tracker", proc.returncode)
    if proc.returncode != 0:
        _fail(
            f"work_tracker {' '.join(argv)} failed: "
            f"{proc.stderr.strip() or proc.stdout.strip()}",
            state,
        )


_RUN_MARKERS = ("-handoff.md", "-watch-state.json", "-parked.jsonl")
_RUN_MARKERS += ("-coordinator.json", "-authority.json")


def _foreman_files(slug: str) -> list[Path]:
    """Return foreman artifacts owned by ``slug``; empty when items cannot be read."""
    directory = foreman_dir()
    try:
        if not directory.is_dir():
            return []
        entries = sorted(directory.iterdir(), key=lambda p: p.name)
        items = load_all_items()
    except (StoreLoadError, OSError, ValueError, KeyError, TypeError) as exc:
        print(
            f"[foreman_land] cannot read item list or folder: {exc}; deleted nothing",
            file=sys.stderr,
        )
        return []
    slugs = {i["id"] for i in items if isinstance(i.get("id"), str)}
    pairs = [(p.name, p.name.removesuffix(".lock")) for p in entries]
    runs = {s.removesuffix(m) for _, s in pairs for m in _RUN_MARKERS if s.endswith(m)}
    markers = {n for n, s in pairs if any(s.endswith(m) for m in _RUN_MARKERS)}
    owners = {o for o in slugs | runs if o.startswith(f"{slug}-")}
    return [
        p
        for p in entries
        if (p.name == slug and p.is_dir() and not p.is_symlink())
        or (p.name == f"{slug}.lock" and not p.is_dir())
        or (
            p.name.startswith(f"{slug}-")
            and p.name not in markers
            and (p.is_file() or p.is_symlink())
            and not any(
                p.name.startswith(f"{o}-") or p.name == f"{o}.lock" for o in owners
            )
        )
    ]


def _delete_files_under_lock(files: list[Path]) -> None:
    """Delete ``files`` (foreman artifacts) inside the migration scope."""
    with migration_lock.shared("foreman-land"):
        for path in files:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)


def _delete_foreman_artifacts(tools: ToolPaths, slug: str) -> None:
    files = _foreman_files(slug)
    if not files:
        return
    cited = _run_tool(
        tools.work_tracker, ["cited-by", *[str(p) for p in files]], capture=True
    )
    if cited.returncode == 0:
        _delete_files_under_lock(files)
    elif cited.returncode == 1:
        print(cited.stdout.strip(), file=sys.stderr)
        print(
            f"[foreman_land] cited-by exit 1: kept {len(files)} file(s)",
            file=sys.stderr,
        )
    else:
        print(
            f"[foreman_land] cited-by exit {cited.returncode}: deleted nothing; "
            f"{cited.stderr.strip()}",
            file=sys.stderr,
        )


def _provenance_verified(worktree: Path, main: Path) -> bool:
    info = guard_rails.repo_info(str(worktree))
    if info is None:
        return True
    roots = guard_rails._declared_provenance_roots(info)
    if not roots:
        return True
    proc = _git(
        ["ls-files", "--others", "--ignored", "--exclude-standard", "-z"], worktree
    )
    if proc is None or proc.returncode != 0:
        return False
    for token in filter(None, proc.stdout.split("\0")):
        absolute = (worktree / token).resolve()
        if not absolute.is_file():
            continue
        if not any(absolute.is_relative_to(Path(root)) for root in roots):
            continue
        twin = main / token
        try:
            if not twin.is_file() or absolute.read_bytes() != twin.read_bytes():
                return False
        except OSError:
            return False
    return True


def _print_digest(slug: str) -> None:
    digest = foreman_dir() / f"{slug}-digest.json"
    if digest.exists():
        print(digest.read_text(encoding="utf-8", errors="replace").strip())


def _land_note(message: str, *, quiet: bool) -> None:
    cli_common.qprint(f"[land] {message}", quiet=quiet, file=sys.stderr)


def _assert_land_allowed(path: Path) -> None:
    """Refuse unless ``path``'s repository is on the config's allow list."""
    root = named_repo_root_for_path(str(path))
    if root is None:
        _fail(
            f"cannot resolve {path} to a repository main checkout",
            LandState.REPO_NOT_ALLOWED,
        )
    try:
        config = load_backlog_config()
    except (BacklogConfigError, agent_toolkit_paths.LayoutError) as exc:
        _fail(f"cannot read the backlog config: {exc}", LandState.REPO_NOT_ALLOWED)
    if root.name not in config.land_allowed_repos:
        _fail(
            f"repository {root.name!r} is not listed in land_allowed_repos",
            LandState.REPO_NOT_ALLOWED,
        )


def land(
    *,
    slug: str,
    sha: str,
    agent: str,
    pane: str,
    coverage_path: Path,
    verifier_token_file: str,
    evidence: list[str],
    worktree: Path | None = None,
    tool_paths: ToolPaths | None = None,
    cwd: Path | None = None,
    quiet: bool = False,
) -> None:
    """Land a reviewed item; raises ``FailureExit`` on the first failed step.

    Refuses with ``REPO_NOT_ALLOWED`` unless the worktree's repository is on
    the backlog config's ``land_allowed_repos`` list.
    """
    tools = tool_paths or default_tool_paths()
    requested_cwd = (cwd or Path.cwd()).resolve()
    main = requested_cwd
    if worktree is not None:
        worktree = (requested_cwd / worktree).resolve()
        records, problem = worktree_provenance._worktree_records(worktree)
        if problem is None and records:
            main = records[0][0].resolve()
    _assert_land_allowed(main)

    item = _show_item(tools, slug)
    criteria = _validate_item(item)
    integration_branch = item.get("integration_branch")
    if not isinstance(integration_branch, str):
        integration_branch = None
    target = _merge_target(main, integration_branch)
    if _current_branch(main) != target:
        _fail(
            f"main checkout is on {_current_branch(main)!r}, not the merge target "
            f"{target!r} (searched {main})",
            LandState.WRONG_CHECKOUT,
        )
    worktree_path, worktree_branch = _resolve_worktree(main, slug, worktree)
    route_root = _worktree_root(str(worktree_path))
    if route_root is None:
        _fail(
            f"cannot resolve the worktree root of {worktree_path}",
            LandState.WRONG_CHECKOUT,
        )
    if _landing_route(route_root) == "pull-request":
        _fail(
            f"the landing_route for {route_root} is pull-request; land the item by "
            "pushing the branch and opening a pull request, not by merging",
            LandState.PULL_REQUEST_ROUTE,
        )
    remotes = _git(["remote"], main)
    if remotes is None or remotes.returncode != 0:
        detail = "" if remotes is None else remotes.stderr.strip()
        _fail(f"cannot list the remotes of {main}: {detail}", LandState.WRONG_CHECKOUT)
    full_sha = _full_sha(main, sha)
    _assert_reviewed(worktree_path, full_sha)

    try:
        coverage = json.loads(coverage_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _fail(f"cannot read coverage file: {exc}", LandState.COVERAGE_MISMATCH)
    cov = _validate_coverage(coverage, len(evidence), criteria)

    acceptance = item.get("acceptance")
    need_verifier = isinstance(acceptance, dict) and bool(
        acceptance.get("independent_verifier")
    )
    if need_verifier:
        proc = _run_tool(
            tools.work_tracker,
            ["verifier-check", slug, "--verifier-token-file", verifier_token_file],
            capture=True,
        )
        _raise_on_child_75("work_tracker verifier-check", proc.returncode)
        if proc.returncode != 0:
            detail = proc.stderr.strip()
            _fail(
                f"verifier-check failed: {detail}"
                if detail
                else "verifier-check refused this item's token file",
                LandState.VERIFIER_TOKEN_INVALID,
            )

    if _run_landing_checks(worktree_path):
        _assert_reviewed(worktree_path, full_sha)
    _print_digest(slug)
    run_ids = _record_evidence(tools, slug, worktree_path, evidence, full_sha)

    _run_work_tracker_step(
        tools,
        [
            "gate-pass",
            slug,
            json.dumps(_fill_coverage(cov, run_ids)),
            "--verifier-token-file",
            verifier_token_file,
        ],
        LandState.GATE_PASS_FAILED,
    )
    _land_note("gate-pass", quiet=quiet)
    _git_ok(
        ["merge", "--ff-only", full_sha],
        main,
        LandState.MERGE_FAILED,
        "fast-forward merge failed; nothing was pushed",
    )
    _land_note(f"merged {full_sha[:7]}", quiet=quiet)
    if remotes.stdout.strip():
        _git_ok(
            ["push", "origin", target], main, LandState.PUSH_FAILED, "git push failed"
        )
        _land_note("pushed", quiet=quiet)
    else:
        _land_note("push skipped (no remote)", quiet=quiet)
    _run_work_tracker_step(tools, ["review", slug], LandState.REVIEW_FAILED)
    _run_work_tracker_step(tools, ["approve", slug], LandState.APPROVE_FAILED)
    _land_note("approved", quiet=quiet)
    _delete_foreman_artifacts(tools, slug)
    if not _provenance_verified(worktree_path, main):
        _fail(
            "provenance check failed; the worktree was not removed",
            LandState.PROVENANCE_UNVERIFIED,
        )
    _git_ok(
        ["worktree", "remove", str(worktree_path)],
        main,
        LandState.WORKTREE_REMOVE_FAILED,
        "git worktree remove failed",
    )
    _git_ok(
        ["branch", "-d", worktree_branch or slug],
        main,
        LandState.BRANCH_DELETE_FAILED,
        "git branch -d failed",
    )
    _land_note("worktree removed", quiet=quiet)
    close = _run_tool(
        tools.herdr, ["close", agent, "--expect-pane", pane], capture=True
    )
    _raise_on_child_75("herdr close", close.returncode)
    if close.returncode != 0:
        _fail(
            f"herdr close failed: {close.stderr.strip() or close.stdout.strip()}",
            LandState.CLOSE_FAILED,
        )
    _land_note("tab closed", quiet=quiet)


def _inside_copy(copy: Path, rel: str, *, require_file: bool = False) -> Path:
    """Resolve ``rel`` inside ``copy``; refuse an escaping path, and (when
    ``require_file``) anything that is not a regular file there."""
    path = Path(rel)
    if path.is_absolute() or ".." in path.parts:
        _fail(f"mutant/test path {rel!r} escapes the copy", MutantState.SNAPSHOT_FAILED)
    resolved = (copy / path).resolve()
    if not resolved.is_relative_to(copy.resolve()):
        _fail(f"mutant/test path {rel!r} escapes the copy", MutantState.SNAPSHOT_FAILED)
    if require_file and not resolved.is_file():
        _fail(
            f"mutant/test path {rel!r} is not a tracked file in the copy",
            MutantState.SNAPSHOT_FAILED,
        )
    return resolved


@dataclass(frozen=True)
class _JunitCounts:
    total: int
    passing: int
    failures: int
    errors: int


def _junit_counts(root: ET.Element | None) -> _JunitCounts:
    """Count testcases and their failure/error children in a junitxml root."""
    if root is None:
        return _JunitCounts(total=0, passing=0, failures=0, errors=0)
    cases = root.findall(".//testcase")
    passing = sum(
        1
        for case in cases
        if case.find("failure") is None
        and case.find("error") is None
        and case.find("skipped") is None
    )
    return _JunitCounts(
        total=len(cases),
        passing=passing,
        failures=sum(len(case.findall("failure")) for case in cases),
        errors=sum(len(case.findall("error")) for case in cases),
    )


def _read_junit(junit: Path) -> ET.Element | None:
    root = None
    if junit.exists():
        try:
            root = ET.parse(junit).getroot()
        except (ET.ParseError, OSError):
            root = None
    return root


def _run_pytest(
    python: Path,
    copy: Path,
    tests: list[str],
    junit: Path,
    timeout: float,
    *,
    serial: bool = False,
) -> tuple[int, ET.Element | None]:
    try:
        proc = subprocess.run(
            [
                *(str(python), "-m", "pytest", "-q", f"--junitxml={junit}"),
                *(["-n", "0"] if serial else []),
                *tests,
            ],
            cwd=copy,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={
                **os.environ,
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": str(copy),
            },
        )
    except subprocess.TimeoutExpired:
        return -1, None
    return _exit_code(proc.returncode), _read_junit(junit)


def _run_bun(
    bun: Path, copy: Path, tests: list[str], junit: Path, timeout: float
) -> tuple[int, ET.Element | None]:
    args = [test if test.startswith("./") else f"./{test}" for test in tests]
    try:
        proc = subprocess.run(
            [
                str(bun),
                "test",
                "--reporter=junit",
                f"--reporter-outfile={junit}",
                *args,
            ],
            cwd=copy,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return -1, None
    except OSError as exc:
        _fail(f"bun could not be launched: {exc}", MutantState.RUNNER_MISSING)
    return _exit_code(proc.returncode), _read_junit(junit)


def _bun_reports_tests(root: ET.Element, tests: list[str]) -> bool:
    files = {case.get("file", "") for case in root.findall(".//testcase")}
    return all(Path(test).as_posix() in files for test in tests)


def _select_runner(worktree: Path, runner: str | None) -> str:
    if runner is not None:
        return runner
    bun_lock = (worktree / "bun.lock").exists() or (worktree / "bun.lockb").exists()
    has_pytest_venv = (worktree / ".venv" / "bin" / "python").exists()
    return "bun" if bun_lock and not has_pytest_venv else "pytest"


def _validate_command_flags(
    runner: str | None,
    build: str | None,
    test_cmd: str | None,
    *,
    refuse: bool = False,
) -> None:
    usage = failure_contract.SharedState.USAGE
    if runner not in (None, "pytest", "bun", "command"):
        _fail("unknown test runner", usage)
    if (build is not None or test_cmd is not None) and runner != "command":
        _fail("--build/--test-cmd require --runner command", usage)
    if runner == "command" and (refuse or not (test_cmd and test_cmd.strip())):
        _fail("invalid flags for --runner command", usage)


def _command_trial(
    copy: Path, out: Path, build: str | None, test_cmd: str, timeout: float
) -> str:
    deadline = time.monotonic() + timeout
    out.mkdir()
    for command, final in ((build, False), (test_cmd, True)):
        if command is None:
            continue
        left = deadline - time.monotonic()
        if left <= 0:
            return "timed-out"
        proc = subprocess.Popen(
            ["bash", "-c", command],
            cwd=copy,
            env={**os.environ, "OUT": str(out)},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            code = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            code = None
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        if code is None:
            return "timed-out"
        if final:
            if code == 0:
                return "all-passed"
            return "test-error" if code in (126, 127) else "caught"
        if code != 0:
            return "build-error"


def _snapshot_oid(proc: subprocess.CompletedProcess[str] | None, what: str) -> str:
    if proc is None or proc.returncode != 0:
        detail = "" if proc is None else (proc.stderr.strip() or proc.stdout.strip())
        _fail(f"{what}: {detail}", MutantState.SNAPSHOT_FAILED)
    return proc.stdout.rstrip("\n")


def _staged_snapshot(worktree: Path) -> str:
    """Snapshot the staged index as an unreferenced commit, without writing
    the live index, creating a ref, or touching the worktree."""
    gitdir = _git(["rev-parse", "--absolute-git-dir"], worktree)
    if gitdir is None or gitdir.returncode != 0 or not gitdir.stdout.strip():
        _fail("could not resolve the worktree git dir", MutantState.SNAPSHOT_FAILED)
    try:
        with tempfile.TemporaryDirectory(prefix="foreman-mutants-index-") as scratch:
            index_copy = Path(scratch) / "index"
            shutil.copyfile(Path(gitdir.stdout.strip()) / "index", index_copy)
            env = {"GIT_INDEX_FILE": str(index_copy)}
            tree = _snapshot_oid(_git(["write-tree"], worktree, env=env), "write-tree")
    except OSError as exc:
        _fail(f"could not copy the staged index: {exc}", MutantState.SNAPSHOT_FAILED)
    commit = _git(["commit-tree", tree, "-p", "HEAD", "-m", "staged mutants"], worktree)
    return _snapshot_oid(commit, "commit-tree")


_FLIPS: dict[type[ast.AST], type[ast.AST]] = {
    ast.Eq: ast.NotEq,
    ast.Lt: ast.LtE,
    ast.Gt: ast.GtE,
    ast.Is: ast.IsNot,
    ast.In: ast.NotIn,
    ast.And: ast.Or,
}
_FLIPS |= {new: old for old, new in _FLIPS.items()}


def _exit_code(code: int) -> int:
    return 128 - code if code < 0 else code


def _flipped(node: ast.AST) -> list[ast.AST]:
    """Copies of ``node``, each with one operator or constant flipped."""
    if isinstance(node, ast.BoolOp):
        op = type(node.op)
        inverse = _FLIPS[op]
        values = node.values
        return [
            ast.BoolOp(
                inverse(),
                [
                    ast.BoolOp(op(), values[: index + 1]) if index else values[0],
                    ast.BoolOp(op(), values[index + 1 :])
                    if index + 2 < len(values)
                    else values[-1],
                ],
            )
            for index in range(len(values) - 1)
        ]
    if isinstance(node, ast.Constant) and isinstance(node.value, bool):
        return [ast.Constant(not node.value)]
    if isinstance(node, ast.Constant) and type(node.value) is int and node.value < 2:
        return [ast.Constant(1 - node.value)]
    flips: list[ast.AST] = []
    if isinstance(node, ast.Compare):
        for index, op in enumerate(node.ops):
            ops = [*node.ops]
            ops[index] = _FLIPS[type(op)]()
            flips.append(ast.Compare(node.left, ops, node.comparators))
    return flips


@dataclass(frozen=True)
class GeneratedMutant:
    """One flip, as the bytes ``start:end`` of a file and what replaces them."""

    line: int
    start: int
    end: int
    new: str


def generate_mutants(source: str, lines: set[int]) -> list[GeneratedMutant]:
    """Every flip in ``source`` that starts on one of ``lines``, in file order."""
    starts = [0]  # by line number; ast counts columns in UTF-8 bytes
    for text in source.encode().split(b"\n"):
        starts.append(starts[-1] + len(text) + 1)
    found = [
        GeneratedMutant(
            node.lineno,
            starts[node.lineno - 1] + node.col_offset,
            starts[node.end_lineno - 1] + node.end_col_offset,
            ast.unparse(flip),
        )
        for node in ast.walk(ast.parse(source))
        if getattr(node, "lineno", None) in lines
        or getattr(node, "end_lineno", None) in lines
        for flip in _flipped(node)
    ]
    return sorted(found, key=lambda mutant: mutant.start)


def _staged_mutants(
    worktree: Path, tests: list[str]
) -> list[tuple[str, str, GeneratedMutant]]:
    """``(file, staged text, mutant)`` for the staged diff, one file at a time in turn.

    Test files are left out: a changed test says nothing about the source.
    """

    def git(*argv: str) -> str:
        return _snapshot_oid(_git(argv, worktree), "could not read the staged diff")

    names = git("diff", "--cached", "--name-only", "-z", "--diff-filter=d", "*.py")
    test_paths = {Path(test).as_posix() for test in tests}
    per_file: list[list[tuple[str, str, GeneratedMutant]]] = []
    for name in filter(None, names.split("\0")):
        if name in test_paths or Path(name).name.startswith("test_"):
            continue
        hunks = re.findall(
            r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@",
            git(
                "diff",
                "--cached",
                "--no-ext-diff",
                "--no-textconv",
                "--no-color",
                "-U0",
                "--",
                name,
            ),
            re.MULTILINE,
        )
        lines = {
            int(at) + step for at, count in hunks for step in range(int(count or 1))
        }
        if not lines:
            continue
        source = git("show", f":{name}")
        per_file.append([(name, source, m) for m in generate_mutants(source, lines)])
    return [m for turn in zip_longest(*per_file) for m in turn if m is not None]


def mutants(
    *,
    worktree: Path,
    tests: list[str],
    mutants: list[tuple[str, str, str]],
    python: Path | None = None,
    runner: str | None = None,
    bun: Path | None = None,
    staged: bool = False,
    deadline: float | None = None,
    serial: bool = False,
    build: str | None = None,
    test_cmd: str | None = None,
) -> list[tuple[str, bool, str]]:
    """Run a mutation check; returns [(file, caught, reason), ...].

    With a ``deadline`` (``time.monotonic``), returns what finished before it.
    """

    def time_left() -> float:
        return _MUTANT_TIMEOUT if deadline is None else deadline - time.monotonic()

    worktree_path = worktree.resolve()
    if not staged and not _worktree_clean(worktree_path):
        _fail("worktree is not clean", LandState.WORKTREE_DIRTY)
    _validate_command_flags(runner, build, test_cmd)
    runner = _select_runner(worktree_path, runner)
    if serial and runner != "pytest":
        _fail("--serial works only with pytest", failure_contract.SharedState.USAGE)
    if runner == "pytest":
        if python is None:
            python = worktree_path / ".venv" / "bin" / "python"
        if not python.exists():
            _fail(f"python {python} does not exist", MutantState.SNAPSHOT_FAILED)
        run_tests = partial(_run_pytest, serial=True) if serial else _run_pytest
        executable = python
    elif runner == "bun":
        bun_path = Path(bun) if bun is not None else None
        if bun_path is None:
            found = shutil.which("bun")
            bun_path = Path(found) if found else None
        if bun_path is not None:
            bun_path = bun_path.resolve()
        if (
            bun_path is None
            or not bun_path.is_file()
            or not os.access(bun_path, os.X_OK)
        ):
            _fail(
                "bun executable not found or not executable",
                MutantState.RUNNER_MISSING,
            )
        run_tests = _run_bun
        executable = bun_path

    if staged:
        full_sha = _staged_snapshot(worktree_path)
    else:
        full_sha, head_problem = worktree_provenance.read_head(worktree_path)
        if head_problem is not None or full_sha is None:
            _fail(
                f"cannot read the worktree HEAD: {head_problem}",
                MutantState.SNAPSHOT_FAILED,
            )

    tmp = Path(tempfile.mkdtemp(prefix="foreman-mutants-"))
    copy = tmp / "repo"
    try:
        clone = _git(
            ["clone", "--shared", "--no-checkout", str(worktree_path), str(copy)],
            worktree_path,
        )
        if clone is None or clone.returncode != 0:
            _fail(
                "could not clone the worktree into a throwaway copy",
                MutantState.SNAPSHOT_FAILED,
            )
        checkout = _git(["checkout", "--detach", full_sha], copy)
        if checkout is None or checkout.returncode != 0:
            _fail(
                "could not detach the copy at the reviewed sha",
                MutantState.SNAPSHOT_FAILED,
            )
        for rel in tests:
            test_path = _inside_copy(copy, rel)
            if runner == "bun" and not test_path.is_file():
                _fail(
                    f"named bun test {rel!r} is not a regular file in the copy",
                    MutantState.BASELINE_FAILED,
                )
        for file, _old, _new in mutants:
            _inside_copy(copy, file, require_file=True)

        def link_dependencies() -> None:
            for package in ("", "pi", "opencode"):
                dependencies = worktree_path / package / "node_modules"
                if not dependencies.is_dir():
                    continue
                destination_parent = copy / package
                if not destination_parent.is_dir():
                    continue
                try:
                    (destination_parent / "node_modules").symlink_to(
                        dependencies, target_is_directory=True
                    )
                except OSError:
                    _fail(
                        "could not link node_modules into the throwaway copy",
                        MutantState.SNAPSHOT_FAILED,
                    )

        link_dependencies()

        def reset_copy() -> None:
            reset = _git(["reset", "--hard", full_sha], copy)
            clean = _git(["clean", "-fdx"], copy)
            if (
                reset is None
                or reset.returncode != 0
                or clean is None
                or clean.returncode != 0
            ):
                _fail(
                    "could not reset the copy between trials",
                    MutantState.SNAPSHOT_FAILED,
                )

        baseline_xml = tmp / "baseline.xml"
        baseline_left = time_left()
        if baseline_left <= 0:
            return []
        if runner == "command":
            short = deadline is not None and baseline_left < _MUTANT_TIMEOUT
            baseline = _command_trial(
                copy, tmp / "baseline", build, test_cmd or "", baseline_left
            )
            if baseline == "timed-out" and short:
                return []
            if baseline != "all-passed":
                _fail("baseline did not pass cleanly", MutantState.BASELINE_FAILED)
            code = 0
            root = ET.fromstring("<testsuite><testcase/></testsuite>")
        else:
            code, root = run_tests(executable, copy, tests, baseline_xml, baseline_left)
        if code == -1 and deadline is not None and baseline_left < _MUTANT_TIMEOUT:
            return []
        counts = _junit_counts(root)
        if runner == "bun" and root is not None and not _bun_reports_tests(root, tests):
            _fail(
                "baseline did not report every named test",
                MutantState.BASELINE_FAILED,
            )
        if code != 0 or counts.passing < 1 or counts.failures > 0 or counts.errors > 0:
            _fail("baseline did not pass cleanly", MutantState.BASELINE_FAILED)
        reset_copy()

        results: list[tuple[str, bool, str]] = []
        for index, (file, old, new) in enumerate(mutants):
            if deadline is not None and time_left() <= 0:
                break
            if old == new:
                results.append((file, False, "missing-target"))
                continue
            target = _inside_copy(copy, file, require_file=True)
            text = target.read_text(encoding="utf-8")
            count = text.count(old)
            if count == 0:
                results.append((file, False, "missing-target"))
                continue
            if count > 1:
                results.append((file, False, "ambiguous-target"))
                continue
            target.write_text(text.replace(old, new, 1), encoding="utf-8")
            junit = tmp / f"mutant-{index}.xml"
            junit.unlink(missing_ok=True)
            link_dependencies()
            trial_left = time_left()
            if trial_left <= 0:
                break
            if runner == "command":
                reason = _command_trial(
                    copy, tmp / f"mutant-{index}", build, test_cmd or "", trial_left
                )
                if reason == "timed-out":
                    if deadline is not None and trial_left < _MUTANT_TIMEOUT:
                        break
                    reset_copy()
                    _fail("a mutant run timed out", MutantState.MUTANT_TIMEOUT)
                results.append((file, reason == "caught", reason))
                reset_copy()
                continue
            code, root = run_tests(executable, copy, tests, junit, trial_left)
            if code == -1:
                if deadline is not None and trial_left < _MUTANT_TIMEOUT:
                    break
                reset_copy()
                _fail("a mutant run timed out", MutantState.MUTANT_TIMEOUT)
            if root is None:
                reset_copy()
                _fail(
                    "a mutant's junitxml report could not be read",
                    MutantState.REPORT_UNREADABLE,
                )
            covered = runner != "bun" or _bun_reports_tests(root, tests)
            counts = _junit_counts(root)
            tests_ran = counts.total >= 1
            failures = counts.failures >= 1
            no_errors = counts.errors == 0
            if not covered:
                results.append((file, False, "test-error"))
            elif code == 1 and tests_ran and failures and no_errors:
                results.append((file, True, "caught"))
            elif code == 1 and tests_ran and no_errors and not failures:
                results.append((file, False, "all-passed"))
            elif code == 1 and not no_errors:
                results.append((file, False, "test-error"))
            elif not tests_ran:
                results.append((file, False, "zero-tests"))
            else:
                results.append((file, False, "all-passed"))
            reset_copy()
        return results
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def cmd_land(args: argparse.Namespace) -> None:
    land(
        slug=args.slug,
        sha=args.sha,
        agent=args.agent,
        pane=args.pane,
        coverage_path=Path(args.coverage),
        verifier_token_file=args.verifier_token_file,
        evidence=list(args.evidence or []),
        worktree=Path(args.worktree) if args.worktree else None,
        quiet=getattr(args, "quiet", False),
    )


def _worktree_or_usage(path: str) -> Path:
    if not str(path).strip():
        _fail("--worktree needs a path", failure_contract.SharedState.USAGE)
    root = _worktree_root(str(path))
    if root is None:
        _fail(f"{path} is not a git worktree", failure_contract.SharedState.USAGE)
    return root


def cmd_checks(args: argparse.Namespace) -> None:
    _run_landing_checks(_worktree_or_usage(args.worktree))


def cmd_landing_route(args: argparse.Namespace) -> None:
    print(_landing_route(_worktree_or_usage(args.worktree)))


def _report_generated(args: argparse.Namespace) -> None:
    """Run generated mutants and report survivors; never fails on one."""
    deadline = time.monotonic() + _GENERATED_SECONDS
    found = _staged_mutants(Path(args.worktree), args.tests)
    if not found:
        print("generated: 0 run, 0 caught, 0 skipped")
        return
    chosen = found[:_GENERATED_LIMIT]
    changes: list[str] = []
    triples: list[tuple[str, str, str]] = []
    for name, source, mutant in chosen:
        data = source.encode()
        old = data[mutant.start : mutant.end].decode()
        changed = data[: mutant.start] + mutant.new.encode() + data[mutant.end :]
        change = f"{name}:{mutant.line}: {old} -> {mutant.new}"
        changes.append(change.replace("\n", "\\n").replace("\r", "\\r"))
        triples.append((name, source, changed.decode()))
    results = mutants(
        worktree=Path(args.worktree),
        tests=args.tests,
        mutants=triples,
        runner=args.runner,
        staged=True,
        deadline=deadline,
        serial=args.serial,
    )
    for change, (_file, caught, reason) in zip(changes, results, strict=False):
        if not caught:
            print(f"not caught:{reason}: {change}")
    caught_count = sum(caught for _file, caught, _reason in results)
    print(
        f"generated: {len(results)} run, {caught_count} caught, "
        f"{len(found) - len(results)} skipped"
    )


def cmd_mutants(args: argparse.Namespace) -> None:
    generate = getattr(args, "generate", False)
    build = getattr(args, "build", None)
    test_cmd = getattr(args, "test_cmd", None)
    runner = getattr(args, "runner", None)
    serial = getattr(args, "serial", False)
    _validate_command_flags(runner, build, test_cmd, refuse=generate or serial)
    if generate:
        _report_generated(args)
        return
    triples: list[tuple[str, str, str]] = [
        (t[0], t[1], t[2]) for t in (args.mutant or [])
    ]
    results = mutants(
        worktree=Path(args.worktree),
        tests=list(args.tests or []),
        mutants=triples,
        runner=runner,
        staged=getattr(args, "staged", False),
        serial=serial,
        build=build,
        test_cmd=test_cmd,
    )
    caught_count = 0
    for file, caught, reason in results:
        if caught:
            caught_count += 1
            print(f"caught: {file}")
        else:
            print(f"not caught:{reason}: {file}")
    if caught_count != len(results):
        raise failure_contract.DeclaredResult(1)


def cmd_size_check(args: argparse.Namespace) -> None:
    """Report staged additions against a pinned budget and exact diff."""
    try:
        budget_bytes = Path(args.budget).read_bytes()
        budget = json.loads(budget_bytes)
    except (OSError, ValueError) as exc:
        _fail(str(exc), SizeState.INVALID_SIZE_BUDGET)
    budget_digest = hashlib.sha256(budget_bytes).hexdigest()
    if budget_digest != args.budget_sha256:
        _fail(
            "size budget digest does not match the brief", SizeState.INVALID_SIZE_BUDGET
        )
    allowed = {
        "base",
        "production_added",
        "test_added",
        "test_roots",
        "no_new_test_files",
    }
    if not isinstance(budget, dict) or budget.keys() - allowed:
        _fail(
            "size budget must be a JSON object with known fields",
            SizeState.INVALID_SIZE_BUDGET,
        )
    base = budget.get("base")
    if not isinstance(base, str) or not re.fullmatch(
        r"[0-9a-f]{40}(?:[0-9a-f]{24})?", base
    ):
        _fail("base must be a full Git commit SHA", SizeState.INVALID_SIZE_BUDGET)
    limits = {
        "production": budget.get("production_added"),
        "tests": budget.get("test_added"),
    }
    if any(type(limit) is not int or limit < 0 for limit in limits.values()):
        _fail(
            "production_added and test_added must be nonnegative integers",
            SizeState.INVALID_SIZE_BUDGET,
        )
    roots = budget.get("test_roots")
    if (
        not isinstance(roots, list)
        or not roots
        or any(
            not isinstance(root, str)
            or "\0" in root
            or any(part in ("", ".", "..") for part in root.split("/"))
            for root in roots
        )
    ):
        _fail(
            "test_roots must name repository-relative directories without trailing slashes",
            SizeState.INVALID_SIZE_BUDGET,
        )
    prohibit = budget.get("no_new_test_files", False)
    if not isinstance(prohibit, bool):
        _fail("no_new_test_files must be a boolean", SizeState.INVALID_SIZE_BUDGET)

    if any(
        os.environ.get(name)
        for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
    ):
        _fail(
            "Git environment overrides the requested worktree or index",
            SizeState.SIZE_SNAPSHOT_UNREADABLE,
        )
    snapshot = cli_common.staged_git_diff(args.worktree, base=base)
    if snapshot is None:
        _fail(
            "Git could not read the staged diff against the pinned base",
            SizeState.SIZE_SNAPSHOT_UNREADABLE,
        )
    try:
        entries, additions = cli_common.parse_raw_numstat(snapshot)
    except ValueError as exc:
        _fail(str(exc), SizeState.SIZE_SNAPSHOT_UNREADABLE)
    paths = {entry[-1] for entry in entries}
    if (
        paths != additions.keys()
        or len(paths) != len(entries)
        or any(status not in {"A", "D", "M", "T"} for _, _, _, _, status, _ in entries)
    ):
        _fail(
            "Git raw and numstat paths differ or the index has unresolved statuses",
            SizeState.SIZE_SNAPSHOT_UNREADABLE,
        )

    fingerprint = hashlib.sha256(budget_bytes + b"\0" + snapshot).hexdigest()
    if args.expect_fingerprint is not None and args.expect_fingerprint != fingerprint:
        _fail(
            "staged size fingerprint changed since review",
            SizeState.SIZE_SNAPSHOT_CHANGED,
        )

    counts = dict.fromkeys(limits, 0)
    unmeasured: dict[str, list[str]] = {key: [] for key in limits}
    new_tests: list[str] = []
    for old_mode, new_mode, _, _, status, path in entries:
        count = additions[path]
        is_test = any(path.startswith(root + "/") for root in roots)
        group = "tests" if is_test else "production"
        if count is None or "160000" in (old_mode, new_mode):
            unmeasured[group].append(path)
        else:
            counts[group] += count
        if is_test and status == "A":
            new_tests.append(path)

    excess = {key: max(0, counts[key] - limit) for key, limit in limits.items()}
    status = "within-target"
    if any(excess.values()) or any(unmeasured.values()):
        status = "needs-justification"
    # The line floor keeps a few lines over a tiny limit out of the far status.
    if any(over > 20 and over * 2 > limits[key] for key, over in excess.items()):
        status = "far-over-target"
    if prohibit and new_tests:
        status = "prohibited-test-files"
    print(
        json.dumps(
            {
                "status": status,
                "base": base,
                "budget_sha256": budget_digest,
                "fingerprint": fingerprint,
                "new_test_files": new_tests,
                **{
                    key: {
                        "added": counts[key],
                        "limit": limit,
                        "over_by": excess[key],
                        "unmeasured": unmeasured[key],
                    }
                    for key, limit in limits.items()
                },
            }
        )
    )


def build_parser() -> argparse.ArgumentParser:
    parser = failure_contract.ContractArgumentParser(
        script="foreman_land",
        description="The foreman's landing, mutant and staged-size checks.",
    )
    verbosity_parent = argparse.ArgumentParser(add_help=False)
    cli_common.add_verbosity_args(verbosity_parent)

    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    land_parser = subparsers.add_parser(
        "land", help="land a reviewed item", parents=[verbosity_parent]
    )
    land_parser.add_argument("slug", metavar="<slug>")
    land_parser.add_argument("--sha", required=True, metavar="<reviewed>")
    land_parser.add_argument("--agent", required=True, metavar="<agent>")
    land_parser.add_argument("--pane", required=True, metavar="<pane>")
    land_parser.add_argument("--coverage", required=True, metavar="<file>")
    land_parser.add_argument("--verifier-token-file", required=True, metavar="<file>")
    land_parser.add_argument("--evidence", action="append", default=[], metavar="<cmd>")
    land_parser.add_argument(
        "--worktree",
        default=None,
        metavar="<path>",
        help="item worktree; land against its repository, not the caller's",
    )

    mutants_parser = subparsers.add_parser(
        "mutants", help="run a mutation check", parents=[verbosity_parent]
    )
    mutants_parser.add_argument("--worktree", required=True, metavar="<path>")
    mutants_parser.add_argument(
        "--tests", action="append", required=True, metavar="<file>"
    )
    source_group = mutants_parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument(
        "--mutant", action="append", metavar=("FILE", "OLD", "NEW"), nargs=3
    )
    source_group.add_argument(
        "--generate",
        action="store_true",
        help="report-only: mutate the Python lines the staged diff adds (implies --staged)",
    )
    mutants_parser.add_argument(
        "--runner",
        choices=("pytest", "bun", "command"),
        default=None,
        metavar="{pytest,bun,command}",
        help="test runner (default: bun lockfile present and no .venv/bin/python, else pytest)",
    )
    mutants_parser.add_argument("--build", metavar="<cmd>", help="build ($OUT fresh)")
    mutants_parser.add_argument("--test-cmd", metavar="<cmd>", help="test with $OUT")
    mutants_parser.add_argument(
        "--staged",
        action="store_true",
        help="test the staged index instead of refusing a dirty worktree",
    )
    mutants_parser.add_argument(
        "--serial",
        action="store_true",
        help="run pytest in one process, in --tests order (needs pytest-xdist)",
    )
    size_parser = subparsers.add_parser(
        "size-check",
        help="measure staged additions against the brief",
        parents=[verbosity_parent],
    )
    size_parser.add_argument("--worktree", required=True, metavar="<path>")
    size_parser.add_argument("--budget", required=True, metavar="<file>")
    size_parser.add_argument("--budget-sha256", required=True, metavar="<digest>")
    size_parser.add_argument(
        "--expect-fingerprint",
        metavar="<digest>",
        help="refuse if the staged report has changed",
    )
    checks_parser = subparsers.add_parser(
        "checks",
        help="run the repository's declared landing checks",
        parents=[verbosity_parent],
    )
    checks_parser.add_argument("--worktree", required=True, metavar="<path>")
    route_parser = subparsers.add_parser(
        "landing-route",
        help="print the repository's declared landing route",
        parents=[verbosity_parent],
    )
    route_parser.add_argument("--worktree", required=True, metavar="<path>")
    return parser


def _run_main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    subcommand = args.subcommand
    if subcommand == "land":
        cmd_land(args)
    elif subcommand == "mutants":
        cmd_mutants(args)
    elif subcommand == "size-check":
        cmd_size_check(args)
    elif subcommand == "checks":
        cmd_checks(args)
    elif subcommand == "landing-route":
        cmd_landing_route(args)


def main() -> None:
    try:
        failure_contract.run_command(
            "foreman_land",
            _run_main,
            advice=_ADVICE,
            passthrough=(migration_lock.MigrationLockBusy,),
        )
    except migration_lock.MigrationLockBusy as exc:
        failure_contract.print_migration_lock_refusal(
            "foreman_land", str(exc), state=exc.state, prefix="foreman_land"
        )


if __name__ == "__main__":
    main()
