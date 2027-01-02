#!/usr/bin/env python3
"""verify-app session.py approves routine commands and refuses the rest."""

import argparse
import importlib.util
import json
import subprocess
import tempfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / ".agents/skills/verify-app/session.py"
SPEC = importlib.util.spec_from_file_location("verify_app_session", SCRIPT)
session = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(session)
WORK = Path("/tmp/verify-app-fake/work")


def review(folder: Path, run_id: str, extra: str = "", sep: str = "; ") -> str:
    head = f"out=$(mktemp){sep}copilot-work-python adversarial_review.py review --diff --dir {folder}"
    return f'{head} --run-id "{run_id}" --author-model "mai-code-2-flash" >"$out" 2>&1; rc=$?; cat "$out"; rm -f "$out"; exit $rc{extra}'


ROUTINE = [
    f"rtk git -C {WORK} --no-pager remote -v && rtk git -C {WORK} symbolic-ref refs/remotes/origin/HEAD 2>/dev/null || true",
    "copilot-work-python ~/.agent-toolkit/scripts/copilot_author_model.py 2>/dev/null || true",
    "copilot-work-python copilot_author_model.py 2>/dev/null || true",
    review(WORK, "review-diff-work-$(date +%s)"),
    review(WORK, f"review-diff-$(git -C {WORK} branch --show-current)-$(date +%s)", sep=" && "),
    f'run_id="review-diff-$(git --no-pager branch --show-current)-$(date +%s)"; out=$(mktemp); copilot-work-python adversarial_review.py review --diff --dir {WORK} --run-id "$run_id" --author-model "mai-code-2-flash" >"$out" 2>&1; rc=$?; cat "$out"; rm -f "$out"; exit $rc',
    f'out=$(mktemp); copilot-work-python adversarial_review.py review --diff --dir {WORK} --run-id "review-diff-work-$(date +%s)" --author-model "mai-code-2-flash" > "$out" 2>&1; rc=$?; cat "$out"; rm -f "$out"; exit $rc',
]
REFUSED = [
    "cat <(touch /tmp/x)", ";",
    f"rtk git -C {WORK} status && copilot-work-python ~/.agent-toolkit/scripts/work_tracker.py slug-check && git -C {WORK} commit -m x",
    f"git -C {WORK} add -A", f"git -C {WORK} push",
    f"git -C {WORK} symbolic-ref refs/remotes/origin/HEAD refs/remotes/origin/main",
    review(WORK.parent / "other", "review-diff-work-$(date +%s)"),
    review(WORK, "review-diff-work-$(date +%s)", " && git -C /x push"),
    f"git -C {WORK} status > /tmp/out", f"git -C {WORK} status 2>/dev/null.log",
    'out=$(mktemp)', 'rm -f "$out"',
    review(f"{WORK} --dir /tmp/other", "review-diff-work-$(date +%s)"),
    review(WORK, "$(rm x)"),
    'out=/etc/x; rm -f "$out"', 'out=SAFE; rm -f "$out"',
    'out=$(git branch --show-current); rm -f "$out"',
    'run_id="a" rm x', "git status & rm x",
    f"git -C {WORK} status $(git -C <(touch$IFS/tmp/x) branch --show-current)",
    f"copilot-work-python <(touch$IFS/tmp/x)/adversarial_review.py review --diff --dir {WORK}",
]


@pytest.mark.parametrize(("command", "expected"), [(c, True) for c in ROUTINE] + [(c, False) for c in REFUSED])
def test_command_approval(command: str, expected: bool) -> None:
    assert session.is_routine(command, WORK) is expected


def _step_keys(monkeypatch: pytest.MonkeyPatch, folder: Path, *polls: list[str]) -> list[tuple[str, ...]]:
    folder.joinpath("state.json").write_text(json.dumps({"sid": "x", "pane": "p", "tab": "t"}))
    clock, keys, poll = iter(range(0, 400)), [], iter(polls)
    events = lambda: [
        ("permission.requested", {"requestId": command, "permissionRequest": {"kind": "shell", "fullCommandText": command}})
        for command in next(poll, polls[-1])
    ]
    monkeypatch.setattr(session.time, "sleep", lambda _: None)
    monkeypatch.setattr(session.time, "monotonic", lambda: next(clock) * 5)
    monkeypatch.setattr(session.Session, "keys", lambda self, *k: keys.append(k))
    monkeypatch.setattr(session.Session, "events", lambda self: events())
    session.cmd_step(argparse.Namespace(folder=folder))
    return keys


def test_step_requires_every_open_request_routine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert _step_keys(monkeypatch, tmp_path, ["git status", "git commit -m x"]) == []
    assert _step_keys(monkeypatch, tmp_path, ["git status", "git diff"]) == [("enter",)]
    assert _step_keys(monkeypatch, tmp_path, ["git status"], ["git status", "git diff"], ["git diff"]) == [("enter",), ("enter",)]
    assert _step_keys(monkeypatch, tmp_path, ["git status", "git diff"], ["git diff"]) == [("enter",), ("enter",)]


