#!/usr/bin/env python3
"""Foreman-worker capability policy: what an unattended worker may not do,
and what it may do once per foreman approval.

``herdr_queue_runner.py launch`` puts ``AGENT_TOOLKIT_WORKER=<slug>`` and
``AGENT_TOOLKIT_WORKER_ROOT=<launch directory>`` on the worker's tab, so they
reach the harness and every hook it spawns. ``guard_rails.py`` reads them and,
only when the marker is set, consults this module:

* **Hard deny** (the foreman does these): ``git push``, a ``git merge`` into a
  protected branch, branch deletion, ``git worktree remove``; a read of the
  verifier token directory by any harness's read-family tool; the
  ``work_tracker.py`` lifecycle and acceptance commands in
  :data:`DENIED_TRACKER_SUBCOMMANDS`; ``herdr`` commands that drive or close a
  pane, agent or tab; handing a declared ``no_egress`` file to a review or
  upload command (``classify_no_egress``); ``herdr_queue_runner.py``
  ``answer``/``close``/``launch``/``grant``/``watch``; and the toolkit data files in
  :func:`denied_data_reason` (backlog ``config.json``, the launch ledger, watch
  state, the verifier token directory), by write or by any Bash command naming
  them.
* **Approval** (one foreman approval each): a counted launch past its budget
  (class ``launch``), ``git commit`` (class ``commit``),
  a write to a file declared frozen in the repository's ``.guard-rails.json``
  or to the declaration itself (class ``frozen-edit``; see
  :func:`parse_frozen_files`), a dependency install (class ``dependency``:
  ``uv add``, ``uv pip install``,
  ``pip install``, ``npm``/``bun``/``pnpm``/``yarn`` adding a named package;
  ``uv sync``, ``npm ci`` and a bare ``npm install`` restore from the lockfile
  and stay allowed), and a write-tool write outside the worker's repository,
  the system temp directory and its ``PI_WORKER_CAPTURE_FILE`` (class
  ``outside-write``; a Bash redirect is not parsed for its target). A write-tool
  write to the worker's own slug-named artifact under the decisions directory
  (``agent_toolkit_paths.path_for('decisions')``) needs no approval, unless a
  longer existing backlog item id owns that filename; an unreadable store keeps
  the approval.

A ``work_tracker.py run`` call is judged by the child command it runs.

An approval is a one-shot record, ``<question-answers>/approvals/<slug>/
<class>.json``, written by ``herdr_queue_runner.py grant`` and consumed by the
guard on the next matching call. Dependency and outside-write approvals name
the worker's launch directory; a commit approval names the real path of the
worktree the foreman reviewed with ``grant --worktree``. All carry an expiry; a
record whose binding does not match the call, or that is past its expiry, is
refused and removed. A commit whose target repository cannot be proved from the
command text (a variable, substitution or glob in ``cd``/``-C``, an
environment-selected repository, repeated ``-C``, or the equivalent) is refused
and removes the record. The guard already denies worker writes into the
question-answers directory and any Bash command naming it, so a worker cannot
forge one.

A repo may declare ``counted_commands`` (argv prefixes) in its
``.guard-rails.json``: each matching simple command spends one slot whose
budget is ``<question-answers>/launch-budgets/<slug>/budget.json`` and whose
count is O_EXCL ``slots/<k>`` files, per item and surviving relaunch. A
missing/malformed budget means 0; a malformed declaration fails closed.

``herdr_queue_runner.py launch`` also writes a durable per-worker record,
``<question-answers>/launch-records/<agent>.json``, in the same protected
directory, before delivering the prompt. ``grant`` reads that record instead of
the best-effort telemetry ledger, so a failed ledger append cannot cost a
worker its approval; a launch that cannot write the record fails loudly.

Everything here is friction, not a boundary: an interpreter, a script file or
an indirection gets past any Bash-text match. The credential stripping the
launcher also does (an empty ``GH_CONFIG_DIR``) is the one real barrier, and
only for push and ``gh``.

Standard library only; no CLI. Imported by ``guard_rails.py`` (consumer) and
``herdr_queue_runner.py`` (writer), so the record format lives in one place.
"""

import fnmatch
import json
import os
import re
import shlex
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import agent_toolkit_paths
import cli_common
import migration_lock
import work_tracker_storage

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "writer"

WORKER_ENV = "AGENT_TOOLKIT_WORKER"
WORKER_ROOT_ENV = "AGENT_TOOLKIT_WORKER_ROOT"

APPROVAL_CLASSES = ("commit", "dependency", "outside-write", "frozen-edit", "launch")
APPROVAL_TTL_S = 30 * 60
"""How long a granted approval waits to be used before it is refused."""

