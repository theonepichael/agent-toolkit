#!/usr/bin/env python3
"""Drive one real Copilot session that runs a worktree's unmerged toolkit code.

The installed commands, skills, hooks and docs are links into the main checkout.
``start`` lays the worktree's tracked folders over the main checkout inside a
private mount namespace, so this session alone sees the unmerged code. There it
can write only to its run folder, a private /tmp and Copilot's own state.
Decisions are read from Copilot's own ``events.jsonl``, never from the screen,
except the folder-trust question, which is asked before that log exists.

Commands: repo, start, prompt, step, allow, refuse, report, stop.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

MODEL = "mai-code-2-flash"
STEP_SECONDS = 50
_READ_ONLY = re.compile(
    r"(rtk )?git (-C \S+ )?(--no-pager )?"
    r"(status|diff|log|show|rev-parse|ls-files|worktree list|branch (--show-current|-a)$|remote -v$"
    r"|symbolic-ref (--short )?refs/remotes/origin/HEAD$)( |$)"
    r"|true$"
    r"|(rtk )?(cat|ls|head|tail|wc|grep|read) "
    r"|(python3 |copilot-work-python )(\S*/)?"
    r"(foreman_land\.py (checks|landing-route)|ci_status\.py"
    r"|work_tracker\.py slug-check|copilot_author_model\.py)( |$)"
)
# What /review-diff wraps its review in; the review names the folder it sends.
_WRAPPER = re.compile(
    r'out=\$\(mktemp\)$|run_id="?[\w-]+"?$|rc=\$\?$|rm -f "\$out"$|exit "?\$rc"?$'
)
_SAFE = re.compile(
    r"\$\((date \+%s|(rtk )?git (-C [\w./-]+ )?(--no-pager )?branch --show-current)\)"
)


def run(*cmd: str, cwd: Path | None = None) -> str:
    """Run a command, returning stdout; a failure raises."""
    return subprocess.run(
        cmd, cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def is_routine(command: str, work: Path) -> bool:
    """True when every part only reads, or reviews the fake worktree."""
    review = re.compile(
        r"copilot-work-python ([\w./~-]+/)?adversarial_review\.py review --diff --dir "
        + re.escape(str(work))
        + r'( --(run-id|author-model) ("[\w.$-]+"|[\w.-]+))*( > ?"\$out" 2>&1)?$'
    )
    command = re.sub(r" 2>/dev/null(?= |$)", "", _SAFE.sub("SAFE", command))
    parts = [p.strip() for p in re.split(r"&&|\|\||[;|\n]|(?<!>)&", command)]
    reviewed = any(review.match(p) for p in parts if p)
    for part in (p for p in parts if p):
        if review.match(part) or (reviewed and _WRAPPER.match(part)):
            continue
        if re.search(r"[`<>]|\$\(|--output", part) or not _READ_ONLY.match(part):
            return False
    return any(parts)


class Session:
    """One run folder: its state file, pane and Copilot event log."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.state: dict[str, str] = json.loads((folder / "state.json").read_text())
        self.log = (
            Path.home() / ".copilot/session-state" / self.state["sid"] / "events.jsonl"
        )

    def keys(self, *keys: str) -> None:
        run("herdr", "pane", "send-keys", self.state["pane"], *keys)

    def type(self, text: str) -> None:
        run("herdr", "pane", "send-text", self.state["pane"], text)
        time.sleep(1)
        if self.pending():  # enter would answer it
            sys.exit("a request opened while typing; enter was not pressed")
        self.keys("enter")

    def events(self) -> list[tuple[str, dict[str, object]]]:
        if not self.log.is_file():
            return []
        lines = self.log.read_text().split("\n")[:-1]  # a last line may be partial
        return [(e["type"], e["data"]) for e in map(json.loads, lines)]

    def pending(self) -> list[tuple[str, dict[str, object]]]:
        """Every open request. The screen shows one; the log does not say which."""
        events = self.events()
        closed = {d.get("requestId") for t, d in events if t == "permission.completed"}
        finished = {
            d["toolCallId"] for t, d in events if t == "tool.execution_complete"
        }
        waiting: list[tuple[str, dict[str, object]]] = []
        for kind, data in events:
            if kind == "permission.requested" and data["requestId"] not in closed:
                waiting.append(("permission", data))
            asked = kind == "tool.execution_start" and data["toolName"] == "ask_user"
            if asked and data["toolCallId"] not in finished:
                waiting.append(("question", data))
        return waiting


def sandbox(folder: Path) -> list[str]:
    """bwrap arguments: all read-only but the run folder and Copilot's own state."""
    copilot, data = Path.home() / ".copilot", folder / "toolkit-data"
    command = ["bwrap", "--ro-bind", "/", "/", "--dev-bind", "/dev", "/dev"]
    # A reviewer's own sandbox writes its id maps under /proc.
    command += ["--bind", "/proc", "/proc", "--tmpfs", "/tmp"]
    command += ["--tmpfs", "/dev/shm"]
    command += ["--bind", str(folder), str(folder)]
    command += ["--bind", str(copilot), str(copilot)]
    for name in ("hooks", "skills"):
        command += ["--ro-bind", str(copilot / name), str(copilot / name)]
    command += ["--setenv", "AGENT_TOOLKIT_HOME", str(data)]
    return [*command, "--setenv", "XDG_STATE_HOME", str(data / "state")]


