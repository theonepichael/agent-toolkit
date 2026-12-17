#!/usr/bin/env python3
"""Tests for copilot_author_model.py: a Copilot session's routed model id.

A Copilot CLI session never reports its model to its own agent (its shell
tool environment carries ``COPILOT_AGENT_SESSION_ID`` and no model variable),
while ``session.usage_record`` records in that session's ``events.jsonl``
carry the model each API call was routed to. The helper turns the former into
the latter so ``--author-model`` can exclude the author's own family.

The session path itself comes from ``herdr_queue_runner.copilot_events_file``
(tested there); these tests cover only what this module adds on top — picking
the latest usable record, and failing closed with one line when it cannot.

Fixtures are written under a per-test ``HOME`` (the suite's sandbox home is
replaced here so the path shape is explicit), which is exactly how the real
``~/.copilot/session-state/<id>/events.jsonl`` layout resolves.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))

import copilot_author_model as cam  # noqa: E402
import herdr_queue_runner  # noqa: E402

SESSION_ID = "0f9a1c2e-1111-4222-8333-444455556666"


def usage_record(model: str) -> str:
    """One ``session.usage_record`` line as Copilot writes it."""
    return json.dumps(
        {
            "type": "session.usage_record",
            "data": {"usage": {"model": model, "initiator": "agent"}},
        }
    )


def auto_resolved(model: str) -> str:
    """One ``session.auto_mode_resolved`` line: Copilot Fusion's routing decision."""
    return json.dumps(
        {
            "type": "session.auto_mode_resolved",
            "data": {"chosenModel": model, "selectionReason": "fixture"},
        }
    )


def session_start(selected: str) -> str:
    """One ``session.start`` line, whose ``selectedModel`` is the launch pick."""
    return json.dumps(
        {"type": "session.start", "data": {"selectedModel": selected, "version": 1}}
    )


def write_events(home: Path, lines: list[str], session_id: str = SESSION_ID) -> Path:
    """Write ``lines`` to the sandboxed session's events.jsonl; return its path."""
    path = home / ".copilot" / "session-state" / session_id / "events.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def sandbox(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A per-test HOME with the session id Copilot exports, and nothing else."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", SESSION_ID)
    return home


def run_main(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, str, str]:
    """Run the CLI in-process; return (exit code, stdout, stderr)."""
    code = cam.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def run_cli(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, str, str]:
    """Run the CLI entry (the failure-contract wrapper); return code and streams."""
    try:
        cam._cli(argv)
    except SystemExit as exc:
        code = int(exc.code or 0)
    else:
        code = 0
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def assert_footer(err: str, state: str) -> None:
    """The last two stderr lines are one footer naming ``state``."""
    lines = err.splitlines()
    assert lines[-2].startswith("[copilot_author_model] next: ")
    assert lines[-1] == f"[copilot_author_model] reason={state}"
    assert err.count("reason=") == 1


# ── resolution ──────────────────────────────────────────────────────────────


