#!/usr/bin/env python3
"""SessionStart hook: flag when this repo has drifted from the last
commit bundled over to a GitHub-blocked work machine.

Usage:
    bundle_drift_check.py check       print a drift note if HEAD is ahead of the marker (default)
    bundle_drift_check.py mark [sha]  record the given (or current HEAD) commit as last-bundled

Flags
  --quiet, -q    suppress non-essential output
  --verbose, -v  emit extra diagnostic messages to stderr
"""

import argparse
import sys
from pathlib import Path

import cli_common

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "none"

REPO = Path(__file__).resolve().parents[1]
# "agent-toolkit", matching install.py's own state directory for this
# repo -- this script's own bundling-drift marker must not be written into
# some other repo's state directory, the same cross-repo confusion
# install.py's manifest-scoping fix eliminated elsewhere.
STATE_DIR = Path.home() / ".local" / "state" / "agent-toolkit"
MARKER = STATE_DIR / "last-bundled-commit"

# This runs on every SessionStart, so its git queries get a tight budget.
GIT_TIMEOUT = 5.0


def cmd_check(quiet: bool = False) -> None:
    if not REPO.is_dir() or not MARKER.exists():
        return
    marker_sha = MARKER.read_text().strip()
    if not marker_sha:
        return
    head_proc = cli_common.run_git(["rev-parse", "HEAD"], cwd=REPO, timeout=GIT_TIMEOUT)
    head = (
        head_proc.stdout.strip()
        if head_proc is not None and head_proc.returncode == 0
        else None
    )
    if head is None or head == marker_sha:
        return
    count_proc = cli_common.run_git(
        ["rev-list", "--count", f"{marker_sha}..{head}"], cwd=REPO, timeout=GIT_TIMEOUT
    )
    count = (
        count_proc.stdout.strip()
        if count_proc is not None and count_proc.returncode == 0
        else None
    )
    if not count or count == "0":
        return
    cli_common.qprint(
        f"{count} commit(s) ahead of last bundled transfer ({marker_sha[:7]})",
        quiet=quiet,
    )


def cmd_mark(sha: str | None, quiet: bool = False) -> None:
    target = sha
    if not target:  # omitted *or* an empty argument: both mean HEAD
        head_proc = cli_common.run_git(
            ["rev-parse", "HEAD"], cwd=REPO, timeout=GIT_TIMEOUT
        )
        target = (
            head_proc.stdout.strip()
            if head_proc is not None and head_proc.returncode == 0
            else None
        )
    if not target:
        print("bundle_drift_check: could not resolve HEAD", file=sys.stderr)
        sys.exit(1)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    MARKER.write_text(target + "\n")
    cli_common.qprint(
        f"marked {target[:7]} as last-bundled commit",
        quiet=quiet,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Flag when this repo has drifted from the last "
        "commit bundled over to a GitHub-blocked work machine."
    )
    # --quiet/-v are defined once, on every leaf subcommand parser only
    # (via this shared `parents=` parser) -- never on `parser` itself. See
    # work_tracker_impl.py's build_parser() for the full rationale.
    verbosity_parent = argparse.ArgumentParser(add_help=False)
    cli_common.add_verbosity_args(verbosity_parent)
    subparsers = parser.add_subparsers(dest="subcommand")
    subparsers.add_parser(
        "check",
        help="print a drift note if HEAD is ahead of the marker (default)",
        parents=[verbosity_parent],
    )
    mark_parser = subparsers.add_parser(
        "mark",
        help="record the given (or current HEAD) commit as last-bundled",
        parents=[verbosity_parent],
    )
    mark_parser.add_argument(
        "sha", nargs="?", default=None, help="commit to record (defaults to HEAD)"
    )
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    subcommand = args.subcommand or "check"
    quiet = getattr(args, "quiet", False)
    if subcommand == "check":
        cmd_check(quiet=quiet)
    else:
        cmd_mark(args.sha, quiet=quiet)


if __name__ == "__main__":
    main()