DENIED_TRACKER_SUBCOMMANDS = frozenset(
    {
        "approve",
        "done",
        "obe",
        "remove",
        "reopen",
        "reject",
        "rename",
        "add",
        "acceptance-set",
        "gate-pass",
        "integration-merge",
    }
)
# watch is the foreman's: even without --ack it saves the run's watch state.
DENIED_RUNNER_SUBCOMMANDS = frozenset(
    {"answer", "approve", "close", "launch", "grant", "watch"}
)
TRACKER_SCRIPTS = frozenset(
    {"work_tracker.py", "work_tracker", "dev_status.py", "dev_status"}
)
# herdr verbs that act on a pane, agent or tab rather than read it.
DENIED_HERDR = {
    "agent": frozenset({"prompt", "start", "stop", "close", "send-keys"}),
    "pane": frozenset({"send-keys", "send-text", "close", "kill"}),
    "tab": frozenset({"create", "close"}),
}
PROTECTED_BRANCHES = frozenset({"main", "master"})

ASK_FOREMAN = (
    "Ask the foreman for approval with your question tool, naming the exact "
    "command, then retry the same command once."
)


@dataclass(frozen=True)
class Match:
    """One policy hit: ``tier`` is ``deny`` or ``approval``; ``rule`` names it
    for the audit trail; for an approval, ``rule`` is the approval class. For a
    commit approval, ``target`` is the directory the commit will run in, or
    ``None`` when the command text does not prove its repository."""

    tier: str
    rule: str
    reason: str
    target: str | None = None


def worker_slug(env: dict[str, str] | None = None) -> str | None:
    """The worker marker's slug, or None in a session the launcher did not mark."""
    value = (os.environ if env is None else env).get(WORKER_ENV, "").strip()
    return value or None


def worker_root(env: dict[str, str] | None = None) -> str | None:
    """The worker's launch directory from the launcher's env, or None."""
    value = (os.environ if env is None else env).get(WORKER_ROOT_ENV, "").strip()
    return value or None


# ── Bash ────────────────────────────────────────────────────────────────────

_PUNCTUATION = "();<>|&\n"
_SEPARATOR_CHARS = frozenset(";&|()\n")
_REDIRECT_CHARS = frozenset("<>&|")
_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# ``rtk`` is here because Copilot's RTK hook rewrites ``git push`` to
# ``rtk git push`` before this guard sees the command.
_WRAPPERS = frozenset(
    {"env", "command", "exec", "nohup", "time", "builtin", "nice", "rtk"}
)
_GIT_OPTS_WITH_ARG = frozenset(
    {
        "-C",
        "-c",
        "--config",
        "--config-env",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--super-prefix",
        "--exec-path",
    }
)
_BRANCH_DELETE_RE = re.compile(r"-[A-Za-z]*[dD][A-Za-z]*")
_UNRESOLVED_RE = re.compile(r"[$`*?\[(]")


def shell_tokens(command: str) -> list[str]:
    """Shell words and control operators, keeping a newline as a command
    separator (a backslash-newline continues the line, as in the shell)."""
    command = command.replace("\\\n", " ")
    lexer = shlex.shlex(command, posix=True, punctuation_chars=_PUNCTUATION)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        tokens: list[str] = []
        for line in command.splitlines():
            tokens += [*line.split(), "\n"]
        return tokens


def _is_redirect(tok: str) -> bool:
    return bool(tok) and ("<" in tok or ">" in tok) and set(tok) <= _REDIRECT_CHARS


def _is_separator(tok: str) -> bool:
    return bool(tok) and set(tok) <= _SEPARATOR_CHARS


def simple_commands_with_prefix(
    tokens: list[str],
) -> list[tuple[list[str], list[str]]]:
    """As :func:`simple_commands`, but pairs each argv with the leading
    assignments and wrappers it dropped, so a caller can tell what selected
    the repository without a second parser over the raw command text."""
    commands: list[list[str]] = []
    current: list[str] = []
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        if _is_redirect(tok):
            skip_next = True
            continue
        if _is_separator(tok):
            if current:
                commands.append(current)
            current = []
            continue
        current.append(tok)
    if current:
        commands.append(current)
    stripped: list[tuple[list[str], list[str]]] = []
    for argv in commands:
        i = 0
        while i < len(argv) and (
            _ASSIGNMENT_RE.match(argv[i])
            or argv[i] in _WRAPPERS
            or (i > 0 and argv[i - 1] in _WRAPPERS and argv[i].startswith("-"))
        ):
            i += 1
        if i < len(argv):
            stripped.append((argv[:i], argv[i:]))
    return stripped


def simple_commands(tokens: list[str]) -> list[list[str]]:
    """Split shell tokens into simple commands' argv lists, dropping redirect
    targets, leading ``VAR=value`` assignments and plain wrappers (``env``,
    ``command``, ``nohup``...)."""
    return [argv for _prefix, argv in simple_commands_with_prefix(tokens)]


_REPO_ENV_RE = re.compile(r"^(?:GIT_DIR|GIT_WORK_TREE|GIT_INDEX_FILE|GIT_COMMON_DIR)=")


