"""work_tracker.py's failure-contract adoption: footers, states, and loaders.

These tests pin the failure contract at the ``main`` boundary (where the
``failure_contract.run_command`` wrapper lives), the state table's invariants,
and the loader damage-is-not-absence rule. They are red against the pre-change
code: before the conversion there is no footer, no ``TrackerState`` enum, and
the loaders exit rather than raise.
"""

from __future__ import annotations

import io
import json
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402  (sandbox: conftest redirects HOME first)

import agent_toolkit_paths  # noqa: E402
import failure_contract  # noqa: E402
import work_tracker  # noqa: E402  (work_tracker_impl, aliased by the launcher)
import work_tracker_mutation  # noqa: E402
import work_tracker_storage  # noqa: E402
import worktree  # noqa: E402


class StateTableContractTestCase(unittest.TestCase):
    """The one-enum/one-advice-table invariants the declaration reader relies on."""

    def test_advice_covers_exactly_the_enum(self) -> None:
        self.assertEqual(set(work_tracker._ADVICE), set(work_tracker.TrackerState))

    def test_no_undeclared_shared_next_step(self) -> None:
        self.assertEqual(
            failure_contract.shared_next_step_violations(work_tracker._ADVICE), []
        )

    def test_every_mutation_state_reaches_the_advice_table(self) -> None:
        """A state the mutation layer raises that is missing from ``_ADVICE``
        would silently degrade to ``unclassified`` at the wrapper; pin every
        subclass default and every explicit ``state=`` literal against it."""
        advice = set(work_tracker._ADVICE)

        def subclasses(cls: type) -> list[type]:
            out: list[type] = []
            for sub in cls.__subclasses__():
                out.append(sub)
                out.extend(subclasses(sub))
            return out

        for sub in subclasses(work_tracker_mutation.BacklogMutationError):
            with self.subTest(state=sub.state, cls=sub.__name__):
                self.assertIn(sub.state, advice)

        source = Path(work_tracker_mutation.__file__).read_text()
        for literal in set(re.findall(r'state="([a-z][a-z0-9-]*)"', source)):
            with self.subTest(state=literal):
                self.assertIn(literal, advice)


