#!/usr/bin/env python3
"""Check that this machine's agent-toolkit install works, then say what to type first.

Run it after ``install.sh``, or whenever something seems off. It prints one
line per check and changes nothing. Each problem comes with its fix.

What it checks:

- ``python3`` on PATH is 3.12 or newer. Hooks run plain ``python3``, which can
  be older than the Python the installer chose.
- At least one agent is set up and its command is on PATH.
- The installed links match ``links.toml`` (the ``install.py --check-links``
  audit).
- The write guard, for each agent: its hook is registered, it refuses a
  described ``git commit --no-verify`` on ``main``, and it allows a described
  ``git status``. Neither command is run. This does not prove that the agent
  calls the hook. An installer run keeps an existing settings file, so a
  Claude Code user can have every link and still have no guard.
- GitHub Copilot CLI is new enough to show why a hook refused a call, and
  ``copilot-work`` exists in a new shell. That check starts ``$SHELL``, so your
  startup file runs as it does for any new terminal.
- When this machine cannot create an OS sandbox, a note says grounded outside
  reviews cannot run and what happens instead; it stays silent when they can.
- With ``--models``, every review model answers one small request. These are
  real model calls and are logged like any other review call.

Usage:
    setup_check.py             check the install
    setup_check.py --models    also call each review model once

Flags
  --models       also call each review model once (uses your model quota)
  --quiet, -q    show only problems and the result
  --verbose, -v  also list each link problem

Exit codes: 0 when nothing failed (warnings are allowed), 1 when a check
failed, 2 for an argument error.
"""

# ruff: noqa: E402 -- the version check must run before imports that need 3.12.

import sys

if sys.version_info < (3, 12):  # noqa: UP036 -- reports an old Python
    sys.stderr.write(
        "✗ Python: this is {}.{}, but agent-toolkit needs 3.12 or newer\n"
        "    fix: install a newer Python and make sure `python3 --version` shows it.\n".format(
            *sys.version_info[:2]
        )
    )
    sys.exit(1)

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import cli_common
import failure_contract
import harness_spec
import link_inspect
import llm_backends
import settings_seed_drift_check

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "none"

REPO = Path(__file__).resolve().parents[1]

MIN_COPILOT = (1, 0, 128)
"""First release that shows a hook's reason; see copilot/CLAUDE_CODE_PARITY.md."""

SHELL_LINE = '[[ -f "$HOME/.agent-tools.zsh" ]] && source "$HOME/.agent-tools.zsh"'

_SHELL_TIMEOUT_SECONDS = 10
_GUARD_TIMEOUT_SECONDS = 30
_OLD_PYTHON_PROBE = "import sys; sys.exit(sys.version_info < (3, 12))"

# Where each agent keeps the hook that calls the guard: a settings file for
# those with command hooks, the extension file itself for the others.
_HOOK_FILES = {
    "claude": ".claude/settings.json",
    "copilot": ".copilot/hooks/pre-tool-use.json",
    "agy": ".gemini/config/hooks.json",
}
_GUARD_EXTENSIONS = {
    "pi": ".pi/agent/extensions/guard-rails.ts",
    "opencode": ".config/opencode/plugin/guard-rails.ts",
}

_ADVICE: dict[failure_contract.SharedState, str] = {
    failure_contract.SharedState.USAGE: "correct the arguments and rerun",
    failure_contract.SharedState.INTERRUPTED: "rerun when ready",
    failure_contract.SharedState.UNCLASSIFIED: (
        "report the error above; the setup was not fully checked"
    ),
}


@dataclass(frozen=True)
class Check:
    """One reported line. ``mark`` is ok, note, warn or fail."""

    mark: str
    name: str
    detail: str
    fix: str = ""


