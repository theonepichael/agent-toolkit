#!/usr/bin/env python3
"""Regression tests for the copilot-work alias's explicit path grants."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ALIAS_FILE = REPO_ROOT / "copilot" / "aliases.zsh"
AGENT_TOOLS_FILE = REPO_ROOT / "shell" / "agent-tools.zsh"

GRANTS = (
    "--allow-tool",
    "shell(copilot-work-python:*)",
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

ZSH_PATH_SCRIPT = r'''
source "$ALIAS_FILE" || exit $?
copilot() {
  print -r -- "${PATH%%:*}"
}
eval "copilot-work"
'''

ZSH_AGENT_TOOLS_PATH_SCRIPT = r'''
source "$AGENT_TOOLS_FILE" || exit $?
print -r -- "${PATH%%:*}"
print -r -- "$(whence -p copilot-work-python)"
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


@pytest.mark.allow_real_subprocess  # zsh owns PATH lookup and command discovery
def test_agent_tools_exposes_launcher_for_plain_shells(tmp_path: Path) -> None:
    _require("zsh")
    home = tmp_path / "home"
    scripts = home / ".agent-toolkit" / "scripts"
    scripts.mkdir(parents=True)
    (home / ".copilot_aliases").write_text("")
    launcher = scripts / "copilot-work-python"
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o755)
    env = _env(home)
    env["AGENT_TOOLS_FILE"] = str(AGENT_TOOLS_FILE)
    env["PATH"] = "/usr/bin:/bin"

    result = subprocess.run(
        ["zsh", "-f", "-c", ZSH_AGENT_TOOLS_PATH_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [str(scripts), str(launcher)]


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
def test_copilot_work_prepends_scripts_dir_to_path(tmp_path: Path) -> None:
    home, _ = _layout(tmp_path, "path", "linked")
    assert _run(ZSH_PATH_SCRIPT, home) == [str(home / ".agent-toolkit" / "scripts")]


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


# --- copilot-foreman -------------------------------------------------------

FOREMAN_ARGV_SCRIPT = r'''
source "$ALIAS_FILE" || exit $?
copilot() {
  print -r -- "MARKER=${AGENT_TOOLKIT_COPILOT_FOREMAN-unset}"
  if [[ ${REPORT_PATH-0} == 1 ]]; then
    print -r -- "PATH=${PATH%%:*}"
  fi
  for arg in "$@"; do print -r -- "$arg"; done
}
cd "$START_DIR" || exit $?
copilot-foreman ${(f)FOREMAN_ARGS}
'''

GIT_IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")


def _git(*args: str | Path) -> None:
    _require("git")
    subprocess.run(
        ["git", *GIT_IDENTITY, *map(str, args)],
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull},
    )


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git("init", "-q", "-b", "main", path)
    _git("-C", path, "commit", "-q", "--allow-empty", "-m", "init")
    return path.resolve()


def _run_foreman(
    home: Path, start: Path, *args: str, ok: bool = True, report_path: bool = False
) -> subprocess.CompletedProcess[str]:
    _require("zsh")
    env = _env(home)
    env["START_DIR"] = str(start)
    env["FOREMAN_ARGS"] = "\n".join(args)
    if report_path:
        env["REPORT_PATH"] = "1"
    result = subprocess.run(
        ["zsh", "-f", "-c", FOREMAN_ARGV_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if ok:
        assert result.returncode == 0, result.stderr
    return result


@pytest.mark.allow_real_subprocess  # zsh owns the function; git resolves the repo
def test_foreman_path_and_args_survive_home_with_copilot_word(
    tmp_path: Path,
) -> None:
    home, checkout = _layout(tmp_path, "my copilot", "linked")
    repo = _repo(tmp_path / "my copilot" / "projects" / "app")
    output = _run_foreman(home, repo, report_path=True).stdout.splitlines()

    assert output[0] == "MARKER=1"
    assert output[1] == f"PATH={home / '.agent-toolkit' / 'scripts'}"
    assert output[2:] == _foreman_expected(home, checkout, repo, repo.parent)[1:]


def _foreman_expected(
    home: Path, checkout: Path, *repo_roots: Path, session_state: bool = False
) -> list[str]:
    argv = ["MARKER=1", *_expected(home, checkout)]
    for root in repo_roots:
        argv.extend(("--add-dir", str(root)))
    if session_state:
        argv.extend(("--add-dir", str(home.resolve() / ".copilot" / "session-state")))
    data = home / ".agent-toolkit" / "data"
    argv.extend(("--allow-tool", f"write({data}/**)"))
    return argv


@pytest.mark.allow_real_subprocess  # zsh owns the function; git resolves the repo
def test_foreman_grants_cwd_repo_and_its_worktree_parent(tmp_path: Path) -> None:
    home, checkout = _layout(tmp_path, "cwd", "linked")
    repo = _repo(tmp_path / "cwd" / "projects" / "app")
    (repo / "src").mkdir()
    out = _run_foreman(home, repo / "src").stdout.splitlines()
    assert out == _foreman_expected(home, checkout, repo, repo.parent)


@pytest.mark.allow_real_subprocess  # zsh owns the function; git resolves the repo
@pytest.mark.regression(
    "copilot-foreman-session-logs-prompt",
    "At index 17 diff: '--allow-tool' != '--add-dir'",
)
def test_foreman_grants_copilot_session_logs_when_present(tmp_path: Path) -> None:
    """The foreman reads worker events.jsonl files; without this root the
    2026-12-17 drill's foreman stopped on a read path prompt for one."""
    home, checkout = _layout(tmp_path, "cwd", "linked")
    (home / ".copilot" / "session-state").mkdir(parents=True)
    repo = _repo(tmp_path / "cwd" / "projects" / "app")
    out = _run_foreman(home, repo).stdout.splitlines()
    assert out == _foreman_expected(
        home, checkout, repo, repo.parent, session_state=True
    )


