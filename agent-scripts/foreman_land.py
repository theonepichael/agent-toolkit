#!/usr/bin/env python3
"""foreman_land.py — the foreman's landing and mutant checks as one command.

``land`` takes a reviewed item's slug and reviewed commit and does the
mechanical tail of a landing in order — validate, record evidence, gate-pass,
fast-forward merge, push, review, approve, cleanup, close the worker's tab —
reading every external tool through its machine output and stopping on the first
failed step with a classified failure footer. ``mutants`` runs a mutation check
in a throwaway copy of the reviewed commit that cannot report a false catch.

Usage:
    foreman_land.py land <slug> --sha <reviewed> --agent <agent> --pane <pane> \
        --coverage <file> --verifier-token-file <file> [--evidence <cmd>]... \
        [--worktree <path>]
        land a reviewed item: validate, record evidence, gate-pass, merge,
        push, review, approve, cleanup, close.
    foreman_land.py mutants --worktree <path> --tests <file>... \
        --mutant <file> <old> <new> [--mutant ...]
        run a mutation check against a throwaway copy of the worktree's
        reviewed commit; exit non-zero if any mutant is not caught.

Flags: --evidence (repeatable, one shell command per flag), --worktree (override
the worktree path; still must be attributable to the slug), --tests/--mutant
(repeatable), --quiet/-q, --verbose/-v.
Env vars: none.
Files read: the coverage template, the digest, the item's foreman artifacts.
Files written: the foreman artifacts are deleted on cleanup (after cited-by),
and ``work_tracker.py run --result-file`` is handed a temp path.
Exit codes: 0 success; 2 classified failure with a failure-contract footer on
stderr naming one of the states below; 1 a surviving mutant (``mutants``, a
``DeclaredResult`` answer, no footer); 75 a migration-lock refusal.

Requires Python 3.12+.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import NoReturn

import agent_toolkit_paths
import cli_common
import failure_contract
import guard_rails
import migration_lock
import worktree_provenance

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "writer"

_SCRIPTS_DIR = Path(__file__).resolve().parent
_GIT_TIMEOUT = 30
_MUTANT_TIMEOUT = 600.0


class LandState(StrEnum):
    """Failure states for ``land``'s step boundary."""

    WRONG_CHECKOUT = "wrong-checkout"
    WORKTREE_DIRTY = "worktree-dirty"
    COVERAGE_MISMATCH = "coverage-mismatch"
    ITEM_UNREADY = "item-unready"
    RUN_REFUSED = "run-refused"
    RUN_NOT_RECORDED = "run-not-recorded"
    RUN_RESULT_UNREADABLE = "run-result-unreadable"
    EVIDENCE_FAILED = "evidence-failed"
    GATE_PASS_FAILED = "gate-pass-failed"
    MERGE_FAILED = "merge-failed"
    PUSH_FAILED = "push-failed"
    REVIEW_FAILED = "review-failed"
    APPROVE_FAILED = "approve-failed"
    PROVENANCE_UNVERIFIED = "provenance-unverified"
    WORKTREE_REMOVE_FAILED = "worktree-remove-failed"
    BRANCH_DELETE_FAILED = "branch-delete-failed"
    CLOSE_FAILED = "close-failed"


class MutantState(StrEnum):
    """Failure states for ``mutants``'s script-level boundary."""

    BASELINE_FAILED = "baseline-failed"
    SNAPSHOT_FAILED = "snapshot-failed"
    REPORT_UNREADABLE = "report-unreadable"
    MUTANT_TIMEOUT = "mutant-timeout"