def _run(
    argv: Sequence[str],
    *,
    stdin: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``argv`` with no terminal, so nothing it starts can prompt."""
    return subprocess.run(
        list(argv),
        input=stdin or "",
        env=None if env is None else dict(env),
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        start_new_session=True,
        check=False,
    )


def _installer(args: str) -> str:
    """An installer command that this machine's profile accepts."""
    work = settings_seed_drift_check.resolve_profile() == "work"
    return f"`{REPO}/install.sh {args}{' --profile=work' if work else ''}`"


def check_python() -> Check:
    """Check the ``python3`` that hooks will run, not the one running this."""
    fix = "install Python 3.12 or newer and make sure `python3 --version` shows it"
    try:
        code = _run(["python3", "-c", _OLD_PYTHON_PROBE], timeout=30).returncode
    except (OSError, subprocess.SubprocessError) as exc:
        return Check("fail", "Python", f"python3 did not run: {exc}", fix)
    if code:
        return Check("fail", "Python", "python3 is older than 3.12", fix)
    return Check("ok", "Python", "python3 is 3.12 or newer")


def set_up_harnesses(specs: Sequence[link_inspect.LinkSpec], home: Path) -> list[str]:
    """Agents with an installed link of their own, working or not.

    Broken links count: an agent whose links all broke must be reported.
    """
    found = {
        spec.harness
        for spec in specs
        if spec.harness and not spec.dir
        for dest in [link_inspect.expand_dest(spec.dest, home)]
        if dest.is_symlink()
    }
    return [name for name in harness_spec.HARNESSES if name in found]


def check_harnesses(names: Sequence[str], startable: Sequence[str]) -> list[Check]:
    """Report which agents are set up, and which of those can start."""
    if not names:
        fix = f"run {_installer('--harness=all')}"
        return [Check("fail", "Agents", "none is set up", fix)]
    # One missing command is only a warning while another agent can start.
    missing = "warn" if startable else "fail"
    checks = []
    for name in names:
        spec = harness_spec.HARNESSES[name]
        if name in startable:
            checks.append(Check("ok", spec.display_name, "set up"))
        else:
            detail = f"set up, but `{spec.cli}` is not on PATH"
            checks.append(Check(missing, spec.display_name, detail, spec.install_hint))
    return checks


def check_links(
    specs: Sequence[link_inspect.LinkSpec],
    home: Path,
    names: Sequence[str],
    verbose: bool,
) -> list[Check]:
    """Run the shared link audit for the agents that are set up."""
    system = os.uname().sysname
    result = link_inspect.collect_link_findings(
        repo_root=REPO,
        home=home,
        harnesses=names,
        is_mac=system == "Darwin",
        is_linux=system == "Linux",
        is_wsl=link_inspect.detect_wsl(system),
        profile=settings_seed_drift_check.resolve_profile(),
        manifest_file=link_inspect.manifest_path(home),
        specs=specs,
        managed_dirs=link_inspect.load_managed_dirs(REPO / "links.toml"),
    )
    checks = []
    if result.findings:
        detail = f"{len(result.findings)} problem(s)"
        if verbose:
            found = link_inspect.render_findings(result.findings, str, repo_root=REPO)
            detail += "".join(
                f"\n    {line}" for lines in found.values() for line in lines
            )
        fix = "rerun the installer; add --verbose here to list them"
        checks.append(Check("fail", "Links", detail, fix))
    for root, count in sorted(result.foreign.items()):
        checks.append(
            Check(
                "warn",
                "Links",
                f"{count} belong to another checkout, {root}, and were not checked",
                f"run {root}/agent-scripts/setup_check.py instead",
            )
        )
    return checks or [Check("ok", "Links", "all correct")]


def _is_guard_group(harness: str, hook: Mapping[str, object], group: object) -> bool:
    """Whether one pre-tool entry is the guard, covering the declared tools."""
    key = "bash" if harness == "copilot" else "command"
    try:
        matcher = group.get("matcher") or "*"  # type: ignore[attr-defined]
        # Copilot puts the command on the entry; the others nest a list.
        entries = [group] if harness == "copilot" else group["hooks"]  # type: ignore[index]
        commands = [e.get(key) for e in entries if e.get("type") == "command"]
        tools, wanted = matcher.split("|"), str(hook["matcher"]).split("|")
    except (KeyError, TypeError, AttributeError):
        return False  # the user's own entry, in some other shape
    return hook[key] in commands and (matcher == "*" or set(tools) >= set(wanted))


def _hook_registered(harness: str, path: Path) -> bool:
    """Whether ``path`` holds the guard entry the toolkit declares.

    Raises OSError or ValueError when the file cannot be read as JSON.
    """
    hook = harness_spec.LIFECYCLE_HOOKS["PreToolUse"][harness]
    assert isinstance(hook, dict)
    data = json.loads(path.read_text(encoding="utf-8"))
    event = "preToolUse" if harness == "copilot" else "PreToolUse"
    try:
        groups = list(data[hook.get("block", "hooks")][event])
    except (KeyError, TypeError):
        return False  # no pre-tool hooks at all
    return any(_is_guard_group(harness, hook, group) for group in groups)


def _guard_call(harness: str, command: str, repo: Path) -> tuple[list[str], str]:
    """Arguments and stdin describing ``command`` the way ``harness`` does."""
    cwd = str(repo)
    if harness == "claude":
        payload: dict[str, object] = {
            "tool_name": "Bash",
            "cwd": cwd,
            "tool_input": {"command": command},
        }
    elif harness == "copilot":
        payload = {
            "toolName": "bash",
            "cwd": cwd,
            "toolArgs": json.dumps({"command": command}),
        }
    elif harness == "agy":
        args = {"CommandLine": command, "Cwd": cwd}
        payload = {"toolCall": {"name": "run_command", "args": args}}
    else:
        neutral = ["--tool", "bash", "--cwd", cwd, "--command", command]
        return ["--harness", harness, *neutral], ""
    return ["--harness", harness], json.dumps(payload)


def _guard_denies(harness: str, command: str, home: Path, tmp: Path) -> bool:
    """Ask the installed guard about ``command``; raise ValueError if unclear."""
    guard = home / ".agent-toolkit/scripts/guard_rails.py"
    flags, stdin = _guard_call(harness, command, tmp / "repo")
    result = _run(
        ["python3", str(guard), *flags],
        stdin=stdin,
        env=_guard_env(tmp),
        timeout=_GUARD_TIMEOUT_SECONDS,
    )
    answer = json.loads(result.stdout)
    try:
        if harness == "claude":
            # Claude's allow is a PreToolUse answer with no decision in it.
            section = answer["hookSpecificOutput"]
            allow = "allow" if section["hookEventName"] == "PreToolUse" else None
            decision = section.get("permissionDecision", allow)
        else:
            decision = answer["decision"]
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"unexpected answer {result.stdout!r}") from exc
    if decision not in ("allow", "deny"):
        raise ValueError(f"unexpected answer {result.stdout!r}")
    denied = decision == "deny"
    # Copilot obeys the exit status: a printed deny with exit 0 lets the call run.
    expected = 2 if denied and harness == "copilot" else 0
    if result.returncode != expected:
        raise ValueError(f"exit {result.returncode}, expected {expected}")
    return denied