def _prefix_unresolved(prefix: list[str]) -> bool:
    """Whether a stripped prefix selects a repository outside the cwd."""
    if any(_REPO_ENV_RE.match(arg) for arg in prefix):
        return True
    return "env" in prefix and any(
        arg in ("-C", "--chdir") or arg.startswith("--chdir=") for arg in prefix
    )


_LAUNCHER_NAMES = ("copilot-work-python", "copilot_work_python.py")


def _script_argv(argv: list[str]) -> list[str]:
    """The argv as the named program sees it: ``python3 -u x.py a`` and
    ``uv run python x.py a`` both give ``[x.py, a]``. The Copilot toolkit
    launcher likewise exposes its selected script and arguments."""
    head = os.path.basename(argv[0]) if argv else ""
    if head == "uv" and len(argv) > 1 and argv[1] == "run":
        rest = argv[2:]
        while rest and rest[0].startswith("-"):
            rest = rest[1:]
        return _script_argv(rest) if rest else []
    target = argv
    via_module = False
    if re.fullmatch(r"python[0-9.]*", head):
        rest = argv[1:]
        while rest and rest[0].startswith("-") and rest[0] not in ("-m", "-c"):
            rest = rest[1:]
        if rest and rest[0] == "-m":
            via_module = True
            target = rest[1:]
        else:
            target = rest
    if not target:
        return []
    name = os.path.basename(target[0])
    if name in _LAUNCHER_NAMES or (via_module and name == "copilot_work_python"):
        rest = target[1:]
        if rest and rest[0] == "--work-tracker-agent":
            rest = rest[1:]
        return rest
    return target


def _first_positional(args: list[str]) -> str | None:
    for arg in args:
        if not arg.startswith("-"):
            return arg
    return None


def _git_subcommand(args: list[str]) -> tuple[str | None, list[str], str | None]:
    """``(subcommand, its args, -C directory)`` from git's own argv tail."""
    directory: str | None = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in _GIT_OPTS_WITH_ARG:
            if arg == "-C" and i + 1 < len(args):
                directory = args[i + 1]
            i += 2
            continue
        if arg.startswith("-C") and len(arg) > 2:
            directory = arg[2:]
        if arg.startswith("-"):
            i += 1
            continue
        return arg, args[i + 1 :], directory
    return None, [], directory


def _deny(rule: str, reason: str) -> Match:
    return Match("deny", rule, f"{reason} The foreman does this; a worker may not.")


def _approval(rule: str, what: str) -> Match:
    return Match(
        "approval",
        rule,
        f"{what} needs a one-shot foreman approval in a worker session. {ASK_FOREMAN}",
    )


def _after_cd(argv: list[str], cwd: str) -> tuple[str, bool] | None:
    """Where a directory-changing command runs, and whether its target was
    unresolvable from the command text; None when it is not such a command.
    The outer and nested-shell paths share this one rule."""
    if argv[0] not in ("cd", "pushd", "popd"):
        return None
    if (
        argv[0] != "cd"
        or len(argv) < 2
        or argv[1].startswith("-")
        or _UNRESOLVED_RE.search(argv[1])
    ):
        return cwd, True  # $OLDPWD, $HOME or an option is not provable
    return os.path.join(cwd, os.path.expanduser(argv[1])), False


def directory_before(tokens: list[str], cwd: str) -> tuple[str, bool]:
    """The directory after the ``cd`` commands in ``tokens``, and whether
    any of them was unresolvable. Used for a nested shell, which inherits
    the directory its outer command reached before starting it."""
    unresolved = any(_REPO_ENV_RE.match(tok) for tok in tokens)
    for prefix, argv in simple_commands_with_prefix(tokens):
        unresolved = unresolved or _prefix_unresolved(prefix)
        after = _after_cd(argv, cwd)
        if after is not None:
            cwd, cd_unresolved = after
            unresolved = unresolved or cd_unresolved
    return cwd, unresolved


def _commit_target(
    args: list[str],
    cwd: str,
    directory: str | None,
    unresolved: bool,
    sub: str | None,
) -> str | None:
    """The directory a commit runs in, or None when its repository is not
    provable from the command text. Git applies repeated ``-C`` arguments in
    order, so the last one alone is not a provable target."""
    if unresolved or (directory is not None and _UNRESOLVED_RE.search(directory)):
        return None
    # Only git's global options select a repository; `-C HEAD` after
    # `commit` is a message-reuse option, not a directory.
    args = args[: args.index(sub)] if sub in args else args
    args = args[: args.index("--")] if "--" in args else args
    hyphen_c = [a for a in args if a == "-C" or (a.startswith("-C") and len(a) > 2)]
    if len(hyphen_c) > 1:
        return None
    if any(
        a in ("--git-dir", "--work-tree")
        or a.startswith(("--git-dir=", "--work-tree="))
        for a in args
    ):
        return None
    return os.path.join(cwd, directory) if directory else cwd