_ADVICE: dict[failure_contract.SharedState | LandState | MutantState, str] = {
    LandState.WRONG_CHECKOUT: (
        "confirm the main checkout is on the merge target and the worktree HEAD "
        "is the reviewed commit, then rerun"
    ),
    LandState.WORKTREE_DIRTY: (
        "settle the worktree's uncommitted or untracked changes (shunt or commit "
        "them) before rerunning"
    ),
    LandState.COVERAGE_MISMATCH: (
        "fix the coverage file so its keys are 1..N and every run:<N> index is "
        "inside the evidence list, then rerun"
    ),
    LandState.ITEM_UNREADY: (
        "start or review the item so it is in-progress or in-review with a "
        "required gate before landing"
    ),
    LandState.RUN_REFUSED: (
        "the work_tracker run refused before executing the command; read the "
        "error above, correct it, and rerun (the command may not have run)"
    ),
    LandState.RUN_NOT_RECORDED: (
        "the command ran but its run evidence was not recorded; report that and "
        "do not rerun the command"
    ),
    LandState.RUN_RESULT_UNREADABLE: (
        "the run result file is missing or malformed; inspect it and rerun"
    ),
    LandState.EVIDENCE_FAILED: (
        "the evidence command failed (nonzero exit); fix the underlying failure "
        "and rerun"
    ),
    LandState.GATE_PASS_FAILED: (
        "gate-pass failed; read the error above and rerun from gate-pass"
    ),
    LandState.MERGE_FAILED: (
        "the fast-forward merge failed; nothing was pushed; resolve in the main "
        "checkout and rerun"
    ),
    LandState.PUSH_FAILED: (
        "the push may not have happened; inspect 'git rev-parse main origin/main' "
        "and retry the push or fix forward — never reset or force-push"
    ),
    LandState.REVIEW_FAILED: (
        "review failed; read the error above and rerun from review"
    ),
    LandState.APPROVE_FAILED: (
        "approve failed; read the error above and rerun from approve"
    ),
    LandState.PROVENANCE_UNVERIFIED: (
        "an ignored file under a provenance root is not byte-identical in the "
        "main checkout; confirm the copy before removing the worktree"
    ),
    LandState.WORKTREE_REMOVE_FAILED: (
        "the worktree could not be removed; inspect the error above and remove it "
        "manually"
    ),
    LandState.BRANCH_DELETE_FAILED: (
        "the branch could not be deleted; inspect the error above and delete it "
        "manually (never -D)"
    ),
    LandState.CLOSE_FAILED: (
        "the worker tab could not be closed; inspect the error above and close it "
        "manually (never --force)"
    ),
    MutantState.BASELINE_FAILED: (
        "the named tests did not pass a clean baseline; fix the tests or the test "
        "list and rerun"
    ),
    MutantState.SNAPSHOT_FAILED: (
        "the worktree could not be snapshotted; inspect the error above and rerun"
    ),
    MutantState.REPORT_UNREADABLE: (
        "pytest's junitxml report could not be read; inspect it and rerun"
    ),
    MutantState.MUTANT_TIMEOUT: (
        "a mutant run timed out; inspect the mutant and rerun"
    ),
    failure_contract.SharedState.USAGE: (
        "run it with --help, correct the arguments, then rerun"
    ),
    failure_contract.SharedState.INTERRUPTED: "rerun unless it was deliberate",
    failure_contract.SharedState.UNCLASSIFIED: "stop and report the error above",
}


def _fail(
    message: str,
    state: failure_contract.SharedState | LandState | MutantState,
) -> NoReturn:
    print(failure_contract.redact_markers(message, "foreman_land"), file=sys.stderr)
    raise failure_contract.FailureExit(2, state)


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


def _git(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str] | None:
    return cli_common.run_git(list(argv), cwd=cwd, timeout=_GIT_TIMEOUT)


def _current_branch(cwd: Path) -> str:
    proc = _git(["symbolic-ref", "--short", "HEAD"], cwd)
    if proc is None or proc.returncode != 0 or not proc.stdout.strip():
        _fail(f"cannot read the current branch in {cwd}", LandState.WRONG_CHECKOUT)
    return proc.stdout.strip()


def _merge_target(cwd: Path, integration_branch: str | None) -> str:
    """Bare branch name of the merge target, or refuse. Reuses
    ``worktree_provenance._merge_target`` so the resolver matches what
    review/approve's ancestry check uses."""
    ref, problem = worktree_provenance._merge_target(cwd, integration_branch)
    if problem is not None or ref is None:
        _fail(problem or "no merge target could be resolved", LandState.WRONG_CHECKOUT)
    if ref.startswith("refs/heads/"):
        return ref[len("refs/heads/") :]
    return ref