def _guard_env(tmp: Path) -> dict[str, str]:
    """This environment, but with toolkit data in ``tmp`` and no git overrides."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(AGENT_TOOLKIT_HOME=str(tmp / "toolkit"), XDG_STATE_HOME=str(tmp))
    return env


def _make_repo(repo: Path) -> None:
    """The least that git accepts as an empty repository on ``main``."""
    for name in ("objects", "refs"):
        (repo / ".git" / name).mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n")


def check_guard(harness: str, home: Path) -> Check:
    """Check that ``harness``'s guard is registered and refuses what it should."""
    name = f"Guard for {harness_spec.HARNESSES[harness].display_name}"
    reinstall = f"run {_installer(f'--harness={harness}')}"
    if harness in _GUARD_EXTENSIONS:
        path = home / _GUARD_EXTENSIONS[harness]
        if not path.is_file():
            return Check("fail", name, f"{path} is missing", reinstall)
    elif harness in _HOOK_FILES:
        path = home / _HOOK_FILES[harness]
        try:
            registered = _hook_registered(harness, path)
        except (OSError, ValueError) as exc:
            return Check("fail", name, f"cannot read {path}: {exc}", reinstall)
        if not registered:
            lead = (
                f"run {_installer(f'--harness={harness}')} — it adds the toolkit's "
                "hooks when your file has none; if it has some, "
                if harness in ("claude", "agy")
                else "the installer keeps a file you already had. "
            )
            return Check(
                "fail",
                name,
                f"{path} does not have the toolkit's guard hook",
                lead + f"copy the missing hooks in from {REPO}/{harness}/. Or save "
                "a copy of your file, then replace it with "
                f"{_installer(f'--harness={harness} --reseed')}",
            )
    else:
        return Check("note", name, "none: the toolkit does not add hooks here")
    if os.environ.get("GUARD_RAILS_OFF") == "1":
        return Check(
            "fail",
            name,
            "switched off by GUARD_RAILS_OFF=1",
            "unset GUARD_RAILS_OFF where you start your agent",
        )
    try:
        with tempfile.TemporaryDirectory(prefix="setup-check-") as raw:
            tmp = Path(raw)
            _make_repo(tmp / "repo")
            refuses = _guard_denies(harness, "git commit --no-verify -m x", home, tmp)
            allows = not _guard_denies(harness, "git status", home, tmp)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return Check("fail", name, f"the test did not run: {exc}", reinstall)
    if not refuses:
        return Check("fail", name, "did not refuse a blocked command", reinstall)
    if not allows:
        return Check("fail", name, "refused a harmless command", reinstall)
    return Check("ok", name, "registered, and refuses what it should")