def _classify_git(
    args: list[str],
    cwd: str,
    branch_of: Callable[[str], str | None],
    switched_to_protected: bool,
    target_unresolved: bool = False,
) -> Match | None:
    sub, rest, directory = _git_subcommand(args)
    if sub == "push":
        return _deny("worker-git-push", "git push is blocked in a worker session.")
    if sub == "commit":
        hit = _approval("commit", "git commit")
        return Match(
            hit.tier,
            hit.rule,
            hit.reason,
            target=_commit_target(args, cwd, directory, target_unresolved, sub),
        )
    if sub == "branch" and any(
        a == "--delete" or (_BRANCH_DELETE_RE.fullmatch(a) and not a.startswith("--"))
        for a in rest
    ):
        return _deny(
            "worker-branch-delete", "Deleting a branch is blocked in a worker session."
        )
    if sub == "worktree" and _first_positional(rest) == "remove":
        return _deny(
            "worker-worktree-remove",
            "git worktree remove is blocked in a worker session.",
        )
    if sub == "merge":
        target = os.path.join(cwd, directory) if directory else cwd
        if switched_to_protected or branch_of(target) in PROTECTED_BRANCHES:
            return _deny(
                "worker-merge-default",
                "Merging into the default branch is blocked in a worker session.",
            )
    return None


def _switches_to_protected(args: list[str]) -> bool:
    sub, rest, _ = _git_subcommand(args)
    return sub in ("checkout", "switch") and any(a in PROTECTED_BRANCHES for a in rest)


# Package-manager options that take the next word as their value.
_PM_OPTS_WITH_ARG = frozenset(
    {
        "--prefix",
        "-C",
        "--cwd",
        "--dir",
        "--directory",
        "--project",
        "--python",
        "-p",
        "--index-url",
        "--filter",
        "--workspace",
        "-w",
        "--registry",
    }
)


def _positionals(args: list[str]) -> list[str]:
    """``args`` without options and the values of :data:`_PM_OPTS_WITH_ARG`."""
    out: list[str] = []
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in _PM_OPTS_WITH_ARG:
            skip = True
        elif not arg.startswith("-"):
            out.append(arg)
    return out


def _classify_dependency(argv: list[str]) -> Match | None:
    head = os.path.basename(argv[0])
    words = _positionals(argv[1:])
    sub = words[0] if words else None
    what: str | None = None
    if head == "uv" and (sub == "add" or (sub == "pip" and words[1:2] == ["install"])):
        what = f"uv {' '.join(words[:2]) if sub == 'pip' else 'add'}"
    elif re.fullmatch(r"pip[0-9.]*", head) and sub == "install":
        what = "pip install"
    elif head in ("npm", "pnpm", "bun", "yarn") and (
        sub == "add" or (sub in ("install", "i", "in") and len(words) > 1)
    ):
        what = f"{head} {sub} <package>"
    if what is None:
        return None
    return _approval("dependency", f"A dependency install ({what})")


def classify_argv(
    argv: list[str],
    cwd: str,
    branch_of: Callable[[str], str | None],
    switched_to_protected: bool = False,
    target_unresolved: bool = False,
    on_argv: Callable[[list[str], str], None] | None = None,
) -> Match | None:
    """The policy hit for one simple command's argv, or None. ``on_argv``
    sees every judged command with its effective cwd, so launch and egress
    matchers reuse this traversal instead of scanning raw text."""
    if not argv:
        return None
    if on_argv is not None:
        on_argv(argv, cwd)
    head = os.path.basename(argv[0])
    if head == "git":
        return _classify_git(
            argv[1:], cwd, branch_of, switched_to_protected, target_unresolved
        )
    if head == "herdr" and len(argv) > 2:
        if argv[2] in DENIED_HERDR.get(argv[1], frozenset()):
            return _deny(
                "worker-herdr-control",
                f"herdr {argv[1]} {argv[2]} drives or closes a pane.",
            )
        return None
    dependency = _classify_dependency(argv)
    if dependency is not None:
        return dependency
    script = _script_argv(argv)
    if not script:
        return None
    name = os.path.basename(script[0])
    sub_index = next(
        (i for i, arg in enumerate(script[1:], 1) if not arg.startswith("-")),
        None,
    )
    sub = script[sub_index] if sub_index is not None else None
    if name in TRACKER_SCRIPTS and sub == "run" and sub_index is not None:
        tail = script[sub_index + 1 :]
        if "--" in tail:
            # `run` executes its child command itself; judge that command instead.
            child = tail[tail.index("--") + 1 :]
            # The tracker resolves the item's checkout (and honours --cwd) itself;
            # the child's target is not provable from the command text.
            return classify_argv(
                child, cwd, branch_of, switched_to_protected, True, on_argv
            )
    if name in TRACKER_SCRIPTS and sub in DENIED_TRACKER_SUBCOMMANDS:
        return _deny(
            "worker-tracker-lifecycle",
            f"work_tracker.py {sub} is blocked in a worker session; offers go "
            "in the handoff digest.",
        )
    if (
        name in ("herdr_queue_runner.py", "herdr_queue_runner")
        and sub in DENIED_RUNNER_SUBCOMMANDS
    ):
        return _deny(
            "worker-runner-control", f"herdr_queue_runner.py {sub} is blocked."
        )
    if name == "pip":  # python -m pip install ...
        return _classify_dependency(script)
    return None