class FooterCliTestCase(unittest.TestCase):
    """A failure prints exactly one footer; a declared result prints none."""

    def setUp(self) -> None:
        self.data_dir = agent_toolkit_paths.path_for("work-items")
        # Every test shares one sandbox HOME, and other suites read this file.
        self.addCleanup((self.data_dir / "_machine_id").unlink, True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "items.json").write_text(
            json.dumps({"schema_version": 2, "items": []})
        )
        (self.data_dir / "pending_items.json").write_text(
            json.dumps({"schema_version": 1, "items": []})
        )

    def _run_main(self, argv: list[str]) -> tuple[int, str, str]:
        err = io.StringIO()
        out = io.StringIO()
        with patch.object(work_tracker.sys, "argv", ["work_tracker.py", *argv]):
            with patch("sys.stderr", err), patch("sys.stdout", out):
                with self.assertRaises(SystemExit) as cm:
                    work_tracker.main()
        return int(cm.exception.code), out.getvalue(), err.getvalue()

    def _write_items(self, items: list[dict]) -> None:
        (self.data_dir / "items.json").write_text(
            json.dumps({"schema_version": 2, "items": items})
        )

    def _item(self, slug: str, **extra: object) -> dict:
        item = {
            "id": slug,
            "created": "2026-01-01",
            "updated": "2026-01-01",
            "status": "open",
            "summary": "s",
            "category": "feature",
            "blocked_by": [],
            "context": "",
            "next_steps": "",
            "related_files": [],
        }
        item.update(extra)
        return item

    def test_state_table_exit_code_and_single_footer(self) -> None:
        # (argv, setup, expected_code, expected_state, expect_footer)
        cases = [
            (
                ["update", "a", '{"status": "open"}'],
                lambda: self._write_items([self._item("a")]),
                1,
                "wrong-command",
                True,
            ),
            (
                ["update", "1", '{"summary": "x"}'],
                lambda: self._write_items([self._item("a")]),
                1,
                "revision-conflict",
                True,
            ),
            (
                ["done", "a"],
                lambda: self._write_items(
                    [
                        self._item(
                            "a",
                            gate={
                                "required": True,
                                "criteria": ["c"],
                                "passed_at": None,
                            },
                        )
                    ]
                ),
                1,
                "gate-unmet",
                True,
            ),
            (
                ["validate"],
                lambda: (self.data_dir / "items.json").write_text("{not json"),
                1,
                "",
                False,
            ),
            (
                ["render"],
                lambda: (self.data_dir / "items.json").write_text("{not json"),
                1,
                "store-unreadable",
                True,
            ),
            (
                ["verifier-check", "a", "--verifier-token-file", "/no/token"],
                lambda: self._write_items([self._item("a")]),
                1,
                "",
                False,
            ),
            (
                ["start", "a"],
                lambda: (
                    self._write_items([self._item("a")]),
                    (self.data_dir / "_machine_id").write_text("not valid"),
                ),
                3,
                "machine-id",
                True,
            ),
        ]
        for argv, setup, code, state, footer in cases:
            with self.subTest(state=state or argv[0]):
                setup()
                c, out, err = self._run_main(argv)
                self.assertEqual(c, code)
                if footer:
                    self.assertTrue(
                        err.rstrip("\n").endswith(f"[work_tracker] reason={state}"),
                        err,
                    )
                    self.assertEqual(err.count("reason="), 1)
                    self.assertEqual(err.count("next:"), 1)
                    if state == "revision-conflict":
                        # the fresh dashboard still renders on stdout
                        self.assertIn("READY", out)
                else:
                    self.assertNotIn("reason=", err)
                    self.assertNotIn("next:", err)

    def test_not_found_failure_ends_with_exactly_one_footer(self) -> None:
        code, _out, err = self._run_main(["show", "no-such-slug"])
        self.assertEqual(code, 1)
        lines = err.rstrip("\n").splitlines()
        # Structure, not prose: a non-empty next-step line, then the state line.
        self.assertTrue(lines[-2].startswith("[work_tracker] next: "))
        self.assertNotEqual(lines[-2], "[work_tracker] next: ")
        self.assertEqual(lines[-1], "[work_tracker] reason=invalid")
        # Exactly one footer: no second `reason=`/`next:` marker anywhere.
        self.assertEqual(err.count("reason="), 1)
        self.assertEqual(err.count("next:"), 1)

    def test_declared_result_prints_no_footer(self) -> None:
        # cited-by exit 1 (an open item cites the candidate) is an answer.
        (self.data_dir / "items.json").write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "items": [
                        {
                            "id": "a",
                            "created": "2026-01-01",
                            "updated": "2026-01-01",
                            "status": "open",
                            "summary": "s",
                            "category": "feature",
                            "blocked_by": [],
                            "context": "",
                            "next_steps": "",
                            "related_files": [{"path": "/evidence/a.txt"}],
                        }
                    ],
                }
            )
        )
        code, _out, err = self._run_main(["cited-by", "/evidence/a.txt"])
        self.assertEqual(code, 1)
        # The declared result is still a real answer: the citation is reported
        # on stdout, so an early exit that skipped the scan cannot pass.
        self.assertIn("/evidence/a.txt", _out)
        self.assertNotIn("reason=", err)
        self.assertNotIn("next:", err)

    def test_usage_failure_names_usage(self) -> None:
        code, _out, err = self._run_main([])
        self.assertEqual(code, 1)
        self.assertTrue(err.rstrip("\n").endswith("[work_tracker] reason=usage"))

    def test_start_on_main_checkout_names_main_checkout(self) -> None:
        self._write_items([self._item("a")])
        (self.data_dir / "_machine_id").write_text("0ee2ec8d")
        with patch.object(
            work_tracker.cli_common,
            "run_git",
            return_value=MagicMock(
                returncode=0, stdout="/repo/.git\n/repo/.git\nmain\n"
            ),
        ):
            code, _out, err = self._run_main(["start", "a"])
        self.assertEqual(code, 1)
        self.assertTrue(err.rstrip("\n").endswith("[work_tracker] reason=main-checkout"), err)
        self.assertEqual(err.count("reason="), 1)
        self.assertEqual(err.count("next:"), 1)

    def test_worktree_passes_raise_state_through(self) -> None:
        with patch.object(
            worktree,
            "resolve_worktree_config",
            side_effect=worktree.WorktreeError("boom", state="dest-exists"),
        ):
            code, _out, err = self._run_main(
                ["worktree", "--repo", "/x", "--branch", "y"]
            )
        self.assertEqual(code, 1)
        self.assertTrue(
            err.rstrip("\n").endswith("[work_tracker] reason=dest-exists"), err
        )
        self.assertEqual(err.count("reason="), 1)
        self.assertEqual(err.count("next:"), 1)

    def test_argparse_usage_errors_exit_2(self) -> None:
        for argv in (
            ["--no-such-flag"],
            ["list", "--status", "bogus"],
            ["pending", "add"],
        ):
            with self.subTest(argv=argv):
                code, _out, err = self._run_main(argv)
                self.assertEqual(code, 2)
                self.assertTrue(
                    err.rstrip("\n").endswith("[work_tracker] reason=usage"), err
                )
                self.assertEqual(err.count("reason="), 1)
                self.assertEqual(err.count("next:"), 1)
                self.assertIn("--help", err)


class LoaderDamageTestCase(unittest.TestCase):
    """The loaders raise a typed error, never read damage as empty or exit."""

    def setUp(self) -> None:
        self.data_dir = agent_toolkit_paths.path_for("work-items")
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def test_items_missing_items_key_raises_not_empty(self) -> None:
        (self.data_dir / "items.json").write_text(
            json.dumps({"schema_version": 2})
        )
        with self.assertRaises(work_tracker_storage.StoreLoadError):
            work_tracker_storage.load_items()

    def test_out_of_scope_index_non_dict_raises(self) -> None:
        index = work_tracker_storage.out_of_scope_index_file()
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_text("[1, 2, 3]")
        with self.assertRaises(work_tracker_storage.StoreLoadError):
            work_tracker_storage.load_out_of_scope_index()

    def test_worktree_resolve_re_raises_a_corrupt_store(self) -> None:
        (self.data_dir / "items.json").write_text("{not json")
        with self.assertRaises(work_tracker_storage.StoreLoadError):
            worktree.resolve_backlog_item("anything")

    def test_worktree_resolve_numeric_re_raises_a_corrupt_pending_store(self) -> None:
        (self.data_dir / "items.json").write_text(
            json.dumps({"schema_version": 2, "items": []})
        )
        (self.data_dir / "pending_items.json").write_text("{not json")
        with self.assertRaises(work_tracker_storage.StoreLoadError):
            worktree.resolve_backlog_item("1")


if __name__ == "__main__":
    test_bootstrap.run_unittest_main(verbosity=1)