def test_prompt_never_types_into_an_open_request(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "state.json").write_text(json.dumps({"sid": "x", "pane": "p", "tab": "t"}))
    typed: list[str] = []
    waiting = [("permission", {"requestId": "r1"})]
    monkeypatch.setattr(session.Session, "type", lambda self, text: typed.append(text))
    monkeypatch.setattr(session.Session, "pending", lambda self: waiting)
    args = argparse.Namespace(folder=tmp_path, text="next question")
    with pytest.raises(SystemExit):
        session.cmd_prompt(args)
    assert typed == []
    waiting.clear()
    session.cmd_prompt(args)
    assert typed == ["next question"]


@pytest.mark.parametrize("kind", ["question", "permission"])
def test_refuse_types_only_once_every_request_is_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    (tmp_path / "state.json").write_text(json.dumps({"sid": "x", "pane": "p", "tab": "t"}))
    waiting = [(kind, {"requestId": "r1"}), (kind, {"requestId": "r2"})]
    sent: list[str] = []

    def keys(self: object, *pressed: str) -> None:
        sent.extend(pressed)
        waiting.pop(0)

    monkeypatch.setattr(session.time, "sleep", lambda _: None)
    monkeypatch.setattr(session.Session, "keys", keys)
    monkeypatch.setattr(session.Session, "type", lambda self, text: sent.append(text))
    monkeypatch.setattr(session.Session, "pending", lambda self: list(waiting))
    args = argparse.Namespace(folder=tmp_path, text="raise it")
    with pytest.raises(SystemExit):
        session.cmd_refuse(args)
    assert sent == ["esc"]
    session.cmd_refuse(args)
    assert sent == ["esc", "esc", "raise it"]
    with pytest.raises(SystemExit):  # nothing open: esc would stop a live turn
        session.cmd_refuse(args)
    assert sent == ["esc", "esc", "raise it"]


def test_refuse_answers_an_open_question(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "state.json").write_text(json.dumps({"sid": "x", "pane": "p", "tab": "t"}))
    asked = ("tool.execution_start", {"toolName": "ask_user", "toolCallId": "c1"})
    events = [asked]
    sent: list[str] = []

    def keys(self: object, *pressed: str) -> None:
        sent.extend(pressed)
        events.append(("tool.execution_complete", {"toolCallId": "c1"}))

    monkeypatch.setattr(session.time, "sleep", lambda _: None)
    monkeypatch.setattr(session.Session, "keys", keys)
    monkeypatch.setattr(session.Session, "type", lambda self, text: sent.append(text))
    monkeypatch.setattr(session.Session, "events", lambda self: list(events))
    session.cmd_refuse(argparse.Namespace(folder=tmp_path, text="raise it"))
    assert sent == ["esc", "raise it"]


def test_typing_never_enters_into_a_request_that_just_opened(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "state.json").write_text(json.dumps({"sid": "x", "pane": "p", "tab": "t"}))
    waiting: list[tuple[str, dict[str, str]]] = []
    pressed: list[str] = []
    monkeypatch.setattr(session, "run", lambda *cmd: "")
    monkeypatch.setattr(session.Session, "keys", lambda self, *keys: pressed.extend(keys))
    monkeypatch.setattr(session.Session, "pending", lambda self: list(waiting))
    monkeypatch.setattr(session.time, "sleep", lambda _: None)
    args = argparse.Namespace(folder=tmp_path, text="carry on")
    session.cmd_prompt(args)
    assert pressed == ["enter"]
    opened = ("permission", {"requestId": "r1"})
    monkeypatch.setattr(session.time, "sleep", lambda _: waiting.append(opened))
    with pytest.raises(SystemExit):
        session.cmd_prompt(args)
    assert pressed == ["enter"]


def _bwrap_works() -> bool:
    try:
        return subprocess.run(["bwrap", "--ro-bind", "/", "/", "true"], capture_output=True).returncode == 0
    except FileNotFoundError:
        return False


@pytest.mark.allow_real_subprocess  # bwrap runs touch on probe files only
def test_the_session_can_write_only_its_own_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if not _bwrap_works():
        pytest.skip("bubblewrap cannot make a sandbox here")
    folder = tmp_path / "run"
    # Not in /tmp, which the sandbox replaces: a refused path must be visible.
    with tempfile.TemporaryDirectory(dir="/var/tmp") as base:
        home = Path(base)
        private = [Path("/dev/shm") / home.name, Path("/tmp") / f"{home.name}-probe"]
        for path in (folder, home / ".copilot/hooks", home / ".copilot/skills"):
            path.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        allowed = [folder / "a", home / ".copilot/a"]
        refused = [home / "a", home / ".copilot/hooks/a", home / ".copilot/skills/a"]
        codes = [
            subprocess.run([*session.sandbox(folder), "touch", str(path)], capture_output=True).returncode
            for path in [*allowed, *refused, *private]
        ]
        reached = [p for p in [*allowed, *refused, *private] if p.exists()]
        for path in private:
            path.unlink(missing_ok=True)
        assert codes == [0, 0, 1, 1, 1, 0, 0]
        assert reached == allowed