def classify_tokens(
    tokens: list[str],
    cwd: str,
    branch_of: Callable[[str], str | None],
    on_argv: Callable[[list[str], str], None] | None = None,
) -> list[Match]:
    """Every policy hit across one command line's simple commands, in order.
    A ``cd`` earlier in the line moves where later git commands run, and a
    ``git checkout``/``switch`` to a protected branch makes a later
    ``git merge`` a merge into that branch."""
    matches: list[Match] = []
    switched = False
    unresolved = False
    pending_commit = False
    subshell = any(tok in ("(", ")") for tok in tokens)
    for prefix, argv in simple_commands_with_prefix(tokens):
        prefix_unresolved = _prefix_unresolved(prefix)
        if prefix_unresolved and "env" in prefix and "git" in argv[1:]:
            # `env -C DIR git commit`: the wrapper's flag consumed DIR, so the
            # git program sits later in argv; keep the commit classified.
            argv = argv[argv.index("git", 1) :]
        after = _after_cd(argv, cwd)
        if after is not None:
            cwd, cd_unresolved = after
            unresolved = unresolved or cd_unresolved
            continue
        if pending_commit and "commit" in argv:
            # A `$(…)` in `-C` split at the parentheses, leaving the commit
            # later in the fragment (possibly with a path suffix).
            argv = argv[argv.index("commit") :]
            hit = _approval("commit", "git commit")
            matches.append(Match(hit.tier, hit.rule, hit.reason, target=None))
            pending_commit = False
            continue
        if os.path.basename(argv[0]) == "git":
            sub, _rest, directory = _git_subcommand(argv[1:])
            if (
                sub is None
                and directory is not None
                and _UNRESOLVED_RE.search(directory)
            ):
                pending_commit = True
                continue
        # A command-local assignment applies only to this simple command.
        command_unresolved = unresolved or prefix_unresolved
        if os.path.basename(argv[0]) == "git" and _switches_to_protected(argv[1:]):
            switched = True
        hit = classify_argv(argv, cwd, branch_of, switched, command_unresolved, on_argv)
        if hit is not None:
            matches.append(hit)
    if subshell:
        # A `cd` inside a subshell does not move the caller's directory.
        matches = [
            Match(h.tier, h.rule, h.reason, target=None)
            if h.tier == "approval" and h.rule == "commit"
            else h
            for h in matches
        ]
    return matches


# ── toolkit data ────────────────────────────────────────────────────────────

# Path-component-bounded names, matched against a raw command line.
# Spelled as paths under the toolkit data directory, so a repository's own
# fixture named launch_log.jsonl or config.json is not caught.
_DATA_COMMAND_RE = re.compile(
    r"data/backlog/verifier(?:[/\s'\"):;|&<>},`]|$)"
    r"|data/backlog/config\.json"
    r"|data/launch_log\.jsonl"
    r"|data/foreman/[A-Za-z0-9._-]*-watch-state\.json"
)


def _real(path: Path | str) -> str:
    return os.path.realpath(os.path.expanduser(str(path)))


def verifier_dir(backlog: str | None = None) -> Path:
    """The real verifier token directory under a toolkit work-items root."""
    if backlog is None:
        return Path(_real(work_tracker_storage.verifier_dir()))
    return Path(_real(Path(_real(backlog)) / "verifier"))


def is_verifier_token_path(path: str, backlog: str | None = None) -> bool:
    """Whether ``path`` is the verifier token directory or below it."""
    target = Path(_real(path))
    verifier = verifier_dir(backlog)
    return target == verifier or verifier in target.parents


def is_verifier_parent(path: str, backlog: str | None = None) -> bool:
    """Whether ``path`` is a directory the verifier token directory sits
    under. A recursive search rooted there would print the tokens."""
    return Path(_real(path)) in verifier_dir(backlog).parents


def denied_read_reason(path: str) -> str | None:
    """Why a read of ``path`` is a protected verifier token, or None."""
    return "the verifier token directory" if is_verifier_token_path(path) else None


def denied_data_reason(path: str) -> str | None:
    """Why a write to ``path`` (already absolute) is a protected toolkit data
    file, or None."""
    target = _real(path)
    backlog = Path(_real(agent_toolkit_paths.path_for("work-items")))
    foreman = backlog.parent / "foreman"
    target_path = Path(target)
    if is_verifier_token_path(path, str(backlog)):
        return "the verifier token directory"
    if target_path == backlog / "config.json":
        return "the backlog config"
    if target == _real(agent_toolkit_paths.path_for("launch-log")):
        return "the launch ledger"
    if target_path.parent == foreman and target_path.name.endswith("-watch-state.json"):
        return "a foreman watch-state file"
    return None