def _resolve_worktree(
    cwd: Path, slug: str, worktree_opt: Path | None
) -> tuple[Path, str | None]:
    """(worktree path, branch name) for ``slug``. The dev_status marker wins:
    a marker naming another slug refuses even when the branch matches; without
    a marker the branch must be ``slug``."""
    records, problem = worktree_provenance._worktree_records(cwd)
    if problem is not None:
        _fail(f"git worktree list: {problem}", LandState.WRONG_CHECKOUT)
    by_branch = {p.resolve(): b for p, b, _prunable in records if b}
    candidate: Path | None = worktree_opt
    if candidate is None:
        for path, branch, _prunable in records:
            if branch == slug and path.is_dir() and path.resolve() != cwd.resolve():
                candidate = path
                break
    if candidate is None or not candidate.is_dir():
        _fail(f"no worktree found for {slug}", LandState.WRONG_CHECKOUT)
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
        _fail(f"cannot resolve {sha!r} to a commit", LandState.WRONG_CHECKOUT)
    return proc.stdout.strip()


def _worktree_clean(worktree: Path) -> bool:
    proc = _git(["status", "--porcelain", "--untracked-files=all"], worktree)
    if proc is None:
        _fail("git status failed in the worktree", LandState.WORKTREE_DIRTY)
    return proc.returncode == 0 and not proc.stdout.strip()


def _show_item(tool_paths: ToolPaths, slug: str) -> dict:
    proc = _run_tool(tool_paths.work_tracker, ["show", slug], capture=True)
    _raise_on_child_75("work_tracker show", proc.returncode)
    if proc.returncode != 0:
        _fail(
            f"work_tracker show failed: {proc.stderr.strip()}",
            LandState.ITEM_UNREADY,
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
            f"item is {status!r}, not in-progress or in-review",
            LandState.ITEM_UNREADY,
        )
    if not isinstance(gate, dict) or not gate.get("required"):
        _fail("item has no required gate", LandState.ITEM_UNREADY)
    criteria = gate.get("criteria")
    if not isinstance(criteria, list) or not criteria:
        _fail("item gate has no criteria", LandState.ITEM_UNREADY)
    return criteria


def _validate_coverage(coverage: dict, evidence_count: int, criteria: list) -> dict:
    if not isinstance(coverage, dict) or not isinstance(coverage.get("coverage"), dict):
        _fail(
            "coverage file must be a {'coverage': {...}} object",
            LandState.COVERAGE_MISMATCH,
        )
    cov = coverage["coverage"]
    expected = {str(i) for i in range(1, len(criteria) + 1)}
    if set(cov.keys()) != expected:
        _fail(
            f"coverage keys {sorted(cov.keys())!r} do not match criteria "
            f"{sorted(expected)!r}",
            LandState.COVERAGE_MISMATCH,
        )
    for key, value in cov.items():
        if not isinstance(value, str):
            _fail(f"coverage {key} is not a string", LandState.COVERAGE_MISMATCH)
        if value.startswith("run:"):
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
        elif value.startswith("manual:"):
            if not value[len("manual:") :].strip():
                _fail(
                    f"coverage {key} has an empty manual note",
                    LandState.COVERAGE_MISMATCH,
                )
            continue
        else:
            _fail(
                f"coverage {key} must be run:<N> or manual:<note>",
                LandState.COVERAGE_MISMATCH,
            )
    return cov