def check_copilot_version() -> Check:
    """Warn when Copilot is too old to show why a hook refused a call."""
    name = "Copilot version"
    wanted = ".".join(map(str, MIN_COPILOT))
    fix = "run `copilot update`"
    try:
        version = cli_common.binary_version("copilot")
    except cli_common.VersionLookupError as exc:
        return Check("warn", name, f"could not be read: {exc}", fix)
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", version)
    if not match:
        return Check("warn", name, f"not recognised: {version!r}", fix)
    if tuple(map(int, match.groups())) < MIN_COPILOT:
        detail = f"{version} hides why a hook refused a call; {wanted} shows it"
        return Check("warn", name, detail, fix)
    return Check("ok", name, version)


def check_copilot_work() -> Check:
    """Check that a new terminal knows ``copilot-work``."""
    shell = os.environ.get("SHELL", "")
    fix = f"add this line to ~/.zshrc or ~/.bashrc, then open a new terminal: {SHELL_LINE}"
    if Path(shell).name not in ("zsh", "bash"):
        detail = f"cannot be checked in {shell or 'an unknown shell'}"
        return Check("warn", "copilot-work", detail, "use zsh or bash")
    try:
        code = _run(
            [shell, "-ic", "alias copilot-work"], timeout=_SHELL_TIMEOUT_SECONDS
        ).returncode
    except (OSError, subprocess.SubprocessError) as exc:
        return Check("warn", "copilot-work", f"could not be checked: {exc}", fix)
    if code:
        return Check("warn", "copilot-work", "is not defined in a new terminal", fix)
    return Check("ok", "copilot-work", "is defined in a new terminal")


def check_review_sandbox() -> list[Check]:
    """Report the missing-sandbox fallback, and stay silent when sandboxed.

    The probe is namespace creation only; backend-specific bind checks are not
    run here, so the note says the sandbox itself is missing, not that every
    review path is unusable.
    """
    if llm_backends.containment_available():
        return []
    detail = (
        "grounded outside reviews cannot run — this machine has no working "
        "sandbox, so review-diff uses its same-model fallback, text-only "
        "reviews still run, and a plan critique refuses unless run with "
        "--text-only"
    )
    return [Check("note", "Reviews", detail)]


def _probe_rows(report: str) -> list[dict[str, object]]:
    """The probe report's rows; raise if any is not one it is known to print."""
    rows = json.loads(report)["probes"]
    if not isinstance(rows, list):
        raise TypeError(f"probes is {rows!r}, not a list")
    for row in rows:
        known = row["status"] in ("ok", "unavailable", "not_installed")
        if not known or not row["backend"]:
            raise ValueError(f"unexpected row {row!r}")
    return [row for row in rows if row["status"] != "not_installed"]