def classify_data_command(command: str) -> Match | None:
    """A deny for a Bash command naming a protected toolkit data file."""
    if _DATA_COMMAND_RE.search(command):
        return _deny(
            "worker-toolkit-data",
            "A command naming the backlog config, launch ledger, watch state or "
            "verifier tokens is blocked in a worker session.",
        )
    return None


def _temp_roots() -> tuple[str, ...]:
    """Scratch directories a worker may write without an approval."""
    return tuple(dict.fromkeys((_real(tempfile.gettempdir()), _real("/tmp"))))


def _own_decisions_artifact(target: Path, slug: str) -> bool:
    """Whether a real path is the worker's own decisions-dir artifact."""
    prefix = slug + "-"
    decisions = Path(_real(agent_toolkit_paths.path_for("decisions")))
    try:
        relative = target.relative_to(decisions)
    except ValueError:
        return False
    parts = relative.parts
    if len(parts) > 1 and parts[0] == slug:
        return True  # anywhere under <decisions>/<slug>/
    if len(parts) != 1 or not parts[0].startswith(prefix):
        return False
    try:
        for item in work_tracker_storage.load_all_items():
            item_id = item.get("id", "")
            if (
                isinstance(item_id, str)
                and len(item_id) > len(slug)
                and item_id.startswith(prefix)
                and parts[0].startswith(item_id + "-")
            ):
                return False
    except (
        work_tracker_storage.StoreLoadError,
        OSError,
        LookupError,
        TypeError,
    ):
        return False  # a corrupt or unreadable store keeps the approval
    return True


@dataclass(frozen=True)
class GlobList:
    """Declared patterns; ``problem`` means present but malformed."""

    declared: bool
    patterns: tuple[str, ...] = ()
    problem: str = ""


def _parse_glob_list(data: object, key: str) -> GlobList:
    """Validate one list-of-globs key of a parsed marker body."""
    if not isinstance(data, dict) or key not in data:
        return GlobList(False)
    raw = data[key]
    if not isinstance(raw, list):
        return GlobList(True, problem=f"{key} is not a list")
    patterns: list[str] = []
    for value in raw:
        if not isinstance(value, str) or not value:
            return GlobList(True, problem=f"{key} has an empty or non-string pattern")
        if os.path.isabs(value) or ".." in value.split("/"):
            return GlobList(True, problem=f"{key} has an absolute or escaping pattern")
        if "[^" in value:  # POSIX case, unlike fnmatch, uses [!...]
            return GlobList(True, problem=f"{key} has a non-POSIX negated class")
        patterns.append(value)
    return GlobList(True, tuple(patterns))


def parse_frozen_files(data: object) -> GlobList:
    return _parse_glob_list(data, "frozen_files")


def parse_no_egress(data: object) -> GlobList:
    return _parse_glob_list(data, "no_egress")


def glob_match(relative_path: str, declaration: GlobList) -> bool:
    """The one repo-relative glob matcher; a malformed declaration matches all."""
    if declaration.problem:
        return True
    return any(fnmatch.fnmatchcase(relative_path, p) for p in declaration.patterns)


def frozen_match(relative_path: str, declaration: GlobList) -> bool:
    """Whether a repo-relative path is frozen (any write if malformed)."""
    return relative_path == ".guard-rails.json" or glob_match(
        relative_path, declaration
    )


EGRESS_COMMANDS = frozenset({"curl", "wget", "scp", "rsync", "gh"})


def egress_script(script: list[str]) -> bool:
    """Whether a normalized script sends a local file to a model or uploader."""
    name = os.path.basename(script[0]) if script else ""
    return name == "adversarial_review.py" or name in EGRESS_COMMANDS


def egress_operands(script: list[str]) -> list[str]:
    """File operands of an egress script, with @/< and name= prefixes stripped."""
    operands: list[str] = []
    for arg in script[1:]:
        value = arg
        while "=" in value:
            head, tail = value.split("=", 1)
            if value.startswith("-") or head.isidentifier() or tail[:1] in ("@", "<"):
                value = tail
            else:
                break
        value = value.lstrip("@<")
        if (
            value
            and not value.startswith("-")
            and not re.match(r"^[a-zA-Z][\w+.-]*://", value)
        ):
            operands.append(value)
    return operands


def classify_no_egress(relative_path: str, declaration: GlobList) -> Match | None:
    """Hard deny for handing a declared file to a non-Claude model."""
    if not declaration.declared or not glob_match(relative_path, declaration):
        return None
    if declaration.problem:
        return _deny(
            "worker-no-egress-malformed",
            f"no_egress in .guard-rails.json is malformed ({declaration.problem})",
        )
    return _deny(
        "worker-no-egress",
        f"no_egress file {relative_path} may not reach a non-Claude model.",
    )