def _record_evidence(
    tool_paths: ToolPaths, slug: str, worktree: Path, evidence: list[str], full_sha: str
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
            _raise_on_child_75("work_tracker run", proc.returncode)
            if proc.returncode != 0:
                _fail(
                    f"work_tracker run refused before executing evidence #{index} "
                    f"({cmd!r})",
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
            head = result.get("head")
            if head is not None and head != full_sha:
                _fail(
                    f"evidence #{index} ran at {head!r}, not the reviewed commit "
                    f"{full_sha!r}",
                    LandState.EVIDENCE_FAILED,
                )
            run_id = result.get("run_id")
            if not isinstance(run_id, str) or not run_id:
                _fail(
                    f"run result for evidence #{index} has no run_id",
                    LandState.RUN_RESULT_UNREADABLE,
                )
            run_ids.append(run_id)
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


def _foreman_files(slug: str) -> list[Path]:
    directory = foreman_dir()
    names = [
        f"{slug}-acceptance.json",
        f"{slug}-brief.md",
        f"{slug}-feedback-1.md",
        f"{slug}-feedback-2.md",
        f"{slug}-feedback-3.md",
        f"{slug}-digest.json",
        f"{slug}-coverage.json",
    ]
    candidates = [directory / name for name in names]
    subdir = directory / slug
    if subdir.is_dir():
        candidates.append(subdir)
    with_lock = candidates + [Path(str(p) + ".lock") for p in candidates]
    return [p for p in with_lock if p.exists()]


def _delete_files_under_lock(files: list[Path]) -> None:
    """Delete ``files`` (foreman artifacts) inside the migration scope."""
    with migration_lock.shared("foreman-land"):
        for path in files:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)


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
    for token in proc.stdout.split("\0"):
        if not token:
            continue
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
) -> None:
    """Land a reviewed item; raises ``FailureExit`` on the first failed step."""
    tools = tool_paths or default_tool_paths()
    main = (cwd or Path.cwd()).resolve()

    item = _show_item(tools, slug)
    criteria = _validate_item(item)
    integration_branch = item.get("integration_branch")
    if not isinstance(integration_branch, str):
        integration_branch = None
    target = _merge_target(main, integration_branch)
    if _current_branch(main) != target:
        _fail(
            f"main checkout is on {_current_branch(main)!r}, not the merge target "
            f"{target!r}",
            LandState.WRONG_CHECKOUT,
        )
    worktree_path, worktree_branch = _resolve_worktree(main, slug, worktree)
    full_sha = _full_sha(main, sha)
    head, head_problem = worktree_provenance.read_head(worktree_path)
    if head_problem is not None or head != full_sha:
        _fail(
            f"worktree HEAD is {head!r}, not the reviewed commit {full_sha!r}",
            LandState.WRONG_CHECKOUT,
        )
    if not _worktree_clean(worktree_path):
        _fail("worktree is not clean", LandState.WORKTREE_DIRTY)

    try:
        coverage = json.loads(coverage_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _fail(f"cannot read coverage file: {exc}", LandState.COVERAGE_MISMATCH)
    cov = _validate_coverage(coverage, len(evidence), criteria)

    _print_digest(slug)

    run_ids = _record_evidence(tools, slug, worktree_path, evidence, full_sha)

    head, head_problem = worktree_provenance.read_head(worktree_path)
    if head_problem is not None or head != full_sha:
        _fail(
            f"evidence moved the worktree to {head!r}, not the reviewed commit",
            LandState.WRONG_CHECKOUT,
        )
    if not _worktree_clean(worktree_path):
        _fail("worktree became dirty during evidence", LandState.WORKTREE_DIRTY)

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

    merge = _git(["merge", "--ff-only", full_sha], main)
    if merge is None or merge.returncode != 0:
        detail = "" if merge is None else (merge.stderr.strip() or merge.stdout.strip())
        _fail(
            f"fast-forward merge failed; nothing was pushed: {detail}",
            LandState.MERGE_FAILED,
        )
    push = _git(["push", "origin", target], main)
    if push is None or push.returncode != 0:
        detail = "" if push is None else (push.stderr.strip() or push.stdout.strip())
        _fail(f"git push failed: {detail}", LandState.PUSH_FAILED)

    _run_work_tracker_step(tools, ["review", slug], LandState.REVIEW_FAILED)
    _run_work_tracker_step(tools, ["approve", slug], LandState.APPROVE_FAILED)

    files = _foreman_files(slug)
    if files:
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

    if not _provenance_verified(worktree_path, main):
        _fail(
            "provenance check failed; the worktree was not removed",
            LandState.PROVENANCE_UNVERIFIED,
        )

    remove = _git(["worktree", "remove", str(worktree_path)], main)
    if remove is None or remove.returncode != 0:
        detail = (
            "" if remove is None else (remove.stderr.strip() or remove.stdout.strip())
        )
        _fail(f"git worktree remove failed: {detail}", LandState.WORKTREE_REMOVE_FAILED)
    branch_to_delete = worktree_branch or slug
    delete = _git(["branch", "-d", branch_to_delete], main)
    if delete is None or delete.returncode != 0:
        detail = (
            "" if delete is None else (delete.stderr.strip() or delete.stdout.strip())
        )
        _fail(f"git branch -d failed: {detail}", LandState.BRANCH_DELETE_FAILED)

    close = _run_tool(
        tools.herdr, ["close", agent, "--expect-pane", pane], capture=True
    )
    _raise_on_child_75("herdr close", close.returncode)
    if close.returncode != 0:
        _fail(
            f"herdr close failed: {close.stderr.strip() or close.stdout.strip()}",
            LandState.CLOSE_FAILED,
        )


def _snapshot(worktree: Path, sha: str) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="foreman-mutants-"))
    dest = tmp / "repo"
    clone = _git(
        ["clone", "--shared", "--no-checkout", str(worktree), str(dest)], worktree
    )
    if clone is None or clone.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        _fail(
            "could not clone the worktree into a throwaway copy",
            MutantState.SNAPSHOT_FAILED,
        )
    checkout = _git(["checkout", "--detach", sha], dest)
    if checkout is None or checkout.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        _fail(
            "could not detach the copy at the reviewed sha", MutantState.SNAPSHOT_FAILED
        )
    return dest


