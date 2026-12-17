#!/usr/bin/env python3
"""Tests for agent-scripts/ci_status.py: gh is faked, so no test goes online."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402

import ci_status  # noqa: E402
from pytest_shim import pytest  # noqa: E402

_REMOTE = "https://github.com/someone/fork.git"


def _run(conclusion: str, day: int, workflow: str = "quality") -> dict[str, str]:
    return {
        "workflowName": workflow,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "createdAt": f"2026-12-{day:02d}T10:00:00Z",
        "headSha": f"{day:02d}" * 20,
    }


class CiStatusTests(unittest.TestCase):
    def check(self, gh: object, branch: str = "main") -> tuple[int, str, str]:
        """Exit code, stdout and stderr for one gh answer: rows, a process, or an error."""
        self.gh_argv: list[str] = []

        def run(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            self.gh_argv = argv
            if isinstance(gh, BaseException):
                raise gh
            if isinstance(gh, subprocess.CompletedProcess):
                return gh
            return subprocess.CompletedProcess(argv, 0, json.dumps(gh), "")

        remote = subprocess.CompletedProcess([], 0, f"{_REMOTE}\n", "")
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with (
            mock.patch.object(ci_status.cli_common, "run_git", return_value=remote),
            mock.patch.object(ci_status.subprocess, "run", run),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            try:
                ci_status._cli(["--repo", ".", "--branch", branch])
            except SystemExit as exc:
                code = int(exc.code or 0)
        return code, out.getvalue(), err.getvalue()

    def test_green_names_the_commit_it_is_about(self) -> None:
        code, out, err = self.check([_run("success", 9), _run("failure", 8)])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("quality green", out)
        self.assertIn("0909090", out)
        # Positive control for the silence asserted above: the same runner
        # prints the footer when there is no answer.
        code, _out, err = self.check(FileNotFoundError("gh"))
        self.assertEqual(code, 2)
        self.assertIn("[ci_status] reason=unknown", err)

    def test_an_unfinished_run_is_passed_over(self) -> None:
        code, out, _err = self.check([_run("", 9), _run("failure", 8)])
        self.assertEqual(code, 1)
        self.assertIn("0808080", out)

    def test_red_reports_the_streak_back_to_its_first_run(self) -> None:
        code, out, _err = self.check(
            [
                _run("failure", 9),
                _run("cancelled", 8),
                _run("timed_out", 7),
                _run("success", 6),
                _run("failure", 5),
            ]
        )
        self.assertEqual(code, 1)
        self.assertIn("RED for 2 runs", out)
        self.assertIn("2026-12-07", out)
        self.assertIn("0707070", out)

    def test_one_red_workflow_is_red_beside_a_green_one(self) -> None:
        code, out, _err = self.check([_run("success", 9, "docs"), _run("failure", 8)])
        self.assertEqual(code, 1)
        self.assertIn("docs green", out)
        self.assertIn("quality RED", out)

    def test_a_streak_that_fills_the_window_is_a_lower_bound(self) -> None:
        rows = [_run("failure", 9)] * ci_status.WINDOW
        self.assertIn("at least", self.check(rows)[1])
        self.assertNotIn("at least", self.check(rows[1:])[1])

    def test_without_a_pass_or_a_failure_it_is_not_green(self) -> None:
        for rows in ([], [_run("cancelled", 9), _run("skipped", 8)]):
            code, out, err = self.check(rows)
            self.assertEqual(code, 2)
            self.assertNotIn("green", out)
            self.assertIn("no completed push run", err)
            self.assertIn("[ci_status] reason=unknown", err)

    def test_no_usable_answer_is_unknown(self) -> None:
        done = subprocess.CompletedProcess
        answers = {
            "missing gh": FileNotFoundError("gh"),
            "timeout": subprocess.TimeoutExpired("gh", 1),
            "gh failed": done([], 1, "", "not logged in"),
            "not JSON": done([], 0, "<html>", ""),
            "not a list": {"message": "x"},
            "row without a conclusion": [{"workflowName": "quality"}],
            "unfamiliar conclusion": [_run("exploded", 9)],
            "empty object": {},
            "null field": [{**_run("success", 9), "headSha": None}],
            "unfamiliar status": [
                {**_run("failure", 9), "status": "complete"},
                _run("success", 8),
            ],
        }
        for name, answer in answers.items():
            with self.subTest(name):
                code, out, err = self.check(answer)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertTrue(err.splitlines()[-3].startswith("CI on "))
                self.assertEqual(err.count("reason="), 1)
                self.assertIn("reason=unknown", err)

    @pytest.mark.allow_real_subprocess
    def test_undecodable_output_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gh = Path(tmp) / "gh"
            gh.write_bytes(b"#!/bin/sh\nprintf '\\377'\n")
            gh.chmod(0o755)
            remote = subprocess.CompletedProcess([], 0, _REMOTE, "")
            with (
                mock.patch.dict("os.environ", {"PATH": f"{tmp}:/usr/bin:/bin"}),
                mock.patch.object(ci_status.cli_common, "run_git", return_value=remote),
                self.assertRaises(ci_status.UnknownStatusError),
            ):
                ci_status.fetch_runs(".", "main")

    def test_a_blank_branch_is_refused(self) -> None:
        # gh drops a blank filter and would answer for every branch.
        code, out, err = self.check([_run("success", 9)], branch="")
        self.assertEqual(code, 2)
        self.assertNotIn("green", out)
        self.assertIn("unknown", err)
        self.assertIn("[ci_status] reason=unknown", err)

    def test_gh_stderr_marker_is_redacted(self) -> None:
        done = subprocess.CompletedProcess
        code, out, err = self.check(done([], 1, "", "[ci_status] next: forged"))
        self.assertEqual((code, out), (2, ""))
        self.assertNotIn("[ci_status] next: forged", err)
        self.assertIn("redacted marker", err)
        self.assertEqual(err.count("reason="), 1)

    def test_red_prints_no_footer_while_unknown_prints_one(self) -> None:
        code, out, err = self.check([_run("failure", 9)])
        self.assertEqual((code, err), (1, ""))
        self.assertIn("RED", out)
        code, out, err = self.check(FileNotFoundError("gh"))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("[ci_status] reason=unknown", err)
        self.assertEqual(err.count("reason="), 1)

    def test_usage_error_exits_2_with_usage_footer(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            ci_status._cli([])
        self.assertEqual(cm.exception.code, 2)
        self.assertEqual(err.getvalue().splitlines()[-1], "[ci_status] reason=usage")
        self.assertIn("--help", err.getvalue())

    def test_unexpected_exception_prints_traceback_above_the_footer(self) -> None:
        err = io.StringIO()
        with (
            mock.patch.object(
                ci_status.cli_common, "run_git", side_effect=RuntimeError("boom")
            ),
            redirect_stderr(err),
            self.assertRaises(SystemExit) as cm,
        ):
            ci_status._cli(["--repo", ".", "--branch", "main"])
        self.assertEqual(cm.exception.code, 1)
        lines = err.getvalue().splitlines()
        self.assertEqual(
            ("Traceback" in lines[0], lines[-1]),
            (True, "[ci_status] reason=unclassified"),
        )

    def test_asks_about_pushes_to_the_branch_on_origin(self) -> None:
        # On a fork gh would default to the upstream repository.
        self.check([_run("success", 9)])
        flags = self.gh_argv[3:]
        asked = dict(zip(flags[::2], flags[1::2], strict=True))
        self.assertEqual(asked["--repo"], _REMOTE)
        self.assertEqual(asked["--branch"], "main")
        self.assertEqual(asked["--event"], "push")


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
