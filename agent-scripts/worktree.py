#!/usr/bin/env python3
"""worktree.py — automated worktree creation and dependency bootstrapping.

Provides a typed API and CLI tool to create or reuse git worktrees and
bootstrap project dependencies in a single step. Resolves repositories from
backlog item related_files, explicit CLI flags (--repo and --branch), or
the current working directory.

Usage:
    python3 ~/.agent-toolkit/scripts/worktree.py <slug|N> [flags]
    python3 ~/.agent-toolkit/scripts/worktree.py --repo <path> --branch <name> [flags]

Flags:
    --repo              Path to the git repository
    --branch            Branch name to create or attach
    --dest              Explicit target directory for the worktree
    --base              Start point for a newly created branch (default: the
                        item's integration_branch, else HEAD); must resolve
                        locally. Ignored, with a warning, when the branch
                        already exists
    --skip-bootstrap    Skip automatic dependency installation
    --force, -f         Pass --force to git worktree add
    --json              Emit structured result as JSON
    --quiet, -q         Suppress non-essential output
    --verbose, -v       Emit extra diagnostic messages to stderr

Exit codes:
    0: Success (worktree path printed to stdout)
    1: Worktree creation, resolution, or bootstrap failed
    2: Command-line syntax or argument error
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Literal

import cli_common
import failure_contract
import work_tracker_storage
import worktree_provenance

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "reader"
TOOLKIT_DATA_VIA = ("work_tracker_storage",)


class WorktreeError(Exception):
    """Raised when worktree resolution, creation, or bootstrapping fails.

    ``state`` names the failure-contract state for the footer. The class
    default ``invalid`` covers only "correct the input named above and rerun";
    a raise whose recovery differs passes its own state.
    """

    state: str = "invalid"

    def __init__(self, message: str, *, state: str | None = None) -> None:
        super().__init__(message)
        self.state = state if state is not None else type(self).state


class WorktreeState(StrEnum):
    """The failure states ``worktree.py`` can name in its footer.

    One member per distinct next step; the advice lives in :data:`_ADVICE`.
    ``interrupted`` and ``unclassified`` are the shared states every converted
    script carries (``failure_contract.SharedState``).
    """

    INVALID = "invalid"
    DEST_EXISTS = "dest-exists"
    GIT_FAILED = "git-failed"
    BASE_UNRESOLVABLE = "base-unresolvable"
    WORKTREE_ADD_TIMEOUT = "worktree-add-timeout"
    MARKER_WRITE_FAILED = "marker-write-failed"
    BOOTSTRAP_FAILED = "bootstrap-failed"
    STORE_UNREADABLE = "store-unreadable"


_ADVICE: dict[WorktreeState | failure_contract.SharedState, str] = {
    WorktreeState.INVALID: "correct the input named above and rerun",
    WorktreeState.DEST_EXISTS: (
        "the destination path already exists and is not this worktree — "
        "inspect it, point --dest at a fresh path, and ask the user before "
        "removing what is there"
    ),
    WorktreeState.GIT_FAILED: "fix the git error shown above, then rerun",
    WorktreeState.BASE_UNRESOLVABLE: (
        "the base to branch from does not resolve locally — correct --base "
        "(or the item's integration_branch) first; create the local branch "
        "(`git branch <base> origin/<base>`) only if it exists on the remote, "
        "then rerun"
    ),
    WorktreeState.WORKTREE_ADD_TIMEOUT: (
        "check `git -C <path> status`; drop an incomplete checkout with "
        "`git -C <repo> worktree remove --force <path>`, then rerun"
    ),
    WorktreeState.MARKER_WRITE_FAILED: (
        "the worktree was created but its provenance marker could not be "
        "written — check the error above, verify the checkout, then rerun to write it"
    ),
    WorktreeState.BOOTSTRAP_FAILED: (
        "the worktree was created but dependencies failed to install — fix the "
        "bootstrap error shown above, then rerun (or pass --skip-bootstrap)"
    ),
    WorktreeState.STORE_UNREADABLE: (
        "stop and report the file and error above; do not edit, recreate or "
        "restore the store yourself"
    ),
    failure_contract.SharedState.USAGE: (
        "run it with --help, correct the arguments, then rerun"
    ),
    failure_contract.SharedState.INTERRUPTED: (
        "rerun if the interruption was not deliberate"
    ),
    failure_contract.SharedState.UNCLASSIFIED: "stop and report the error above",
}


BaseSource = Literal["--base", "integration_branch", "HEAD"]

# `git worktree add` is the one write in this module: it checks out a whole
# working tree and runs filters and post-checkout hooks, so a kill mid-checkout
# is what leaves a half-populated directory and a stale registration behind. It
# therefore gets a far larger budget than the read-only probes, which keep
# cli_common.run_git's default.
WORKTREE_ADD_TIMEOUT_SECONDS = 300.0


@dataclass(frozen=True)
class WorktreeConfig:
    """Configuration for worktree creation and bootstrapping."""

    repo: Path
    branch: str
    worktree_path: Path
    skip_bootstrap: bool = False
    force: bool = False
    quiet: bool = False
    # Backlog item slug this worktree was created for, when a real item was
    # resolved (independent of how the repo was selected: `worktree.py <item>
    # --repo <repo>` is the documented multi-repo invocation and must still
    # stamp). None for ad-hoc --repo/--branch work.
    slug: str | None = None
    # Start point for a newly created branch: an explicit --base, else the
    # item's integration_branch, else None (git's implicit HEAD). Items that
    # land on an integration branch (e.g. release-1) must not fork from main.
    base: str | None = None
    base_source: BaseSource = "HEAD"


@dataclass(frozen=True)
class WorktreeResult:
    """Outcome of a worktree creation or reuse operation."""

    worktree_path: Path
    branch: str
    reused: bool
    bootstrap_executed: bool
    bootstrap_command: list[str] | None = None
    diagnostics: tuple[str, ...] = ()
    # Set only when this call created the branch; None on attach/reuse.
    base: str | None = None
    base_source: BaseSource | None = None
    base_commit: str | None = None
    warnings: tuple[str, ...] = ()


def result_payload(result: WorktreeResult) -> dict[str, object]:
    """JSON payload for a worktree result, shared by both CLIs."""
    return {
        "worktree_path": str(result.worktree_path),
        "branch": result.branch,
        "reused": result.reused,
        "bootstrap_executed": result.bootstrap_executed,
        "bootstrap_command": result.bootstrap_command,
        "diagnostics": list(result.diagnostics),
        "base": result.base,
        "base_source": result.base_source,
        "base_commit": result.base_commit,
        "warnings": list(result.warnings),
    }


def find_repo_for_path(path: Path) -> Path | None:
    """Find the enclosing git repository's main checkout for a given path.

    A linked-worktree path resolves to the main checkout only when the common
    git dir is that checkout's own ``.git``; otherwise (``--separate-git-dir``
    or bare) to its own ``--show-toplevel``.
    """
    p = path.resolve() if path.is_absolute() else (Path.cwd() / path).resolve()
    while not p.exists() and p != p.parent:
        p = p.parent
    if not p.exists():
        return None
    dir_to_check = p if p.is_dir() else p.parent
    try:
        git_dir = _git_dir(dir_to_check)
        common = _git_common_dir(dir_to_check)
    except Exception:
        return None
    if git_dir is None or common is None:
        return None
    # Linked worktree of a normal repo: main checkout is the common dir's parent.
    if (
        git_dir != common
        and _git_dir(common.parent) == common
        and _show_toplevel(common.parent) == common.parent
    ):
        return common.parent
    return _show_toplevel(dir_to_check)


def resolve_backlog_item(
    slug_or_id: str, items_path: Path | None = None
) -> dict[str, object] | None:
    """Look up a backlog item by slug or numeric position using work_tracker_storage."""
    try:
        import work_tracker_storage

        items = work_tracker_storage.load_items(items_path)
    except work_tracker_storage.StoreLoadError:
        raise
    except Exception:
        return None

    for item in items:
        if item.get("id") == slug_or_id:
            return item

    if slug_or_id.isdigit():
        try:
            import work_tracker_impl

            pending = work_tracker_storage.load_pending()
            kind, resolved_slug = work_tracker_impl.resolve_id(
                slug_or_id, items, pending
            )
            if kind == "backlog":
                for item in items:
                    if item.get("id") == resolved_slug:
                        return item
        except work_tracker_storage.StoreLoadError:
            raise
        except Exception:
            pass

    return None


def resolve_item_repos(item: Mapping[str, object]) -> set[Path]:
    """Distinct git repositories named by an item's ``related_files``.

    The per-path resolution is :func:`find_repo_for_path`, the same primitive
    :func:`resolve_worktree_config` uses. Extracted so a caller that must NOT
    fall back to the current working directory (``herdr_queue_runner``'s launch)
    can apply this resolution with a stricter policy -- refuse on a non-single
    result -- instead of inheriting ``resolve_worktree_config``'s zero-repo
    fallback to ``Path.cwd()``, which is correct for interactive
    ``work_tracker worktree`` but wrong for a launch.
    """
    repos: set[Path] = set()
    for rf in item.get("related_files", []):
        if isinstance(rf, dict) and "path" in rf:
            r = find_repo_for_path(Path(str(rf["path"])))
            if r is not None:
                repos.add(r)
    return repos


def resolve_worktree_config(
    slug_or_id: str | None = None,
    *,
    repo: Path | str | None = None,
    branch: str | None = None,
    dest: Path | str | None = None,
    base: str | None = None,
    skip_bootstrap: bool = False,
    force: bool = False,
    quiet: bool = False,
    items_path: Path | None = None,
) -> WorktreeConfig:
    """Resolve worktree target repository, branch name, and destination path.

    Resolves via explicit repository and branch, from backlog item related_files,
    or from the current working directory. The new-branch start point is
    ``base`` when given, else the item's ``integration_branch``, else HEAD.
    """
    # Resolve the backlog item once, up front: the slug matters for the
    # provenance marker even when --repo selects the repository explicitly.
    matched_item = (
        resolve_backlog_item(slug_or_id, items_path=items_path)
        if slug_or_id is not None
        else None
    )
    item_slug = str(matched_item["id"]) if matched_item is not None else None

    repo_root: Path | None = None
    branch_name: str | None = None

    if repo is not None:
        repo_root = find_repo_for_path(Path(repo))
        if repo_root is None:
            raise WorktreeError(
                f"Specified path is not inside a git repository: {repo}"
            )
        branch_name = branch or slug_or_id
        if not branch_name:
            raise WorktreeError(
                "Branch name must be specified via --branch or item argument."
            )
    elif slug_or_id is not None:
        if matched_item is not None:
            slug = item_slug or str(matched_item["id"])
            branch_name = branch or slug
            repos = resolve_item_repos(matched_item)
            if len(repos) == 1:
                repo_root = next(iter(repos))
            elif len(repos) > 1:
                repo_list = ", ".join(str(r) for r in sorted(repos))
                raise WorktreeError(
                    f"Multiple project repos found in related_files: {repo_list}. "
                    "Pass --repo to specify which repository to use."
                )
            else:
                cwd_repo = find_repo_for_path(Path.cwd())
                if cwd_repo is not None:
                    repo_root = cwd_repo
                else:
                    raise WorktreeError(
                        f"No git repository found in related_files for item '{slug}', "
                        "and current directory is not a git repository. Pass --repo."
                    )
        else:
            cwd_repo = find_repo_for_path(Path.cwd())
            if cwd_repo is not None:
                repo_root = cwd_repo
                branch_name = branch or slug_or_id
            else:
                raise WorktreeError(
                    f"No backlog item matches '{slug_or_id}', and current directory "
                    "is not a git repository. Specify --repo and --branch."
                )
    else:
        raise WorktreeError(
            "Either a backlog item slug/id or --repo and --branch must be provided."
        )

    assert repo_root is not None
    assert branch_name is not None

    if dest is not None:
        worktree_path = Path(dest).resolve()
    else:
        repo_name = repo_root.name
        worktree_path = (repo_root.parent / f"{repo_name}-{branch_name}").resolve()

    base_source: BaseSource = "HEAD"
    integration_branch = (
        matched_item.get("integration_branch") if matched_item is not None else None
    )
    if base:
        base_source = "--base"
    elif isinstance(integration_branch, str) and integration_branch:
        base = integration_branch
        base_source = "integration_branch"
    else:
        base = None

    return WorktreeConfig(
        repo=repo_root,
        branch=branch_name,
        worktree_path=worktree_path,
        skip_bootstrap=skip_bootstrap,
        force=force,
        quiet=quiet,
        slug=item_slug,
        base=base,
        base_source=base_source,
    )


def bootstrap_worktree(
    worktree_path: Path, *, quiet: bool = False
) -> tuple[bool, list[str] | None, list[str]]:
    """Execute dependency bootstrapping for the target worktree.

    Tier 1: scripts/bootstrap-worktree.sh or .config/bootstrap.sh
    Tier 2: Lockfile / manifest heuristics (uv, bun, pnpm, npm, cargo, go)

    Returns (executed, command, diagnostics).
    Raises WorktreeError if an executed command exits non-zero.
    """
    diagnostics: list[str] = []

    # Tier 1: Repo bootstrap script
    tier1_script: Path | None = None
    candidate1 = worktree_path / "scripts" / "bootstrap-worktree.sh"
    candidate2 = worktree_path / ".config" / "bootstrap.sh"
    if candidate1.is_file():
        tier1_script = candidate1
    elif candidate2.is_file():
        tier1_script = candidate2

    if tier1_script is not None:
        cmd = ["bash", str(tier1_script)]
        try:
            rel_display = tier1_script.relative_to(worktree_path)
        except ValueError:
            rel_display = tier1_script
        diagnostics.append(f"Running repo bootstrap script: {rel_display}")
        out_dest = subprocess.DEVNULL if quiet else sys.stderr
        res = subprocess.run(
            cmd,
            cwd=str(worktree_path),
            stdout=out_dest,
            stderr=out_dest,
            check=False,
        )
        if res.returncode != 0:
            raise WorktreeError(
                f"Bootstrap script '{rel_display}' failed with exit code {res.returncode}",
                state="bootstrap-failed",
            )
        return True, cmd, diagnostics

    # Tier 2: Lockfile heuristics
    tier2_commands: list[list[str]] = []
    # Python
    if (worktree_path / "uv.lock").exists() or (
        worktree_path / "pyproject.toml"
    ).exists():
        tier2_commands.append(["uv", "sync"])
    # JS / Node
    if (worktree_path / "bun.lockb").exists() or (worktree_path / "bun.lock").exists():
        tier2_commands.append(["bun", "install"])
    elif (worktree_path / "pnpm-lock.yaml").exists():
        tier2_commands.append(["pnpm", "install"])
    elif (worktree_path / "package-lock.json").exists():
        tier2_commands.append(["npm", "install"])
    # Rust
    if (worktree_path / "Cargo.lock").exists() or (
        worktree_path / "Cargo.toml"
    ).exists():
        tier2_commands.append(["cargo", "check"])
    # Go
    if (worktree_path / "go.mod").exists():
        tier2_commands.append(["go", "mod", "download"])

    if not tier2_commands:
        return False, None, diagnostics

    last_cmd = None
    for cmd in tier2_commands:
        tool = cmd[0]
        if shutil.which(tool) is None:
            diagnostics.append(
                f"Warning: '{tool}' not found on PATH; skipping '{' '.join(cmd)}'"
            )
            continue
        diagnostics.append(f"Running bootstrap command: {' '.join(cmd)}")
        out_dest = subprocess.DEVNULL if quiet else sys.stderr
        res = subprocess.run(
            cmd,
            cwd=str(worktree_path),
            stdout=out_dest,
            stderr=out_dest,
            check=False,
        )
        if res.returncode != 0:
            raise WorktreeError(
                f"Bootstrap command '{' '.join(cmd)}' failed with exit code {res.returncode}",
                state="bootstrap-failed",
            )
        last_cmd = cmd

    return (last_cmd is not None), last_cmd, diagnostics


def _git_common_dir(target_dir: Path) -> Path | None:
    """Resolve git common dir for target_dir as an absolute Path."""
    res = cli_common.run_git(["rev-parse", "--git-common-dir"], cwd=target_dir)
    if res is None or res.returncode != 0:
        return None
    raw = res.stdout.strip()
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = target_dir / p
    return p.resolve()


def _git_dir(target_dir: Path) -> Path | None:
    """Resolve git dir for target_dir as an absolute Path."""
    res = cli_common.run_git(["rev-parse", "--git-dir"], cwd=target_dir)
    if res is None or res.returncode != 0:
        return None
    raw = res.stdout.strip()
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = target_dir / p
    return p.resolve()


def _show_toplevel(target_dir: Path) -> Path | None:
    """Resolve git's --show-toplevel for target_dir as an absolute Path."""
    res = cli_common.run_git(["rev-parse", "--show-toplevel"], cwd=target_dir)
    if res is None or res.returncode != 0:
        return None
    raw = res.stdout.strip()
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = target_dir / p
    return p.resolve()


def _resolve_commit(repo: Path, ref: str) -> str | None:
    """Resolve ref to a commit SHA in repo, locally (never fetches).

    Returns ``None`` when the ref does not resolve to a local commit. Raises
    ``WorktreeError`` (state ``git-failed``) when git could not be run, so a
    failed probe never reads as "not found".
    """
    res = cli_common.run_git(
        ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=repo
    )
    if res is None:
        raise WorktreeError(
            f"Could not resolve '{ref}' in '{repo}': git could not be run or timed out.",
            state="git-failed",
        )
    if res.returncode != 0:
        return None
    return res.stdout.strip() or None


def create_and_bootstrap_worktree(config: WorktreeConfig) -> WorktreeResult:
    """Create or reuse a git worktree and bootstrap dependencies."""
    reused = False
    diagnostics: list[str] = []
    warnings: list[str] = []
    base_used: str | None = None
    base_source_used: BaseSource | None = None
    base_commit: str | None = None

    if config.worktree_path.exists():
        # Validate that it is an existing worktree for config.repo on config.branch
        res_toplevel = cli_common.run_git(
            ["rev-parse", "--show-toplevel"], cwd=config.worktree_path
        )
        if res_toplevel is None:
            raise WorktreeError(
                f"Could not inspect '{config.worktree_path}': git could not be run "
                f"there or timed out.",
                state="git-failed",
            )
        if (
            res_toplevel.returncode != 0
            or Path(res_toplevel.stdout.strip()).resolve()
            != config.worktree_path.resolve()
        ):
            raise WorktreeError(
                f"Target directory '{config.worktree_path}' exists but is not a git worktree.",
                state="dest-exists",
            )

        # Check git common dir
        repo_common_path = _git_common_dir(config.repo)
        wt_common_path = _git_common_dir(config.worktree_path)
        if repo_common_path is None or wt_common_path is None:
            raise WorktreeError(
                f"Could not resolve the git common dir for "
                f"'{config.worktree_path}' or '{config.repo}': git could not be "
                f"run or timed out.",
                state="git-failed",
            )
        if repo_common_path != wt_common_path:
            raise WorktreeError(
                f"Target directory '{config.worktree_path}' belongs to a different git repository.",
                state="dest-exists",
            )

        # Check branch
        res_branch = cli_common.run_git(
            ["branch", "--show-current"], cwd=config.worktree_path
        )
        if res_branch is None:
            raise WorktreeError(
                f"Could not read the current branch of '{config.worktree_path}': "
                f"git could not be run there or timed out.",
                state="git-failed",
            )
        if res_branch.returncode != 0:
            detail = res_branch.stderr.strip() or res_branch.stdout.strip()
            raise WorktreeError(
                f"Could not read the current branch of '{config.worktree_path}': {detail}",
                state="git-failed",
            )
        current_branch = res_branch.stdout.strip()
        if current_branch != config.branch:
            raise WorktreeError(
                f"Target worktree '{config.worktree_path}' is on branch '{current_branch}', not '{config.branch}'.",
                state="dest-exists",
            )

        reused = True
        diagnostics.append(f"Reusing existing worktree at {config.worktree_path}")
    else:
        # Branch existence check
        res_branch_check = cli_common.run_git(
            ["rev-parse", "--verify", "--quiet", f"refs/heads/{config.branch}"],
            cwd=config.repo,
        )
        if res_branch_check is None:
            # An unanswered probe must never read as "branch absent": that would
            # send the branch creation below after a branch that may already
            # exist. Abort before any mutation instead.
            raise WorktreeError(
                f"Could not check whether branch '{config.branch}' exists in "
                f"'{config.repo}': git could not be run or timed out.",
                state="git-failed",
            )
        branch_exists = res_branch_check.returncode == 0

        cmd = ["worktree", "add"]
        if config.force:
            cmd.append("--force")

        if branch_exists:
            cmd.extend([str(config.worktree_path), config.branch])
            if config.base is not None:
                note = (
                    f"branch '{config.branch}' already exists; "
                    f"{config.base_source} '{config.base}' not applied"
                )
                # An explicit --base asked for something that didn't happen;
                # an implied integration_branch persists on the item, so
                # warning on every resume would be noise.
                if config.base_source == "--base":
                    warnings.append(note)
                else:
                    diagnostics.append(note)
        else:
            base_ref = config.base if config.base is not None else "HEAD"
            base_commit = _resolve_commit(config.repo, base_ref)
            if base_commit is None:
                if config.base is None:
                    raise WorktreeError(
                        f"Cannot resolve HEAD in '{config.repo}' to branch from.",
                        state="base-unresolvable",
                    )
                raise WorktreeError(
                    f"Base '{config.base}' ({config.base_source}) does not resolve "
                    f"to a local commit in '{config.repo}'. If it exists only on a "
                    f"remote, create it locally first: git branch {config.base} "
                    f"origin/{config.base}",
                    state="base-unresolvable",
                )
            cmd.extend(["-b", config.branch, str(config.worktree_path)])
            # Pass the resolved SHA, not the ref: validation and use can't
            # diverge, and git sets no upstream for the new item branch.
            if config.base is not None:
                cmd.append(base_commit)
            base_used = base_ref
            base_source_used = config.base_source

        res_add = cli_common.run_git(
            cmd, cwd=config.repo, timeout=WORKTREE_ADD_TIMEOUT_SECONDS
        )
        if res_add is None:
            raise WorktreeError(
                f"git worktree add did not finish within "
                f"{WORKTREE_ADD_TIMEOUT_SECONDS:.0f}s (or could not be run) for "
                f"'{config.worktree_path}'. The branch '{config.branch}' or the "
                f"directory may already exist now, and the checkout may be only "
                f"partly written: check "
                f"`git -C {config.worktree_path} status` before reusing it, and "
                f"drop it with `git -C {config.repo} worktree remove --force "
                f"{config.worktree_path}` if it is incomplete.",
                state="worktree-add-timeout",
            )
        if res_add.returncode != 0:
            error_detail = res_add.stderr.strip() or res_add.stdout.strip()
            raise WorktreeError(
                f"git worktree add failed: {error_detail}", state="git-failed"
            )
        if base_used is not None:
            origin = "default" if config.base is None else base_source_used
            diagnostics.append(
                f"Created branch '{config.branch}' from '{base_used}' ({origin})"
            )

    if config.slug:
        try:
            stamped = worktree_provenance.write_marker(
                config.worktree_path, config.slug
            )
        except OSError as err:
            raise WorktreeError(
                f"Failed to write provenance marker: {err}",
                state="marker-write-failed",
            ) from err
        if not stamped:
            raise WorktreeError(
                f"Failed to write provenance marker for '{config.slug}' in '{config.worktree_path}'.",
                state="marker-write-failed",
            )

    bootstrap_executed = False
    bootstrap_cmd = None
    if not config.skip_bootstrap:
        bootstrap_executed, bootstrap_cmd, boot_diags = bootstrap_worktree(
            config.worktree_path, quiet=config.quiet
        )
        diagnostics.extend(boot_diags)

    return WorktreeResult(
        worktree_path=config.worktree_path.resolve(),
        branch=config.branch,
        reused=reused,
        bootstrap_executed=bootstrap_executed,
        bootstrap_command=bootstrap_cmd,
        diagnostics=tuple(diagnostics),
        base=base_used,
        base_source=base_source_used,
        base_commit=base_commit,
        warnings=tuple(warnings),
    )


def build_parser() -> argparse.ArgumentParser:
    """Build command-line parser for worktree.py."""
    parser = failure_contract.ContractArgumentParser(
        script="worktree",
        description="Automate worktree creation and dependency bootstrapping.",
    )
    cli_common.add_verbosity_args(parser)
    parser.add_argument(
        "item",
        nargs="?",
        default=None,
        help="Backlog item slug, numeric position, or branch name",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Path to git repository",
    )
    parser.add_argument(
        "--branch",
        default=None,
        help="Branch name for worktree",
    )
    parser.add_argument(
        "--dest",
        default=None,
        help="Explicit destination path for the worktree",
    )
    parser.add_argument(
        "--base",
        default=None,
        help=(
            "Start point for a newly created branch "
            "(default: the item's integration_branch, else HEAD)"
        ),
    )
    parser.add_argument(
        "--skip-bootstrap",
        action="store_true",
        default=False,
        help="Skip dependency bootstrapping",
    )
    parser.add_argument(
        "--force",
        "-f",
        action="store_true",
        default=False,
        help="Pass --force to git worktree add",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit structured result as JSON",
    )
    return parser


def _main(argv: Sequence[str] | None = None) -> None:
    """Body of the CLI entry: parse, resolve, create, and print the result.

    Classifies failures by raising :class:`failure_contract.FailureExit`; the
    wrapper (:func:`main`) is the only thing that prints a footer.
    """
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.item and not args.repo:
        parser.error("Either a backlog item slug/id or --repo must be provided.")

    with cli_common.timing_span("script", script="worktree"):
        try:
            config = resolve_worktree_config(
                slug_or_id=args.item,
                repo=args.repo,
                branch=args.branch,
                dest=args.dest,
                base=args.base,
                skip_bootstrap=args.skip_bootstrap,
                force=args.force,
                quiet=args.quiet,
            )
            result = create_and_bootstrap_worktree(config)

            if not args.quiet:
                for diag in result.diagnostics:
                    print(f"[worktree] {diag}", file=sys.stderr)
            for warning in result.warnings:
                print(f"[worktree] warning: {warning}", file=sys.stderr)

            if args.json:
                print(json.dumps(result_payload(result), indent=2))
            else:
                print(str(result.worktree_path))
        except work_tracker_storage.StoreLoadError as err:
            print(
                failure_contract.redact_markers(f"[worktree] error: {err}", "worktree"),
                file=sys.stderr,
            )
            raise failure_contract.FailureExit(1, WorktreeState.STORE_UNREADABLE)
        except WorktreeError as err:
            print(
                failure_contract.redact_markers(f"[worktree] error: {err}", "worktree"),
                file=sys.stderr,
            )
            raise failure_contract.FailureExit(1, err.state)


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entrypoint for worktree.py, under the failure-contract wrapper."""
    failure_contract.run_command("worktree", partial(_main, argv), advice=_ADVICE)


if __name__ == "__main__":
    main()