def _check_inside(copy: Path, rel: str) -> Path:
    """Reject a path that escapes the copy (absolute, ``..``, symlink)."""
    path = Path(rel)
    if path.is_absolute() or ".." in path.parts:
        _fail(f"mutant/test path {rel!r} escapes the copy", MutantState.SNAPSHOT_FAILED)
    resolved = (copy / path).resolve()
    if not resolved.is_relative_to(copy.resolve()):
        _fail(f"mutant/test path {rel!r} escapes the copy", MutantState.SNAPSHOT_FAILED)
    return resolved


def _constrained(copy: Path, rel: str) -> Path:
    """A ``--mutant`` file: inside the copy and a tracked regular file."""
    resolved = _check_inside(copy, rel)
    if not resolved.is_file():
        _fail(
            f"mutant/test path {rel!r} is not a tracked file in the copy",
            MutantState.SNAPSHOT_FAILED,
        )
    return resolved


def _run_pytest(
    python: Path, copy: Path, tests: list[str], junit: Path
) -> tuple[int, ET.Element | None]:
    try:
        proc = subprocess.run(
            [str(python), "-m", "pytest", "-q", f"--junitxml={junit}", *tests],
            cwd=copy,
            capture_output=True,
            text=True,
            timeout=_MUTANT_TIMEOUT,
            env={
                **os.environ,
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": str(copy),
            },
        )
    except subprocess.TimeoutExpired:
        return -1, None
    root = None
    if junit.exists():
        try:
            root = ET.parse(junit).getroot()
        except (ET.ParseError, OSError):
            root = None
    return proc.returncode, root


def _testcase_count(root: ET.Element | None) -> int:
    return 0 if root is None else len(root.findall(".//testcase"))


def _failure_count(root: ET.Element | None) -> int:
    return 0 if root is None else len(root.findall(".//testcase/failure"))


def _error_count(root: ET.Element | None) -> int:
    return 0 if root is None else len(root.findall(".//testcase/error"))


def _passing_count(root: ET.Element | None) -> int:
    """Testcases that actually passed (no failure/error/skipped child)."""
    if root is None:
        return 0
    count = 0
    for testcase in root.findall(".//testcase"):
        if (
            testcase.find("failure") is None
            and testcase.find("error") is None
            and testcase.find("skipped") is None
        ):
            count += 1
    return count