def check_models() -> list[Check]:
    """Call every review model once through ``adversarial_review.py probe``."""
    script = REPO / "agent-scripts" / "adversarial_review.py"
    result = _run([sys.executable, str(script), "probe", "--quiet"])
    try:
        rows = _probe_rows(result.stdout)
    except (ValueError, KeyError, TypeError) as exc:
        tail = result.stderr.strip().splitlines()[-3:]
        detail = f"the model check gave no report ({exc!r}) {' '.join(tail)}"
        return [Check("fail", "Review models", detail, f"run {script} probe")]
    if not rows:
        detail = "no tool that can run a review was found"
        fix = "install one, or work without reviews"
        return [Check("warn", "Review models", detail, fix)]
    checks = []
    for row in rows:
        label = f"{row['backend']} {row.get('model') or 'default model'}"
        if row["status"] == "ok":
            checks.append(Check("ok", "Review model", f"{label} answered"))
            continue
        detail = f"{label} did not answer: {row.get('detail')}"
        fix = f"remove or replace it in {row.get('pool_var') or 'your review settings'}"
        checks.append(Check("warn", "Review model", detail, fix))
    return checks


def first_steps(startable: Sequence[str], alias_works: bool) -> list[str]:
    """What to type first, for the agents that can start."""
    lines = ["You're set. In a terminal, go to one of your own repositories."]
    for name in startable:
        cli = harness_spec.HARNESSES[name].cli
        start = "copilot-work" if name == "copilot" and alias_works else cli
        dashboard = "$dashboard" if name == "codex" else "/dashboard"
        lines.append(f"  Start `{start}`, then type: {dashboard}")
    if "copilot" in startable:
        guide = REPO / "docs" / "copilot-getting-started.md"
        lines.append(f"  New to this with Copilot? Follow {guide} from step 4.")
    return lines


def _print(check: Check, quiet: bool) -> None:
    marks = {
        "ok": cli_common.PALETTE.ok("✓"),
        "note": cli_common.PALETTE.dim("·"),
        "warn": cli_common.PALETTE.warn("⚠"),
        "fail": cli_common.PALETTE.error("✗"),
    }
    if quiet and check.mark in ("ok", "note"):
        return
    print(f"{marks[check.mark]} {check.name}: {check.detail}")
    if check.fix:
        print(f"    fix: {check.fix}")


def build_parser() -> argparse.ArgumentParser:
    parser = failure_contract.ContractArgumentParser(
        script="setup_check",
        description="Check this machine's agent-toolkit install, then say what to "
        "type first.",
    )
    parser.add_argument(
        "--models",
        action="store_true",
        help="also call each review model once (uses your model quota)",
    )
    cli_common.add_verbosity_args(parser)
    return parser


def _run_main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    cli_common.PALETTE.enabled = cli_common.color_enabled(sys.stdout)
    home = Path.home()
    failed = False

    def report(*checks: Check) -> None:
        nonlocal failed
        for check in checks:
            _print(check, args.quiet)
            failed = failed or check.mark == "fail"

    report(check_python())
    if failed:  # every later check runs python3 as well
        print("\nFix the ✗ line, then run this again.")
        raise failure_contract.DeclaredResult(1)
    names: list[str] = []
    startable: list[str] = []
    try:
        specs = link_inspect.load_links(REPO / "links.toml")
        names = set_up_harnesses(specs, home)
        startable = [n for n in names if shutil.which(harness_spec.HARNESSES[n].cli)]
        report(*check_harnesses(names, startable))
        if names:
            report(*check_links(specs, home, names, args.verbose))
    except (OSError, ValueError, TypeError) as exc:
        fix = "restore links.toml in that checkout (`git status` shows changes)"
        report(Check("fail", "Links", f"{REPO} could not be checked: {exc}", fix))
    for name in names:
        report(check_guard(name, home))
    alias_works = False
    if "copilot" in startable:
        report(check_copilot_version())
        alias = check_copilot_work()
        alias_works = alias.mark == "ok"
        report(alias)
    report(*check_review_sandbox())
    if args.models:
        cli_common.qprint("Calling each review model once...", quiet=args.quiet)
        report(*check_models())
    else:
        detail = "not called. To test them (uses your model quota), add --models"
        report(Check("note", "Review models", detail))

    print()
    if failed:
        print("Fix the ✗ lines, then run this again.")
        raise failure_contract.DeclaredResult(1)
    print("\n".join(first_steps(startable, alias_works)))


def main(argv: Sequence[str] | None = None) -> None:
    failure_contract.run_command("setup_check", lambda: _run_main(argv), advice=_ADVICE)


if __name__ == "__main__":
    main()