@dataclass(frozen=True)
class CountedCommands:
    """Declared argv prefixes; ``problem`` means present but malformed."""

    declared: bool
    prefixes: tuple[tuple[str, ...], ...] = ()
    problem: str = ""


def parse_counted_commands(data: object) -> CountedCommands:
    """Validate the ``counted_commands`` key of a parsed marker body."""
    if not isinstance(data, dict) or "counted_commands" not in data:
        return CountedCommands(False)
    raw = data["counted_commands"]
    if not isinstance(raw, list) or not raw:
        return CountedCommands(True, problem="not a non-empty list")
    if any(
        not isinstance(v, list)
        or not v
        or any(not isinstance(p, str) or not p for p in v)
        for v in raw
    ):
        return CountedCommands(True, problem="a prefix is empty or not all strings")
    return CountedCommands(True, tuple(tuple(v) for v in raw))


def counted_match(script: list[str], declaration: CountedCommands) -> bool:
    """Whether a normalized script argv starts with a declared prefix."""
    return any(script[: len(prefix)] == list(prefix) for prefix in declaration.prefixes)


def classify_frozen_write(relative_path: str, declaration: GlobList) -> Match | None:
    """The approval hit for a frozen write; ``relative_path`` is repo-relative."""
    if not declaration.declared or not frozen_match(relative_path, declaration):
        return None
    if declaration.problem:
        return _approval(
            "frozen-edit",
            f"A write in a repo with a malformed .guard-rails.json "
            f"({declaration.problem})",
        )
    return _approval("frozen-edit", f"A write to a frozen file ({relative_path})")


def classify_write(
    path: str, root: str | None, common_dir_of: Callable[[str], str | None]
) -> Match | None:
    """The policy hit for a write call; own decisions artifacts are exempt."""
    reason = denied_data_reason(path)
    if reason is not None:
        return _deny("worker-toolkit-data", f"Writing {reason} is blocked.")
    if not root:
        return _approval(
            "outside-write", f"A write with no worker root on record ({path})"
        )
    target = _real(path)
    capture = os.environ.get("PI_WORKER_CAPTURE_FILE", "")
    if capture and target == _real(capture):
        return None  # the handoff digest the launcher pointed this worker at
    for temp in _temp_roots():
        if target == temp or target.startswith(temp.rstrip(os.sep) + os.sep):
            return None
    slug = worker_slug()
    if slug and _own_decisions_artifact(Path(target), slug):
        return None
    if in_worker_repo(target, root, common_dir_of):
        return None
    return _approval(
        "outside-write", f"A write outside the worker's repository ({path})"
    )


def in_worker_repo(
    path: str, root: str | None, common_dir_of: Callable[[str], str | None]
) -> bool:
    """Whether ``path`` lies in the repository of the launch directory
    ``root``; walks up to the nearest existing directory first."""
    repo = common_dir_of(root) if root else None
    if repo is None:
        return False
    directory = os.path.dirname(_real(path))
    while directory and not os.path.isdir(directory):
        parent = os.path.dirname(directory)
        if parent == directory:
            break
        directory = parent
    return common_dir_of(directory) == repo


# ── approval records ────────────────────────────────────────────────────────