def mutants(
    *,
    worktree: Path,
    tests: list[str],
    mutants: list[tuple[str, str, str]],
    python: Path | None = None,
) -> list[tuple[str, bool, str]]:
    """Run a mutation check; returns [(file, caught, reason), ...]."""
    worktree_path = worktree.resolve()
    if python is None:
        python = worktree_path / ".venv" / "bin" / "python"
    if not python.exists():
        _fail(f"python {python} does not exist", MutantState.SNAPSHOT_FAILED)

    head, head_problem = worktree_provenance.read_head(worktree_path)
    if head_problem is not None or head is None:
        _fail(
            f"cannot read the worktree HEAD: {head_problem}",
            MutantState.SNAPSHOT_FAILED,
        )
    full_sha = head

    copy = _snapshot(worktree_path, full_sha)
    try:
        for rel in tests:
            _check_inside(copy, rel)
        for file, _old, _new in mutants:
            _constrained(copy, file)

        def clean_trial() -> None:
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

        junit = copy.parent / "baseline.xml"
        code, root = _run_pytest(python, copy, tests, junit)
        if (
            code != 0
            or root is None
            or _passing_count(root) < 1
            or _failure_count(root) > 0
            or _error_count(root) > 0
        ):
            _fail("baseline did not pass cleanly", MutantState.BASELINE_FAILED)
        clean_trial()

        results: list[tuple[str, bool, str]] = []
        for index, (file, old, new) in enumerate(mutants):
            if old == new:
                results.append((file, False, "missing-target"))
                continue
            target = _constrained(copy, file)
            text = target.read_text(encoding="utf-8")
            count = text.count(old)
            if count == 0:
                results.append((file, False, "missing-target"))
                continue
            if count > 1:
                results.append((file, False, "ambiguous-target"))
                continue
            target.write_text(text.replace(old, new, 1), encoding="utf-8")
            junit = copy.parent / f"mutant-{index}.xml"
            junit.unlink(missing_ok=True)
            code, root = _run_pytest(python, copy, tests, junit)
            if code == -1:
                clean_trial()
                _fail("a mutant run timed out", MutantState.MUTANT_TIMEOUT)
            if root is None:
                clean_trial()
                _fail(
                    "a mutant's junitxml report could not be read",
                    MutantState.REPORT_UNREADABLE,
                )
            tests_ran = _testcase_count(root) >= 1
            failures = _failure_count(root) >= 1
            no_errors = _error_count(root) == 0
            if code == 1 and tests_ran and failures and no_errors:
                results.append((file, True, "caught"))
            elif code == 1 and tests_ran and no_errors and not failures:
                results.append((file, False, "all-passed"))
            elif code == 1 and not no_errors:
                results.append((file, False, "test-error"))
            elif not tests_ran:
                results.append((file, False, "zero-tests"))
            else:
                results.append((file, False, "all-passed"))
            clean_trial()
        return results
    finally:
        shutil.rmtree(copy.parent, ignore_errors=True)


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
    )


def cmd_mutants(args: argparse.Namespace) -> None:
    triples: list[tuple[str, str, str]] = [
        (t[0], t[1], t[2]) for t in (args.mutant or [])
    ]
    results = mutants(
        worktree=Path(args.worktree), tests=list(args.tests or []), mutants=triples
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


def build_parser() -> argparse.ArgumentParser:
    parser = failure_contract.ContractArgumentParser(
        script="foreman_land",
        description="The foreman's landing and mutant checks as one command.",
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
    land_parser.add_argument("--worktree", default=None, metavar="<path>")

    mutants_parser = subparsers.add_parser(
        "mutants", help="run a mutation check", parents=[verbosity_parent]
    )
    mutants_parser.add_argument("--worktree", required=True, metavar="<path>")
    mutants_parser.add_argument(
        "--tests", action="append", required=True, metavar="<file>"
    )
    mutants_parser.add_argument(
        "--mutant",
        action="append",
        required=True,
        metavar=("FILE", "OLD", "NEW"),
        nargs=3,
    )
    return parser


def _run_main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    subcommand = args.subcommand
    if subcommand == "land":
        cmd_land(args)
    elif subcommand == "mutants":
        cmd_mutants(args)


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