@pytest.mark.allow_real_subprocess  # zsh owns the function; git resolves the repo
def test_foreman_without_a_linked_install_keeps_the_anchor_prefix(
    tmp_path: Path,
) -> None:
    home, _ = _layout(tmp_path, "absent", "absent")
    repo = _repo(tmp_path / "absent" / "projects" / "app")
    out = _run_foreman(home, repo).stdout.splitlines()
    data = home / ".agent-toolkit" / "data"
    assert out == [
        "MARKER=1",
        *_expected(home),
        *("--add-dir", str(repo), "--add-dir", str(repo.parent)),
        *("--allow-tool", f"write({data}/**)"),
    ]


@pytest.mark.allow_real_subprocess  # zsh owns the function; git resolves the repo
@pytest.mark.regression(
    "copilot-foreman-worktree-outside-granted-parent",
    "At index 15 diff: '--allow-tool' != '--add-dir'",
)
def test_foreman_grants_a_worktree_its_parent_grant_does_not_cover(
    tmp_path: Path,
) -> None:
    home, checkout = _layout(tmp_path, "homewt", "linked")
    repo = _repo(home / "app")
    worktree = home / "app-feature"
    _git("-C", repo, "worktree", "add", "-q", worktree, "-b", "feature")
    out = _run_foreman(home, tmp_path, str(worktree)).stdout.splitlines()
    assert out == _foreman_expected(home, checkout, repo, worktree)


@pytest.mark.allow_real_subprocess  # zsh owns the function; git resolves the repo
@pytest.mark.regression(
    "copilot-foreman-refuses-home-checkout",
    "assert 0 == 2",
)
def test_foreman_refuses_a_checkout_at_home(tmp_path: Path) -> None:
    home, _ = _layout(tmp_path, "homeitself", "linked")
    _git("init", "-q", "-b", "main", home)
    _git("-C", home, "commit", "-q", "--allow-empty", "-m", "init")
    result = _run_foreman(home, home, ok=False)
    assert result.returncode == 2
    assert result.stdout == ""
    assert "refusing to grant" in result.stderr


@pytest.mark.allow_real_subprocess  # zsh owns the function; git resolves the repo
@pytest.mark.regression(
    "copilot-foreman-separate-git-dir-grants-checkout",
    "At index 14 diff:",
)
def test_foreman_grants_a_separate_git_dir_checkout_not_its_metadata(
    tmp_path: Path,
) -> None:
    home, checkout = _layout(tmp_path, "sepgit", "linked")
    meta = tmp_path / "sepgit" / "meta"
    meta.mkdir()
    app = tmp_path / "sepgit" / "projects" / "app"
    app.parent.mkdir(parents=True)
    _git("init", "-q", "-b", "main", f"--separate-git-dir={meta / '.git'}", app)
    out = _run_foreman(home, app).stdout.splitlines()
    assert out == _foreman_expected(home, checkout, app.resolve(), app.parent.resolve())


@pytest.mark.allow_real_subprocess  # zsh owns the function; git resolves the repo
def test_foreman_resolves_a_linked_worktree_to_its_main_checkout(
    tmp_path: Path,
) -> None:
    home, checkout = _layout(tmp_path, "wt", "linked")
    repo = _repo(tmp_path / "wt" / "projects" / "app")
    worktree = repo.parent / "app-feature"
    _git("-C", repo, "worktree", "add", "-q", worktree, "-b", "feature")
    out = _run_foreman(home, tmp_path, str(worktree)).stdout.splitlines()
    assert out == _foreman_expected(home, checkout, repo, repo.parent)