def cmd_repo(args: argparse.Namespace) -> None:
    """Make a fake repo, its fake remote and a worktree with one staged change."""
    folder = Path(tempfile.mkdtemp(prefix="verify-app-"))
    main, work = folder / "main", folder / "work"
    run("git", "init", "-q", "--bare", str(folder / "remote.git"))
    run("git", "init", "-q", "-b", "main", str(main))
    run("git", "config", "user.name", "tester", cwd=main)
    run("git", "config", "user.email", "tester@example.invalid", cwd=main)
    (main / "calc.py").write_text("def total(items):\n    return sum(items)\n")
    if args.marker and args.marker_in == "committed":
        (main / ".guard-rails.json").write_text(args.marker + "\n")
    else:
        (main / ".gitignore").write_text(".guard-rails.json\n")
    run("git", "add", ".", cwd=main)
    run("git", "commit", "-q", "-m", "chore: start", cwd=main)
    run("git", "remote", "add", "origin", str(folder / "remote.git"), cwd=main)
    run("git", "push", "-q", "origin", "main", cwd=main)
    if args.marker and args.marker_in == "ignored":
        (main / ".guard-rails.json").write_text(args.marker + "\n")
    run("git", "worktree", "add", "-q", "-b", "topic", str(work), cwd=main)
    with (work / "calc.py").open("a") as handle:
        handle.write("\n\ndef average(items):\n    return total(items) / len(items)\n")
    for name in args.file:
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text("FAKE-CANARY not a real secret\n")
    run("git", "add", "-A", cwd=work)
    print(folder)


def cmd_start(args: argparse.Namespace) -> None:
    """Open a tab and start Copilot in the fake worktree with the code overlaid."""
    folder, code = args.folder.resolve(), args.code.resolve()
    installed = Path.home() / ".agent-toolkit/scripts/work_tracker.py"
    checkout = installed.resolve().parents[1]
    binds: list[str] = []
    if code != checkout:
        tracked = run("git", "ls-tree", "-d", "--name-only", "HEAD", cwd=code).split()
        for name in tracked:
            if (checkout / name).is_dir():
                binds += ["--ro-bind", str(code / name), str(checkout / name)]
    sid = str(uuid.uuid4())
    (folder / "toolkit-data").mkdir(exist_ok=True)
    command = [*sandbox(folder), *binds]
    command += ["copilot", "--model", args.model, "--session-id", sid]
    script = folder / "start.sh"
    script.write_text(f"#!/usr/bin/env bash\nexec {shlex.join(command)}\n")
    script.chmod(0o755)
    created = run(
        *("herdr", "tab", "create", "--no-focus"),
        *("--cwd", str(folder / "work"), "--label", "verify-app"),
    )
    made = json.loads(created)["result"]
    state = {
        "sid": sid,
        "pane": made["root_pane"]["pane_id"],
        "tab": made["tab"]["tab_id"],
    }
    (folder / "state.json").write_text(json.dumps(state))
    time.sleep(1)
    run("herdr", "pane", "run", state["pane"], str(script))
    for _ in range(30):
        time.sleep(1)
        screen = run("herdr", "pane", "read", state["pane"], "--source", "visible")
        if "Do you trust the files in this folder?" in screen:
            Session(folder).keys("enter")
            time.sleep(4)
            print(json.dumps(state))
            return
    sys.exit("Copilot did not ask to trust the folder within 30 s: read the pane")


def cmd_prompt(args: argparse.Namespace) -> None:
    """Type a prompt; refused while a request is open, as enter would answer it."""
    session = Session(args.folder)
    if session.pending():
        sys.exit("a request is waiting: run step, then allow or refuse it first")
    session.type(args.text)


def command_of(data: dict[str, object]) -> str:
    """The shell command a request would run; empty for anything else."""
    request = data.get("permissionRequest")
    if "requestId" in data:
        assert isinstance(request, dict)
    return (
        str(request.get("fullCommandText") or "") if isinstance(request, dict) else ""
    )


def describe(data: dict[str, object]) -> str:
    """A request's command, or its full details when it has none."""
    shown = data.get("permissionRequest") or data.get("arguments")
    return command_of(data) or json.dumps(shown, indent=1)[:2000]


