#!/usr/bin/env python3
"""Tests for the allowlisted Copilot Python launcher."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "agent-scripts"))

import copilot_work_python


def test_runs_an_allowlisted_script_and_returns_its_exit_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], bool]] = []

    def run(
        command: list[str], *, check: bool, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append((command, check))
        return subprocess.CompletedProcess(command, 7)

    monkeypatch.setattr(copilot_work_python.subprocess, "run", run)

    assert (
        copilot_work_python.main(["work_tracker.py", "show", "example-item"]) == 7
    )
    assert calls == [
        (
            [
                sys.executable,
                str(copilot_work_python.SCRIPTS_DIR / "work_tracker.py"),
                "show",
                "example-item",
            ],
            False,
        )
    ]


def test_refuses_a_script_outside_the_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        copilot_work_python.subprocess,
        "run",
        lambda command, *, check: calls.append(command),
    )

    with pytest.raises(SystemExit) as exc_info:
        copilot_work_python.main(["unapproved.py"])

    assert exc_info.value.code == 2
    assert calls == []


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["work_tracker.py", "run", "atk-x", "--", "id"], "work_tracker.py run"),
        (
            ["work_tracker.py", "--", "run", "atk-x", "--", "id"],
            "work_tracker.py run",
        ),
        (
            ["work_tracker.py", "--", "--", "run", "atk-x", "--", "id"],
            "work_tracker.py run",
        ),
        (
            ["--work-tracker-agent", "work_tracker.py", "run", "atk-x", "--", "id"],
            "work_tracker.py run",
        ),
        (
            ["foreman_land.py", "land", "atk-x", "--sha", "abc"],
            "foreman_land.py land",
        ),
        (
            ["foreman_land.py", "--", "land", "atk-x", "--sha", "abc"],
            "foreman_land.py land",
        ),
        (
            [
                "foreman_land.py",
                "mutants",
                "--worktree",
                ".",
                "--tests",
                "t.py",
                "--mutant",
                "m.py",
                "X = 1",
                "X = 2",
            ],
            "foreman_land.py mutants",
        ),
        (
            [
                "foreman_land.py",
                "--",
                "mutants",
                "--worktree",
                ".",
                "--tests",
                "t.py",
                "--mutant",
                "m.py",
                "X = 1",
                "X = 2",
            ],
            "foreman_land.py mutants",
        ),
        (
            ["foreman_land.py", "checks", "--worktree", "."],
            "foreman_land.py checks",
        ),
        (
            ["work_tracker.py", "worktree", "atk-x"],
            "work_tracker.py worktree",
        ),
        (
            ["work_tracker.py", "--", "worktree", "atk-x"],
            "work_tracker.py worktree",
        ),
    ],
)
def test_refuses_arbitrary_command_subcommands(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    expected: str,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        copilot_work_python.subprocess,
        "run",
        lambda command, *, check, env=None: calls.append(command),
    )

    with pytest.raises(SystemExit) as exc_info:
        copilot_work_python.main(argv)

    assert exc_info.value.code == 2
    assert expected in capsys.readouterr().err
    assert calls == []


def test_forwards_separator_and_child_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def run(
        command: list[str], *, check: bool, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(copilot_work_python.subprocess, "run", run)

    assert copilot_work_python.main(["work_tracker.py", "--", "-x"]) == 0
    assert calls == [
        [
            sys.executable,
            str(copilot_work_python.SCRIPTS_DIR / "work_tracker.py"),
            "--",
            "-x",
        ]
    ]


def test_work_tracker_agent_mode_sets_child_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, str] | None] = []

    def run(
        command: list[str], *, check: bool, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append(env)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(copilot_work_python.subprocess, "run", run)

    assert (
        copilot_work_python.main(
            ["--work-tracker-agent", "work_tracker.py", "render"]
        )
        == 0
    )
    assert calls[0] is not None
    assert calls[0]["WORK_TRACKER_AGENT"] == "1"


def test_tracker_agent_mode_is_rejected_for_other_scripts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        copilot_work_python.subprocess,
        "run",
        lambda command, *, check: calls.append(command),
    )

    with pytest.raises(SystemExit) as exc_info:
        copilot_work_python.main(["--work-tracker-agent", "standup.py"])

    assert exc_info.value.code == 2
    assert calls == []


def test_regular_mode_does_not_inject_worker_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, str] | None] = []

    def run(
        command: list[str], *, check: bool, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append(env)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(copilot_work_python.subprocess, "run", run)

    assert copilot_work_python.main(["standup.py", "fetch"]) == 0
    assert calls == [None]


def test_maps_child_signal_exit_to_shell_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(
        command: list[str], *, check: bool, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(command, -15)

    monkeypatch.setattr(copilot_work_python.subprocess, "run", run)

    assert copilot_work_python.main(["work_tracker.py"]) == 143


def test_allowlist_matches_copilot_skills_exactly() -> None:
    scripts: set[str] = set()
    script_dirs = ("~/.agent-toolkit/scripts/", "{{TOOLKIT_SCRIPTS}}/")
    direct_python_call = re.compile(
        r"\bpython3\s+(?:"
        + "|".join(re.escape(directory) for directory in script_dirs)
        + r")([A-Za-z0-9_-]+\.py)(?:\s+([A-Za-z0-9_-]+))?\b"
    )
    refused = set(copilot_work_python.REFUSED_SUBCOMMANDS)
    for skill in (REPO_ROOT / "copilot" / "skills").rglob("SKILL.md"):
        text = skill.read_text(encoding="utf-8")
        for tracker_mode, script in re.findall(
            r"\bcopilot-work-python\s+(?:(--work-tracker-agent)\s+)?"
            r"([^\s`]+\.py)\b",
            text,
        ):
            scripts.add(script)
            assert not tracker_mode or script == "work_tracker.py", skill
        for script, sub in direct_python_call.findall(text):
            assert (script, sub) in refused, (skill, script, sub)

    assert scripts == copilot_work_python.ALLOWED_SCRIPTS
    assert all(
        (copilot_work_python.SCRIPTS_DIR / script).is_file() for script in scripts
    )


def test_refuses_an_allowlisted_symlink_that_escapes_the_script_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    outside_script = tmp_path / "work_tracker.py"
    outside_script.write_text("print('outside')\n")
    (scripts_dir / "work_tracker.py").symlink_to(outside_script)
    calls: list[list[str]] = []
    monkeypatch.setattr(copilot_work_python, "SCRIPTS_DIR", scripts_dir)
    monkeypatch.setattr(
        copilot_work_python.subprocess,
        "run",
        lambda command, *, check: calls.append(command),
    )

    with pytest.raises(SystemExit) as exc_info:
        copilot_work_python.main(["work_tracker.py"])

    assert exc_info.value.code == 2
    assert calls == []


def test_refuses_an_allowlisted_symlink_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    loop = scripts_dir / "work_tracker.py"
    loop.symlink_to(loop)
    calls: list[list[str]] = []
    monkeypatch.setattr(copilot_work_python, "SCRIPTS_DIR", scripts_dir)
    monkeypatch.setattr(
        copilot_work_python.subprocess,
        "run",
        lambda command, *, check, env=None: calls.append(command),
    )

    with pytest.raises(SystemExit) as exc_info:
        copilot_work_python.main(["work_tracker.py"])

    assert exc_info.value.code == 2
    assert calls == []