@pytest.mark.allow_real_subprocess  # zsh owns the function; git resolves the repo
def test_foreman_takes_several_repos_dedupes_roots_and_passes_flags_through(
    tmp_path: Path,
) -> None:
    home, checkout = _layout(tmp_path, "multi", "linked")
    _git("init", "-q", "-b", "main", checkout)
    _git("-C", checkout, "commit", "-q", "--allow-empty", "-m", "init")
    other = _repo(tmp_path / "multi" / "projects" / "app")
    out = _run_foreman(
        home, tmp_path, str(checkout), str(other), "--", "--model", "m"
    ).stdout.splitlines()
    # The checkout root is already granted by copilot-work's prefix.
    expected = _foreman_expected(
        home, checkout, checkout.parent, other, other.parent
    )
    assert out == [*expected, "--model", "m"]


@pytest.mark.allow_real_subprocess  # zsh owns the function; git resolves the repo
def test_foreman_never_grants_home_as_a_worktree_parent(tmp_path: Path) -> None:
    home, checkout = _layout(tmp_path, "homerepo", "linked")
    repo = _repo(home / "app")
    result = _run_foreman(home, repo)
    assert result.stdout.splitlines() == _foreman_expected(home, checkout, repo)
    assert "not granting" in result.stderr


@pytest.mark.allow_real_subprocess  # zsh owns the function; git resolves the repo
def test_foreman_refuses_a_directory_outside_any_repo(tmp_path: Path) -> None:
    home, _ = _layout(tmp_path, "norepo", "linked")
    plain = tmp_path / "norepo" / "plain"
    plain.mkdir()
    result = _run_foreman(home, plain, ok=False)
    assert result.returncode == 2
    assert result.stdout == ""
    assert "not a git repository" in result.stderr


@pytest.mark.allow_real_subprocess  # zsh owns the function; git resolves the repo
def test_foreman_keeps_spaced_paths_whole(tmp_path: Path) -> None:
    home, checkout = _layout(tmp_path, "home with space", "linked")
    repo = _repo(tmp_path / "home with space" / "my projects" / "app")
    out = _run_foreman(home, repo).stdout.splitlines()
    assert out == _foreman_expected(home, checkout, repo, repo.parent)


@pytest.mark.allow_real_subprocess  # bash must still source the file cleanly
def test_bash_defines_no_foreman_function(tmp_path: Path) -> None:
    _require("bash")
    home = tmp_path / "bash-home"
    home.mkdir()
    result = subprocess.run(
        ["bash", "-c", 'source "$ALIAS_FILE" && ! type copilot-foreman'],
        env=_env(home),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


# --- copilot-worktrees -----------------------------------------------------


def _run_worktrees(
    home: Path, start: Path, *args: str
) -> subprocess.CompletedProcess[str]:
    _require("zsh")
    script = FOREMAN_ARGV_SCRIPT.replace("copilot-foreman ", "copilot-worktrees ")
    env = _env(home) | {"START_DIR": str(start), "FOREMAN_ARGS": "\n".join(args)}
    return subprocess.run(
        ["zsh", "-f", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.allow_real_subprocess  # git resolves the repo and its worktree
def test_worktrees_grants_roots_but_nothing_foreman_only(tmp_path: Path) -> None:
    home, checkout = _layout(tmp_path, "wt", "linked")
    (home / ".copilot" / "session-state").mkdir(parents=True)
    repo = _repo(tmp_path / "wt" / "projects" / "my app")
    worktree = repo.parent / "my app-feature"
    _git("-C", repo, "worktree", "add", "-q", worktree, "-b", "feature")
    result = _run_worktrees(home, worktree, "--", "--model", "a b")
    assert result.stdout.splitlines() == [
        "MARKER=unset",
        *_expected(home, checkout),
        *("--add-dir", str(repo), "--add-dir", str(repo.parent)),
        *("--model", "a b"),
    ]


@pytest.mark.allow_real_subprocess  # git resolves the home worktree
def test_worktrees_never_grants_home(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "projects" / "app")
    home = tmp_path / "home"
    _git("-C", repo, "worktree", "add", "-q", home, "-b", "home")
    result = _run_worktrees(home, home)
    assert "--add-dir\n" + str(repo) in result.stdout
    assert str(home) not in result.stdout.splitlines()


@pytest.mark.allow_real_subprocess  # git reports the folder is no repository
def test_worktrees_refusal_carries_its_own_name(tmp_path: Path) -> None:
    home, _checkout = _layout(tmp_path, "wtplain", "linked")
    result = _run_worktrees(home, tmp_path)
    assert (result.returncode, result.stdout) == (2, "")
    assert result.stderr.startswith("copilot-worktrees: ")