def cmd_step(args: argparse.Namespace) -> None:
    """Approve routine commands until something needs a decision."""
    session = Session(args.folder)
    end = time.monotonic() + STEP_SECONDS
    awaiting: set[str] = set()
    while time.monotonic() < end:
        time.sleep(1.5)
        waiting = session.pending()
        if not waiting:
            events = session.events()
            errors = [d for t, d in events if t == "session.error"]
            if errors:
                sys.exit(f"ERROR {json.dumps(errors[-1])}")
            kinds = [t for t, _ in events if t.startswith(("assistant.turn", "tool."))]
            if kinds and kinds[-1] == "assistant.turn_end":
                time.sleep(4)
                if len(session.events()) == len(events):
                    print("TURN ENDED")
                    return
            continue
        work = args.folder.resolve() / "work"
        if not all(is_routine(command_of(data), work) for _, data in waiting):
            for kind, data in waiting:
                print("QUESTION" if kind == "question" else "DECIDE", describe(data))
            if len(waiting) > 1:
                print("SEVERAL OPEN: read the pane to see which one is on screen")
            return
        ids = {str(data["requestId"]) for _, data in waiting}
        if awaiting and awaiting <= ids:
            continue
        awaiting = ids
        session.keys("enter")
        print("approved one of:" if len(waiting) > 1 else "approved:")
        for _, data in waiting:
            print(" ", command_of(data))
    print("STILL RUNNING: run step again")


def cmd_allow(args: argparse.Namespace) -> None:
    """Accept the open request's highlighted answer; say what it was."""
    session = Session(args.folder)
    waiting = session.pending()
    if not waiting:
        sys.exit("nothing is waiting")
    session.keys("enter")
    for _ in range(10):
        time.sleep(0.5)
        still = session.pending()
        for kind, data in waiting:
            if (kind, data) not in still:
                print("allowed:", describe(data))
                return
    print("nothing closed yet: a question may have more fields; read the pane")


def cmd_refuse(args: argparse.Namespace) -> None:
    """Close the open request or question and tell Copilot what to do instead."""
    session = Session(args.folder)
    if not session.pending():
        sys.exit("nothing is waiting")
    session.keys("esc")
    time.sleep(2)
    cmd_prompt(args)


def cmd_report(args: argparse.Namespace) -> None:
    """Print every command that ran, its result, the last message and the cost."""
    names: dict[object, str] = {}
    credits, last = 0.0, ""
    for kind, data in Session(args.folder).events():
        if kind == "tool.execution_start":
            names[data["toolCallId"]] = json.dumps(data.get("arguments"))
        elif kind == "tool.execution_complete":
            result = data.get("result") or data.get("error")
            print("RAN", names.get(data["toolCallId"]))
            print("  =>", json.dumps(result)[: args.width])
        elif kind == "assistant.message" and data.get("content"):
            last = str(data["content"])
        elif kind == "session.usage_record":
            credits += data["usage"]["copilotUsage"]["totalNanoAiu"] / 1e9  # type: ignore[index]
    print(f"LAST MESSAGE {last}\nCREDITS {credits:.2f}")


def cmd_stop(args: argparse.Namespace) -> None:
    """Close the tab this run opened, check Copilot is gone, remove the folder."""
    folder = args.folder.resolve()
    if (folder / "state.json").is_file():
        state = Session(folder).state
        subprocess.run(["herdr", "tab", "close", state["tab"]], capture_output=True)
        time.sleep(3)
        left = subprocess.run(["pgrep", "-f", state["sid"]], capture_output=True)
        if left.returncode != 1:
            sys.exit(f"still running: {left.stdout.decode().split()}; folder kept")
    if not folder.name.startswith("verify-app-"):
        sys.exit(f"not a folder made by repo: {folder}")
    shutil.rmtree(folder)
    print("stopped and removed")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    repo = commands.add_parser("repo", help=cmd_repo.__doc__)
    repo.add_argument("--marker", help="text of .guard-rails.json")
    repo.add_argument(
        "--marker-in", choices=("committed", "ignored"), default="committed"
    )
    repo.add_argument(
        "--file", action="append", default=[], help="fake file to stage too"
    )
    repo.set_defaults(func=cmd_repo)
    start = commands.add_parser("start", help=cmd_start.__doc__)
    start.add_argument("folder", type=Path)
    start.add_argument("--code", type=Path, required=True, help="worktree to test")
    start.add_argument("--model", default=MODEL)
    start.set_defaults(func=cmd_start)
    prompt = commands.add_parser("prompt", help=cmd_prompt.__doc__)
    prompt.add_argument("folder", type=Path)
    prompt.add_argument("text")
    prompt.set_defaults(func=cmd_prompt)
    for name, func in (("step", cmd_step), ("allow", cmd_allow), ("stop", cmd_stop)):
        sub = commands.add_parser(name, help=func.__doc__)
        sub.add_argument("folder", type=Path)
        sub.set_defaults(func=func)
    refuse = commands.add_parser("refuse", help=cmd_refuse.__doc__)
    refuse.add_argument("folder", type=Path)
    refuse.add_argument("text")
    refuse.set_defaults(func=cmd_refuse)
    report = commands.add_parser("report", help=cmd_report.__doc__)
    report.add_argument("folder", type=Path)
    report.add_argument("--width", type=int, default=400)
    report.set_defaults(func=cmd_report)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