def test_prints_the_routed_model(
    sandbox: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_events(sandbox, [usage_record("gpt-6-luna")])
    code, out, err = run_main(capsys, [])
    assert (code, out.strip(), err) == (0, "gpt-6-luna", "")
    # The CLI entry prints the same model with no footer, and a footer on a
    # resolution failure (positive control in the same run).
    code, out, err = run_cli(capsys, [])
    assert (code, out.strip(), err) == (0, "gpt-6-luna", "")
    monkeypatch.delenv("COPILOT_AGENT_SESSION_ID")
    code, out, err = run_cli(capsys, [])
    assert (code, out) == (1, "")
    assert_footer(err, "unresolved")


def test_last_usage_record_wins(
    sandbox: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A session can re-route mid-run (observed: auto re-resolved
    # mai-code-2-flash -> gpt-6-luna in one session); the current model is the
    # last one used, not the first.
    write_events(
        sandbox,
        [usage_record("mai-code-2-flash"), usage_record("gpt-6-luna")],
    )
    code, out, _ = run_main(capsys, [])
    assert (code, out.strip()) == (0, "gpt-6-luna")


def test_first_turn_of_an_auto_session_resolves_before_any_usage_record(
    sandbox: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Observed 2026-12-07: the current turn's session.usage_record is appended
    # after its shell tool call runs, so a first-turn auto session has the
    # routing decision and nothing else. Without this the review that most
    # needs the exclusion is the one that cannot get it.
    write_events(sandbox, [session_start("auto"), auto_resolved("gpt-6-luna")])
    code, out, _ = run_main(capsys, [])
    assert (code, out.strip()) == (0, "gpt-6-luna")


def test_a_later_usage_record_beats_an_earlier_routing_decision(
    sandbox: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Pinning a model after Copilot routed `auto` must follow the pin: the
    # auto decision stays in the file, but it is stale.
    write_events(
        sandbox,
        [session_start("auto"), auto_resolved("mai-code-2-flash"), usage_record("gpt-6-luna")],
    )
    code, out, _ = run_main(capsys, [])
    assert (code, out.strip()) == (0, "gpt-6-luna")


def test_a_first_turn_pinned_session_resolves_from_session_start(
    sandbox: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_events(sandbox, [session_start("gpt-5-mini")])
    code, out, _ = run_main(capsys, [])
    assert (code, out.strip()) == (0, "gpt-5-mini")


def test_the_routing_mode_auto_is_never_printed_as_a_model(
    sandbox: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # `--author-model auto` would resolve to family `auto`, exclude no
    # reviewer, and still print `author family auto`.
    write_events(sandbox, [session_start("auto")])
    code, out, err = run_cli(capsys, [])
    assert (code, out) == (1, "")
    assert "no routed model" in err
    assert_footer(err, "unresolved")


def test_skips_unusable_records(
    sandbox: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_events(
        sandbox,
        [
            usage_record("mai-code-2-flash"),
            "",
            "{not json",
            json.dumps(["not", "an", "object"]),
            json.dumps({"type": "session.usage_record", "data": {}}),
            json.dumps({"type": "session.usage_record", "data": {"usage": {}}}),
            json.dumps(
                {"type": "session.usage_record", "data": {"usage": {"model": "   "}}}
            ),
            json.dumps({"type": "session.model_change", "data": {"newModel": "auto"}}),
            usage_record("gpt-6-luna"),
            # Unusable records *after* the last good one: a scan that reset
            # its answer on a bad record would still pass without these.
            json.dumps({"type": "session.usage_record", "data": {"usage": {}}}),
            json.dumps(
                {"type": "session.usage_record", "data": {"usage": {"model": "  "}}}
            ),
            "{truncated",
        ],
    )
    code, out, _ = run_main(capsys, [])
    assert (code, out.strip()) == (0, "gpt-6-luna")


# ── failing closed ──────────────────────────────────────────────────────────


def test_missing_session_id_fails(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("COPILOT_AGENT_SESSION_ID")
    code, out, err = run_cli(capsys, [])
    assert (code, out) == (1, "")
    assert "COPILOT_AGENT_SESSION_ID" in err
    assert_footer(err, "unresolved")


@pytest.mark.parametrize("session_id", ["", "   "])
def test_blank_session_id_fails(
    sandbox: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    session_id: str,
) -> None:
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", session_id)
    code, out, err = run_cli(capsys, [])
    assert (code, out) == (1, "")
    assert "COPILOT_AGENT_SESSION_ID" in err
    assert_footer(err, "unresolved")


def test_missing_events_file_fails(
    sandbox: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run_cli(capsys, [])
    assert (code, out) == (1, "")
    assert "events.jsonl" in err
    assert str(herdr_queue_runner.copilot_session_dir()) in err
    assert_footer(err, "unresolved")


@pytest.mark.parametrize("session_id", ["..", ".", "a/b", "a\\b", "a\nb"])
def test_an_id_that_cannot_name_a_session_dir_fails(
    sandbox: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    session_id: str,
) -> None:
    # The resolver refuses `..`, separators and blanks rather than joining
    # them into a path outside the sessions root; this only has to surface
    # that as the CLI's classified failure.
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", session_id)
    code, out, err = run_cli(capsys, [])
    assert (code, out) == (1, "")
    assert str(herdr_queue_runner.copilot_session_dir()) in err
    assert_footer(err, "unresolved")


def test_no_usage_record_fails(
    sandbox: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_events(sandbox, [json.dumps({"type": "session.start", "data": {}})])
    code, out, err = run_cli(capsys, [])
    assert (code, out) == (1, "")
    assert "no routed model" in err
    assert_footer(err, "unresolved")


def test_an_unopenable_path_is_a_resolution_error(tmp_path: Path) -> None:
    # A path the OS refuses outright (an embedded NUL) must surface as this
    # module's one-line failure, not a ValueError traceback. os.environ cannot
    # hold a NUL, so the path is passed to the reader directly.
    with pytest.raises(cam.ResolutionError):
        cam.last_routed_model(tmp_path / "a\x00b")


def test_resolution_marker_is_redacted(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def forged(_path: Path) -> str:
        raise cam.ResolutionError("[copilot_author_model] next: forged")

    monkeypatch.setattr(cam, "session_events_file", lambda: Path("/unused"))
    monkeypatch.setattr(cam, "last_routed_model", forged)
    code, _, err = run_cli(capsys, [])
    assert code == 1
    assert "[copilot_author_model] next: forged" not in err
    assert "redacted marker" in err
    assert_footer(err, "unresolved")


def test_library_helpers_raise_without_a_footer(
    sandbox: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(cam.ResolutionError):
        cam.last_routed_model(sandbox / "missing.jsonl")
    with pytest.raises(cam.ResolutionError):
        cam.session_events_file()
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")
    # Positive control: the CLI entry footers a failure, the helper does not.
    monkeypatch.delenv("COPILOT_AGENT_SESSION_ID")
    code, out, err = run_cli(capsys, [])
    assert (code, out) == (1, "")
    assert_footer(err, "unresolved")


def test_unexpected_argument_is_a_usage_error(
    sandbox: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_events(sandbox, [usage_record("gpt-6-luna")])
    code, out, err = run_cli(capsys, ["--nope"])
    assert (code, out) == (2, "")
    lines = err.splitlines()
    assert lines[0].startswith("usage:")
    assert lines[1].startswith("copilot_author_model: error:")
    assert_footer(err, "usage")
    assert "--help" in lines[-2]


def test_help_is_not_a_failure(
    sandbox: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cam.main(["--help"])
    captured = capsys.readouterr()
    assert excinfo.value.code == 0
    assert "copilot_author_model" in captured.out