def _safe_name(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise ValueError(f"not a safe name: {name!r}")
    return name


def approvals_dir(slug: str) -> Path:
    """Where ``slug``'s one-shot approvals wait to be consumed."""
    _safe_name(slug)
    return agent_toolkit_paths.path_for("question-answers") / "approvals" / slug


def launch_record_path(agent: str) -> Path:
    """The durable launch record for ``agent``, beside the approvals."""
    return (
        agent_toolkit_paths.path_for("question-answers")
        / "launch-records"
        / f"{_safe_name(agent)}.json"
    )


def write_launch_record(
    *, agent: str, pane: str, slug: str, cwd: str
) -> dict[str, object]:
    """Atomically publish the identifiers grant needs; raise on OSError.

    The launch writes this before delivering the prompt, so an unwritable
    record fails the launch loudly rather than leaving a worker grant cannot
    serve.
    """
    record: dict[str, object] = {
        "version": 1,
        "agent": agent,
        "pane": pane,
        "slug": slug,
        "cwd": _real(cwd),
    }
    with migration_lock.shared("question-answers"):
        path = launch_record_path(agent)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        cli_common.atomic_write_text(path, json.dumps(record), mode=0o600)
    return record


def read_launch_record(agent: str) -> dict[str, object] | None:
    """The launch record for ``agent``, or None when it is missing/malformed."""
    try:
        record = json.loads(launch_record_path(agent).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and record.get("version") == 1 else None


def write_approval(
    slug: str,
    approval_class: str,
    root: str,
    *,
    worktree: str | None = None,
    now: float | None = None,
) -> dict[str, object]:
    """Write ``slug``'s one-shot approval for ``approval_class``; replaces an
    unused one of the same class. Dependency and outside-write approvals bind
    to the worker's launch directory ``root``; a commit approval binds to the
    real path of ``worktree`` and refuses one without it. Returns the record."""
    if approval_class not in APPROVAL_CLASSES:
        raise ValueError(f"unknown approval class: {approval_class!r}")
    if approval_class == "commit" and (not isinstance(worktree, str) or not worktree):
        raise ValueError("a commit approval requires --worktree")
    issued = time.time() if now is None else now
    record: dict[str, object] = {
        "version": 1,
        "slug": slug,
        "class": approval_class,
        "root": _real(root),
        "issued_at": issued,
        "expires_at": issued + APPROVAL_TTL_S,
    }
    if approval_class == "commit":
        record["worktree"] = _real(worktree)
    with migration_lock.shared("question-answers"):
        directory = approvals_dir(slug)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        cli_common.atomic_write_text(
            directory / f"{approval_class}.json", json.dumps(record), mode=0o600
        )
    return record


def remove_approval(slug: str, approval_class: str) -> None:
    """Remove ``slug``'s unused approval, for a grant whose answer never went out."""
    with migration_lock.shared("question-answers"):
        (approvals_dir(slug) / f"{approval_class}.json").unlink(missing_ok=True)


def consume_approval(
    slug: str,
    approval_class: str,
    root: str | None,
    *,
    commit_target: str | None = None,
    top_level_of: Callable[[str], str | None] | None = None,
    now: float | None = None,
) -> bool:
    """Use ``slug``'s approval for ``approval_class`` if a valid one waits:
    True exactly once per record. The record is claimed by an atomic rename
    first, so two concurrent calls cannot both use it; a stale, malformed or
    binding-mismatch record is removed and refused. A commit is bound to the
    repository top level of ``commit_target``; other classes to ``root``."""
    try:
        path = approvals_dir(slug) / f"{approval_class}.json"
    except ValueError:
        return False
    claimed = path.with_name(f"{path.name}.{os.getpid()}.claimed")
    with migration_lock.shared("question-answers"):
        try:
            os.rename(path, claimed)
        except OSError:
            return False
        try:
            record = json.loads(claimed.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            record = None
        finally:
            claimed.unlink(missing_ok=True)
    if not isinstance(record, dict):
        return False
    current = time.time() if now is None else now
    expires = record.get("expires_at")
    if not (
        record.get("version") == 1
        and record.get("slug") == slug
        and record.get("class") == approval_class
        and isinstance(expires, int | float)
        and current < expires
    ):
        return False
    if approval_class != "commit":
        return root is not None and record.get("root") == _real(root)
    worktree = record.get("worktree")
    if commit_target is None or not isinstance(worktree, str) or not worktree:
        return False
    if top_level_of is None:
        return False  # a commit consumed without a repo lookup is refused
    top = top_level_of(commit_target)
    return top is not None and _real(top) == _real(worktree)


# ── launcher-kept launch budget ─────────────────────────────────────────────
def launch_budget_dir(slug: str) -> Path:
    """The protected directory holding ``slug``'s budget and counted slots."""
    return (
        agent_toolkit_paths.path_for("question-answers")
        / "launch-budgets"
        / _safe_name(slug)
    )


def write_launch_budget(slug: str, limit: int) -> None:
    """Publish ``slug``'s cap; existing slot files are never reset."""
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
        raise ValueError(f"not a non-negative launch budget: {limit!r}")
    with migration_lock.shared("question-answers"):
        directory = launch_budget_dir(slug)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        cli_common.atomic_write_text(
            directory / "budget.json", json.dumps({"limit": limit}), mode=0o600
        )


def launch_count(slug: str) -> int:
    """How many counted launches have taken slots for ``slug``."""
    try:
        return len(list((launch_budget_dir(slug) / "slots").iterdir()))
    except OSError:
        return 0


def claim_launch_slots(slug: str, n: int = 1, *, extra: bool = False) -> bool:
    """Claim ``n`` launch slots with ``O_CREAT|O_EXCL`` files, so exactly one
    concurrent caller takes each slot. Within the cap the lowest free k in
    1..limit is used; a granted launch takes the first free k above the cap.
    A failed multi-slot claim removes the files it created.
    """
    try:
        budget = json.loads(
            (launch_budget_dir(slug) / "budget.json").read_text(encoding="utf-8")
        )
        limit = budget["limit"] if isinstance(budget, dict) else 0
    except (OSError, ValueError, KeyError, TypeError):
        limit = 0
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
        limit = 0
    directory = launch_budget_dir(slug) / "slots"
    created: list[Path] = []
    with migration_lock.shared("question-answers"):
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            k = limit + 1 if extra else 1
            while len(created) < n and (extra or k <= limit):
                path = directory / str(k)
                try:
                    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                except FileExistsError:
                    k += 1
                    continue
                os.close(fd)
                created.append(path)
                k += 1
            if len(created) == n:
                return True
        except OSError:
            pass
        for path in created:
            path.unlink(missing_ok=True)
        return False
