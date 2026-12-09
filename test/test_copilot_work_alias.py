#!/usr/bin/env python3
"""Regression tests for the copilot-work alias's explicit path grants."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ALIAS_FILE = REPO_ROOT / "copilot" / "aliases.zsh"

GRANTS = (
    "--allow-tool",
    "shell(python3:*)",
    "--allow-tool",
    "shell(git status)",
    "--allow-tool",
    "shell(git log:*)",
    "--allow-tool",
    "shell(git diff:*)",
)

ZSH_ARGV_SCRIPT = r'''
source "$ALIAS_FILE" || exit $?
copilot() {
  for arg in "$@"; do print -r -- "$arg"; done
}
eval "copilot-work"
'''


def _require(binary: str) -> None:
    if shutil.which(binary) is None:
        pytest.fail(f"{binary} is not on PATH — install it to run this test")


def _env(home: Path) -> dict[str, str]:
    # The real HOME is sandboxed by conftest; fake one exercises the alias's
    # source-time derivation instead of this machine's install layout.
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["ALIAS_FILE"] = str(ALIAS_FILE)
    env.pop("ZDOTDIR", None)  # zsh -f ignores rc files; be explicit
    return env


def _run(script: str, home: Path) -> list[str]:
    _require("zsh")
    result = subprocess.run(
        ["zsh", "-f", "-c", script],
        env=_env(home),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


def _layout(tmp_path: Path, name: str, kind: str) -> tuple[Path, Path]:
    home = tmp_path / name / "home"
    scripts = home / ".agent-toolkit" / "scripts"
    scripts.mkdir(parents=True)
    checkout = tmp_path / name / "checkout"
    (checkout / "agent-scripts").mkdir(parents=True)
    target = checkout / "agent-scripts" / "work_tracker.py"
    target.write_text("# fixture\n")
    link = scripts / "work_tracker.py"
    if kind == "linked":
        link.symlink_to(target)
    elif kind == "broken":
        link.symlink_to(checkout / "missing" / "work_tracker.py")
    elif kind == "regular":
        link.write_text("# plain file\n")
    elif kind == "same-root":
        same = home / "agent-scripts"
        same.mkdir()
        (same / "work_tracker.py").write_text("# fixture\n")
        link.symlink_to(same / "work_tracker.py")
    elif kind == "anchor-dir":
        same = home / ".agent-toolkit" / "agent-scripts"
        same.mkdir()
        (same / "work_tracker.py").write_text("# fixture\n")
        link.symlink_to(same / "work_tracker.py")
    return home.resolve(), checkout.resolve()


def _expected(home: Path, *roots: Path) -> list[str]:
    argv: list[str] = []
    for root in (home / ".agent-toolkit", *roots):
        argv.extend(("--add-dir", str(root)))
    argv.extend(GRANTS)
    return argv


@pytest.mark.allow_real_subprocess  # zsh owns alias expansion and (q) quoting
@pytest.mark.regression(
    "copilot-work-alias-grants-both-roots",
    "At index 0 diff: '--allow-tool' != '--add-dir'",
)
def test_linked_layout_grants_both_roots(tmp_path: Path) -> None:
    home, checkout = _layout(tmp_path, "plain", "linked")
    assert _run(ZSH_ARGV_SCRIPT, home) == _expected(home, checkout)


@pytest.mark.allow_real_subprocess  # zsh owns alias expansion and (q) quoting
def test_missing_and_broken_links_omit_checkout_root(tmp_path: Path) -> None:
    for kind in ("absent", "broken"):
        home, _ = _layout(tmp_path, kind, kind)
        assert _run(ZSH_ARGV_SCRIPT, home) == _expected(home)


@pytest.mark.allow_real_subprocess  # zsh owns alias expansion and (q) quoting
@pytest.mark.regression(
    "copilot-work-alias-no-duplicate-anchor-root",
    "At index 0 diff: '--allow-tool' != '--add-dir'",
)
def test_non_checkout_layouts_omit_checkout_root(tmp_path: Path) -> None:
    for kind in ("regular", "same-root", "anchor-dir"):
        home, _ = _layout(tmp_path, kind, kind)
        assert _run(ZSH_ARGV_SCRIPT, home) == _expected(home)


@pytest.mark.allow_real_subprocess  # zsh owns alias expansion and (q) quoting
def test_spaced_paths_stay_single_argv_words(tmp_path: Path) -> None:
    home, checkout = _layout(tmp_path, "home with space", "linked")
    assert _run(ZSH_ARGV_SCRIPT, home) == _expected(home, checkout)


@pytest.mark.allow_real_subprocess  # bash -n and source guard the ~/.bashrc path
def test_bash_keeps_legacy_alias(tmp_path: Path) -> None:
    _require("bash")
    home = tmp_path / "bash-home"
    home.mkdir()
    parsed = subprocess.run(
        ["bash", "-n", str(ALIAS_FILE)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert parsed.returncode == 0, parsed.stderr
    result = subprocess.run(
        ["bash", "-c", 'source "$ALIAS_FILE" && alias copilot-work'],
        env=_env(home),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "--add-dir" not in result.stdout
    for grant in GRANTS:
        assert grant in result.stdout
