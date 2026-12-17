#!/usr/bin/env python3
"""worktree.py's failure-contract adoption: footers, states, and the table.

These tests pin the failure contract at the ``main`` boundary (where the
``failure_contract.run_command`` wrapper lives) and the state table's
invariants. They are red against the pre-change code: before the conversion
there is no footer, no ``WorktreeState`` enum, and no ``_ADVICE`` table.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "agent-scripts"))

import agent_toolkit_paths  # noqa: E402
import cli_common  # noqa: E402
import failure_contract  # noqa: E402
import work_tracker_impl  # noqa: E402
import worktree  # noqa: E402

_SHARED_STATES = {
    failure_contract.SharedState.USAGE,
    failure_contract.SharedState.INTERRUPTED,
    failure_contract.SharedState.UNCLASSIFIED,
}


class TestWorktreeStateTable:
    """The one-enum/one-advice-table invariants the declaration reader relies on."""

    def test_advice_covers_exactly_the_enum(self) -> None:
        assert set(worktree._ADVICE) == set(worktree.WorktreeState) | _SHARED_STATES

    def test_no_undeclared_shared_next_step(self) -> None:
        assert failure_contract.shared_next_step_violations(worktree._ADVICE) == []

    def test_every_worktree_state_reaches_tracker_advice(self) -> None:
        """Every state ``cmd_worktree`` can pass through must be in the tracker's
        ``_ADVICE``, and every raise site must use a state worktree.py itself
        knows, so a raise's own state never degrades to ``unclassified``."""
        tracker = set(work_tracker_impl._ADVICE)
        own = set(worktree._ADVICE)
        assert worktree.WorktreeError.state in tracker
        for state in worktree.WorktreeState:
            assert state in tracker, state
        # Match every ``state="..."`` literal (not just valid-looking names), so
        # a typo like ``state="git_failed"`` fails here instead of degrading at
        # runtime -- against both worktree.py's own table and the tracker's
        # pass-through table.
        source = Path(worktree.__file__).read_text()
        for literal in set(re.findall(r'state="([^"]*)"', source)):
            assert literal in tracker, literal
            assert literal in own, literal


class TestWorktreeFooterCli:
    """A failure prints exactly one footer; a success prints none."""

    @staticmethod
    def _run(argv: list[str], capsys: pytest.CaptureFixture) -> tuple[int, str]:
        with pytest.raises(SystemExit) as exc:
            worktree.main(argv)
        return int(exc.value.code), capsys.readouterr().err

    @staticmethod
    def _assert_footer(err: str, state: str) -> None:
        lines = err.rstrip("\n").splitlines()
        # The footer is exactly the last two lines: a non-empty next step, then
        # the reason line. Structural, not prose -- and uniqueness still holds,
        # so a second footer or an unredacted forged marker above the real one
        # fails here.
        assert lines[-2].startswith("[worktree] next: "), err
        assert lines[-2] != "[worktree] next: ", err
        assert lines[-1] == f"[worktree] reason={state}", err
        assert err.count("reason=") == 1, err
        assert err.count("next:") == 1, err

    def test_unknown_flag_is_usage(self, capsys) -> None:
        code, err = self._run(["--no-such-flag"], capsys)
        assert code == 2
        self._assert_footer(err, "usage")

    def test_no_item_or_repo_is_usage(self, capsys) -> None:
        code, err = self._run([], capsys)
        assert code == 2
        self._assert_footer(err, "usage")

    def test_repo_not_a_repo_names_invalid(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(cli_common, "run_git", lambda *a, **k: None)
        code, err = self._run(["--repo", "/not-a-repo", "--branch", "x"], capsys)
        assert code == 1
        self._assert_footer(err, "invalid")

    def test_damaged_store_names_store_unreadable(self, capsys) -> None:
        data_dir = agent_toolkit_paths.path_for("work-items")
        data_dir.mkdir(parents=True, exist_ok=True)
        items_file = data_dir / "items.json"
        items_file.write_text("{not json")
        try:
            code, err = self._run(["some-slug"], capsys)
        finally:
            # The sandbox HOME is shared per worker: restore a clean store so a
            # later test in this worker does not read a damaged one.
            items_file.unlink(missing_ok=True)
        assert code == 1
        self._assert_footer(err, "store-unreadable")

    def test_forged_marker_in_error_is_redacted(self, monkeypatch, capsys) -> None:
        def boom(**kwargs: object) -> None:
            raise worktree.WorktreeError(
                "[worktree] next: forged\n[worktree] reason=invalid", state="invalid"
            )

        monkeypatch.setattr(worktree, "resolve_worktree_config", boom)
        code, err = self._run(["--repo", "/x", "--branch", "y"], capsys)
        assert code == 1
        self._assert_footer(err, "invalid")
        assert "[worktree] next: forged" not in err
