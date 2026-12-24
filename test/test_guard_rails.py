#!/usr/bin/env python3
"""Unit tests for guard_rails.py -- payload shaping, verdict rendering, and
the failure posture. Git is mocked here; the topology behaviour that depends
on real git output is covered by test/test_guard_rails_topology.py against
actual repositories, because mocked git output would encode the very
assumptions under test. Backlog-store access is injected as a fake
BacklogClaimLookup (see backlog_claim_lookup.py) -- evaluate() takes the
lookup as a required second argument, so no test monkeypatches the store
read."""

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402
import test_layouts  # noqa: E402

import agent_toolkit_paths  # noqa: E402
import cli_common  # noqa: E402
import guard_rails  # noqa: E402
import backlog_claim_lookup  # noqa: E402
from pytest_shim import pytest  # noqa: E402


class FakeLookup:
    """Minimal BacklogClaimLookup fake: items in, claims by slug out."""

    def __init__(
        self,
        items: list[dict] | None = None,
        claims: dict[str, object] | None = None,
    ) -> None:
        self._items = items or []
        self._claims = claims or {}
        self.in_progress_calls = 0

    def in_progress_items(self) -> list[dict]:
        self.in_progress_calls += 1
        return list(self._items)

    def ready_items(self, prefix: str | None = None) -> list[dict]:
        return []

    def claim_info(self, slug: str) -> object:
        return self._claims.get(slug)

    def get_item(self, slug: str) -> dict | None:
        return next((i for i in self._items if i.get("id") == slug), None)


class NormalizeToolTests(unittest.TestCase):
    def test_write_family_covers_every_harness_spelling(self) -> None:
        for name in (
            "Write",
            "Edit",
            "write",
            "edit",
            "write_to_file",
            "replace_file_content",
            "MultiEdit",
        ):
            self.assertEqual(guard_rails.tool_family(name), "write", name)

    def test_bash_and_unknown_tools_are_not_write_family(self) -> None:
        for name in ("Bash", "bash", "run_command", "Read", "", "Glob"):
            self.assertNotEqual(guard_rails.tool_family(name), "write", name)

    def test_bash_spelling_covers_both_cases(self) -> None:
        self.assertEqual(guard_rails.tool_family("Bash"), "bash")
        self.assertEqual(guard_rails.tool_family("bash"), "bash")
        self.assertEqual(guard_rails.tool_family("run_command"), "bash")

    def test_write_tools_are_not_bash_family(self) -> None:
        self.assertNotEqual(guard_rails.tool_family("Edit"), "bash")

    def test_non_string_and_unrecognised_names_return_the_empty_family(self) -> None:
        """The family is a string, always: callers compare it against the
        family names, so a falsy non-string would be a type error they cannot
        see."""
        for name in (None, 123, False, ["edit"], "Glob"):
            self.assertEqual(guard_rails.tool_family(name), "", name)
        self.assertEqual(guard_rails.tool_family("Read"), "read")


class PayloadParsingTests(unittest.TestCase):
    def test_claude_payload(self) -> None:
        req = guard_rails.parse_payload(
            "claude",
            {
                "cwd": "/repo",
                "tool_name": "Edit",
                "tool_input": {"file_path": "/repo/a.py"},
            },
        )
        self.assertEqual(req.tool, "write")
        self.assertEqual(req.path, "/repo/a.py")
        self.assertEqual(req.cwd, "/repo")

    def test_agy_payload_is_not_double_encoded(self) -> None:
        req = guard_rails.parse_payload(
            "agy",
            {
                "toolCall": {
                    "name": "write_to_file",
                    "args": {"TargetFile": "/repo/a.py"},
                }
            },
        )
        self.assertEqual(req.tool, "write")
        self.assertEqual(req.path, "/repo/a.py")

    def test_copilot_toolargs_is_a_json_string_needing_a_second_parse(self) -> None:
        req = guard_rails.parse_payload(
            "copilot",
            {"toolName": "edit", "toolArgs": json.dumps({"path": "/repo/a.py"})},
        )
        self.assertEqual(req.tool, "write")
        self.assertEqual(req.path, "/repo/a.py")

    def test_copilot_toolargs_that_are_already_an_object_still_parse(self) -> None:
        """The double encoding is what Copilot sends today, not a
        requirement: an already-parsed argument object must survive too."""
        req = guard_rails.parse_payload(
            "copilot", {"toolName": "edit", "toolArgs": {"path": "/repo/a.py"}}
        )
        self.assertEqual(
            req, guard_rails.Request("write", "", "/repo/a.py", name="edit")
        )

    def test_malformed_payload_yields_no_request_rather_than_raising(self) -> None:
        self.assertIsNone(guard_rails.parse_payload("claude", {"nonsense": True}))
        self.assertIsNone(guard_rails.parse_payload("agy", []))

    def test_nonstring_path_yields_no_request(self) -> None:
        """A non-string target path is as malformed as a non-string cwd."""
        self.assertIsNone(
            guard_rails.parse_payload(
                "claude", {"tool_name": "Edit", "tool_input": {"file_path": 123}}
            )
        )

    @pytest.mark.regression(
        "guard-nonstring-native-fields",
        "AssertionError: Request(tool='bash', cwd=123, path='', command='ls') is not None",
    )
    def test_nonstring_native_fields_yield_no_request(self) -> None:
        for value in (123, 0, False, [], {}):
            cases = (
                ("claude", {"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": value}),
                ("claude", {"tool_name": "Bash", "tool_input": {"command": value}, "cwd": "/repo"}),
                ("claude", {"tool_name": "Edit", "tool_input": {"file_path": "a.py", "command": value}, "cwd": "/repo"}),
                ("agy", {"toolCall": {"name": "write_to_file", "args": {"TargetFile": "a.py"}}, "cwd": value}),
                ("copilot", {"toolName": "edit", "toolArgs": '{"path":"a.py"}', "cwd": value}),
            )
            for harness, payload in cases:
                with self.subTest(harness=harness, payload=payload):
                    self.assertIsNone(guard_rails.parse_payload(harness, payload))

    def test_null_native_fields_keep_empty_string_defaults(self) -> None:
        req = guard_rails.parse_payload(
            "claude",
            {"tool_name": "Bash", "tool_input": {"command": None}, "cwd": None},
        )
        self.assertEqual(req, guard_rails.Request("bash", "", "", "", name="Bash"))

    def test_claude_bash_payload_extracts_the_command(self) -> None:
        req = guard_rails.parse_payload(
            "claude",
            {
                "cwd": "/repo",
                "tool_name": "Bash",
                "tool_input": {"command": "git commit --no-verify -m x"},
            },
        )
        self.assertEqual(req.tool, "bash")
        self.assertEqual(req.command, "git commit --no-verify -m x")
        self.assertEqual(req.cwd, "/repo")

    def test_agy_and_copilot_both_get_bash_wiring(self) -> None:
        """agy's run_command and Copilot's bash are bash-family; a Copilot
        worker runs its commands through that tool, so leaving it unrecognised
        left its shell unchecked."""
        req = guard_rails.parse_payload(
            "agy",
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}},
        )
        self.assertEqual(req.tool, "bash")
        self.assertEqual(req.command, "ls")
        copilot = guard_rails.parse_payload(
            "copilot",
            {"toolName": "bash", "toolArgs": json.dumps({"command": "ls"})},
        )
        self.assertEqual(copilot.tool, "bash")
        self.assertEqual(copilot.command, "ls")


class AgyQuotedCwdTests(unittest.TestCase):
    def test_surrounding_quotes_are_stripped_for_agy_only(self) -> None:
        """agy's protojson transcript serialises args.Cwd with literal
        surrounding quotes; that repair is agy's alone, not a general rewrite
        of whatever cwd another harness reports."""
        quoted = '"/repo"'
        agy = guard_rails.parse_payload(
            "agy",
            {
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "ls", "Cwd": quoted},
                }
            },
        )
        self.assertEqual(agy.cwd, "/repo")
        claude = guard_rails.parse_payload(
            "claude",
            {"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": quoted},
        )
        self.assertEqual(claude.cwd, quoted)


class VerdictRenderingTests(unittest.TestCase):
    def test_claude_deny_uses_permission_decision(self) -> None:
        out, code = guard_rails.render("claude", guard_rails.Verdict("deny", "nope"))
        self.assertEqual(code, 0)
        body = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(body["hookEventName"], "PreToolUse")
        self.assertEqual(body["permissionDecision"], "deny")
        self.assertEqual(body["permissionDecisionReason"], "nope")

    def test_claude_warn_uses_additional_context_not_a_denial(self) -> None:
        out, _ = guard_rails.render("claude", guard_rails.Verdict("warn", "behind"))
        body = json.loads(out)["hookSpecificOutput"]
        self.assertNotEqual(body.get("permissionDecision"), "deny")
        self.assertIn("behind", body["additionalContext"])

    def test_agy_deny_and_warn_both_use_decision_field(self) -> None:
        deny = json.loads(
            guard_rails.render("agy", guard_rails.Verdict("deny", "x"))[0]
        )
        warn = json.loads(
            guard_rails.render("agy", guard_rails.Verdict("warn", "y"))[0]
        )
        self.assertEqual(deny["decision"], "deny")
        self.assertEqual(warn["decision"], "allow")
        self.assertIn("y", warn["reason"])

    def test_copilot_deny_blocks_by_exit_code_and_carries_its_reason(self) -> None:
        """Probed live 2026-09-01: Copilot honours exit 2 only. A JSON verdict
        on exit 0 was ignored and the write proceeded. Re-probed 2026-12-20
        (Copilot 1.0.128): with ``permissionDecisionReason`` on stdout the
        model sees ``Denied by preToolUse hook: <reason>``; with only
        ``reason`` it sees ``hook exited with code 2``."""
        out, code = guard_rails.render("copilot", guard_rails.Verdict("deny", "x"))
        self.assertEqual(code, 2)
        self.assertEqual(
            json.loads(out),
            {
                "decision": "deny",
                "reason": "x",
                "permissionDecision": "deny",
                "permissionDecisionReason": "x",
            },
        )
        allow_out, allow_code = guard_rails.render(
            "copilot", guard_rails.Verdict("allow")
        )
        self.assertEqual(allow_code, 0)
        self.assertEqual(json.loads(allow_out), {"decision": "allow"})
        _, warn_code = guard_rails.render("copilot", guard_rails.Verdict("warn", "y"))
        self.assertEqual(warn_code, 0, "a warn must never block")

    def test_neutral_form_always_exits_zero(self) -> None:
        for decision in ("allow", "deny", "warn"):
            out, code = guard_rails.render(None, guard_rails.Verdict(decision, "r"))
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["decision"], decision)


class EscapeHatchTests(unittest.TestCase):
    def test_guard_rails_off_short_circuits_every_rule(self) -> None:
        with mock.patch.dict("os.environ", {"GUARD_RAILS_OFF": "1"}):
            with mock.patch.object(cli_common, "run_git") as git:
                verdict = guard_rails.evaluate(
                    guard_rails.Request("write", "/repo", "/repo/a.py"), FakeLookup()
                )
        self.assertEqual(verdict.decision, "allow")
        git.assert_not_called()


class FailurePostureTests(unittest.TestCase):
    def test_evaluate_requires_a_claim_lookup(self) -> None:
        """The store reaches evaluate() only through its claims parameter:
        calling it without one is an interface error, not a silent default
        to the real store."""
        with self.assertRaises(TypeError):
            guard_rails.evaluate(guard_rails.Request("write", "/repo", "/repo/a.py"))

    def test_not_a_repo_allows_without_reading_the_backlog(self) -> None:
        lookup = FakeLookup()
        with mock.patch.object(guard_rails, "repo_info", return_value=None):
            verdict = guard_rails.evaluate(
                guard_rails.Request("write", "/tmp", "/tmp/a.py"), lookup
            )
        self.assertEqual(verdict.decision, "allow")
        self.assertEqual(lookup.in_progress_calls, 0)

    def test_tool_outside_write_and_bash_allows_without_reading_the_backlog(
        self,
    ) -> None:
        """Only write-family and bash-family calls are the guard's business;
        anything else allows without a store read."""
        lookup = FakeLookup(
            items=[{"id": "slug", "related_files": [{"path": "/repo/a.py"}]}]
        )
        verdict = guard_rails.evaluate(
            guard_rails.Request("read", "/repo", "/repo/a.py"), lookup
        )
        self.assertEqual(verdict, guard_rails.Verdict("allow"))
        self.assertEqual(lookup.in_progress_calls, 0)

    def test_worktree_pointing_nowhere_skips_the_session_walk(self) -> None:
        """R4's fast path: a worktree whose write points at no in-progress
        item may read the (cheap JSON) backlog, but must never walk /proc or
        import work_tracker_impl."""
        info = guard_rails.RepoInfo(
            toplevel="/wt",
            common_dir="/repo/.git",
            is_worktree=True,
            is_bare=False,
            branch="feature",
        )
        with mock.patch.object(guard_rails, "repo_info", return_value=info):
            with mock.patch.object(
                guard_rails, "_behind_base", return_value=None
            ):
                with mock.patch.object(guard_rails, "_session_identity") as session:
                    verdict = guard_rails.evaluate(
                        guard_rails.Request("write", "/wt", "/wt/a.py"), FakeLookup()
                    )
        self.assertEqual(verdict.decision, "allow")
        session.assert_not_called()

    def test_worktree_behind_origin_main_warns_after_the_claim_check(
        self,
    ) -> None:
        """R3's warn still fires, but only after R4 has had its say -- a
        denied claim beats a stale-base warning."""
        info = guard_rails.RepoInfo(
            toplevel="/wt",
            common_dir="/repo/.git",
            is_worktree=True,
            is_bare=False,
            branch="demo-slug",
        )
        with mock.patch.object(guard_rails, "repo_info", return_value=info):
            with mock.patch.object(
                guard_rails, "_behind_base", return_value=("deadbeef", 1.0)
            ):
                with mock.patch.object(
                    guard_rails,
                    "_session_identity",
                    return_value=("machine", 1, [1]),
                ):
                    verdict = guard_rails.evaluate(
                        guard_rails.Request("write", "/wt", "/wt/a.py"),
                        FakeLookup(
                            items=[
                                {
                                    "id": "demo-slug",
                                    "status": "in-progress",
                                    "related_files": [],
                                    "claimed_by": None,
                                }
                            ]
                        ),
                    )
        self.assertEqual(verdict.decision, "deny")
        self.assertIn("demo-slug", verdict.reason)

    def test_worktree_behind_its_items_integration_branch_warns(self) -> None:
        """R3 compares against the base the worktree's own item targets, and
        the provenance marker identifies that item even when the branch is
        named otherwise."""
        info = guard_rails.RepoInfo(
            toplevel="/wt",
            common_dir="/repo/.git",
            is_worktree=True,
            is_bare=False,
            branch="main",
            marker_slug="demo-slug",
        )
        items = [
            {
                "id": "demo-slug",
                "related_files": [],
                "integration_branch": "release-1",
            }
        ]
        claim = backlog_claim_lookup.ClaimInfo(
            machine_id="machine",
            owner_pid=os.getpid(),
            pid=os.getpid(),
        )
        with mock.patch.object(guard_rails, "repo_info", return_value=info):
            with mock.patch.object(
                guard_rails, "_behind_base", return_value=("deadbeef", 1.0)
            ) as behind:
                with mock.patch.object(
                    guard_rails,
                    "_session_identity",
                    return_value=("machine", os.getpid(), [os.getpid()]),
                ):
                    verdict = guard_rails.evaluate(
                        guard_rails.Request("write", "/wt", "/wt/a.py"),
                        FakeLookup(items=items, claims={"demo-slug": claim}),
                    )
        self.assertEqual(verdict.decision, "warn")
        self.assertEqual(verdict.rule, "stale-worktree-base")
        self.assertEqual(behind.call_args.args[1], "origin/release-1")

    def test_bare_repo_allows(self) -> None:
        info = guard_rails.RepoInfo(
            toplevel="",
            common_dir="/repo.git",
            is_worktree=False,
            is_bare=True,
            branch="main",
        )
        lookup = FakeLookup()
        with mock.patch.object(guard_rails, "repo_info", return_value=info):
            verdict = guard_rails.evaluate(
                guard_rails.Request("write", "/repo.git", "/repo.git/x"), lookup
            )
        self.assertEqual(verdict.decision, "allow")
        self.assertEqual(lookup.in_progress_calls, 0)

    def test_feature_branch_in_a_main_checkout_allows(self) -> None:
        info = guard_rails.RepoInfo(
            toplevel="/repo",
            common_dir="/repo/.git",
            is_worktree=False,
            is_bare=False,
            branch="feature",
        )
        with mock.patch.object(guard_rails, "repo_info", return_value=info):
            with mock.patch.object(guard_rails, "_session_identity") as session:
                verdict = guard_rails.evaluate(
                    guard_rails.Request("write", "/repo", "/repo/a.py"), FakeLookup()
                )
        self.assertEqual(verdict.decision, "allow")
        session.assert_not_called()

    def test_unreadable_backlog_store_allows(self) -> None:
        """An unreadable store is the fake's empty in-progress list: the
        fail-open posture expressed as a lookup result."""
        info = guard_rails.RepoInfo(
            toplevel="/repo",
            common_dir="/repo/.git",
            is_worktree=False,
            is_bare=False,
            branch="main",
        )
        with mock.patch.object(guard_rails, "repo_info", return_value=info):
            verdict = guard_rails.evaluate(
                guard_rails.Request("write", "/repo", "/repo/a.py"), FakeLookup()
            )
        self.assertEqual(verdict.decision, "allow")


class BusyMainCheckoutTests(unittest.TestCase):
    MAIN = guard_rails.RepoInfo(
        toplevel="/repo",
        common_dir="/repo/.git",
        is_worktree=False,
        is_bare=False,
        branch="main",
    )

    def _evaluate(self, items, common_dirs):
        def fake_common_dir(directory: str) -> str | None:
            return common_dirs.get(directory)

        with mock.patch.object(guard_rails, "repo_info", return_value=self.MAIN):
            with mock.patch.object(
                guard_rails, "common_dir_of", side_effect=fake_common_dir
            ) as resolver:
                verdict = guard_rails.evaluate(
                    guard_rails.Request("write", "/repo", "/repo/a.py"),
                    FakeLookup(items=items),
                )
        return verdict, resolver

    def test_item_whose_worktree_shares_a_common_dir_denies(self) -> None:
        """The item's related_files point at the main checkout while the work
        happens in a linked worktree. Their common dirs match; their toplevels
        would not."""
        items = [{"id": "slug", "related_files": [{"path": "/repo/x.py"}]}]
        verdict, _ = self._evaluate(items, {"/repo": "/repo/.git"})
        self.assertEqual(verdict.decision, "deny")
        self.assertIn("slug", verdict.reason)

    def test_item_in_a_different_repo_allows(self) -> None:
        items = [{"id": "other", "related_files": [{"path": "/elsewhere/x.py"}]}]
        verdict, _ = self._evaluate(items, {"/elsewhere": "/elsewhere/.git"})
        self.assertEqual(verdict.decision, "allow")

    def test_directories_are_deduplicated_before_any_git_call(self) -> None:
        items = [
            {
                "id": "slug",
                "related_files": [
                    {"path": "/other/a.py"},
                    {"path": "/other/b.py"},
                    {"path": "/other/c.py"},
                    {"path": "/other/nested/d.py"},
                ],
            }
        ]
        _, resolver = self._evaluate(
            items, {"/other": "/other/.git", "/other/nested": "/other/.git"}
        )
        seen = [call.args[0] for call in resolver.call_args_list]
        self.assertEqual(len(seen), len(set(seen)), f"duplicate git calls: {seen}")
        self.assertLessEqual(len(seen), 2)

    def test_stale_related_file_is_skipped_not_matched(self) -> None:
        items = [{"id": "slug", "related_files": [{"path": "/gone/x.py"}]}]
        verdict, _ = self._evaluate(items, {"/gone": None})
        self.assertEqual(verdict.decision, "allow")

    def test_item_with_no_related_files_does_not_match_everything(self) -> None:
        items = [{"id": "slug", "related_files": []}]
        verdict, _ = self._evaluate(items, {})
        self.assertEqual(verdict.decision, "allow")

    def test_feature_branch_main_checkout_with_an_item_in_progress_allows(
        self,
    ) -> None:
        """The busy-checkout rule is about a *protected* branch: work in a
        main checkout on a feature branch is not the live-install hazard, even
        while an item is in progress there."""
        feature = guard_rails.RepoInfo(
            toplevel="/repo",
            common_dir="/repo/.git",
            is_worktree=False,
            is_bare=False,
            branch="feature",
        )
        items = [{"id": "slug", "related_files": [{"path": "/repo/x.py"}]}]
        with mock.patch.object(guard_rails, "repo_info", return_value=feature):
            with mock.patch.object(
                guard_rails, "common_dir_of", return_value="/repo/.git"
            ):
                verdict = guard_rails.evaluate(
                    guard_rails.Request("write", "/repo", "/repo/a.py"),
                    FakeLookup(items=items),
                )
        self.assertEqual(verdict.decision, "allow")

    def test_write_is_classified_by_its_path_not_the_session_cwd(self) -> None:
        """`os.path.dirname(path) or cwd` is a fallback, not a merge: a
        session cwd in an unrelated directory must not redirect the
        busy-checkout check away from the file's own checkout."""
        items = [{"id": "slug", "related_files": [{"path": "/repo/x.py"}]}]

        def fake_repo_info(directory: str) -> guard_rails.RepoInfo | None:
            return self.MAIN if directory == "/repo" else None

        with mock.patch.object(guard_rails, "repo_info", side_effect=fake_repo_info):
            with mock.patch.object(
                guard_rails, "common_dir_of", return_value="/repo/.git"
            ):
                verdict = guard_rails.evaluate(
                    guard_rails.Request("write", "/elsewhere", "/repo/a.py"),
                    FakeLookup(items=items),
                )
        self.assertEqual(verdict.decision, "deny")
        self.assertEqual(verdict.rule, "main-checkout-write")


_MAIN_INFO = guard_rails.RepoInfo(
    toplevel="/repo",
    common_dir="/repo/.git",
    is_worktree=False,
    is_bare=False,
    branch="main",
)
_FEATURE_INFO = guard_rails.RepoInfo(
    toplevel="/repo",
    common_dir="/repo/.git",
    is_worktree=False,
    is_bare=False,
    branch="feature",
)


class MultiTargetWriteTests(unittest.TestCase):
    """A write naming several paths (a Copilot ``apply_patch``) is one call:
    a deny on any path decides it, and among non-deny verdicts a warning
    outranks a ruled allow, which outranks a plain allow. Aggregation is
    exercised with ``_evaluate_write`` mocked to a scripted per-path verdict,
    so each precedence branch is pinned independently of git state."""

    def _aggregate(self, verdicts: list[guard_rails.Verdict]):
        paths = tuple(f"/repo/{i}.py" for i in range(len(verdicts)))
        req = guard_rails.Request(
            tool="write", cwd="/repo", path=paths[0], paths=paths
        )
        calls: list[str] = []

        def fake(path_req: guard_rails.Request, _claims: object) -> object:
            calls.append(path_req.path)
            return verdicts[len(calls) - 1]

        with mock.patch.object(guard_rails, "_evaluate_write", side_effect=fake):
            verdict = guard_rails.evaluate(req, object())
        return verdict, calls

    def test_a_later_deny_decides_the_call_without_scanning_further(self) -> None:
        allow = guard_rails.Verdict("allow")
        deny = guard_rails.Verdict("deny", "no", rule="main-checkout-write")
        verdict, calls = self._aggregate([allow, deny, allow])
        self.assertEqual(verdict.decision, "deny")
        # Stopped at the deny: the third path was never evaluated.
        self.assertEqual(calls, ["/repo/0.py", "/repo/1.py"])

    def test_a_warning_outranks_a_ruled_allow_whichever_comes_first(self) -> None:
        warn = guard_rails.Verdict("warn", "behind", rule="stale-worktree-base")
        repeat = guard_rails.Verdict(
            "allow", rule="stale-worktree-base-repeat"
        )
        for order in ([warn, repeat], [repeat, warn]):
            with self.subTest(order=[v.decision for v in order]):
                verdict, _ = self._aggregate(order)
                self.assertEqual(verdict.decision, "warn")
                self.assertEqual(verdict.rule, "stale-worktree-base")

    def test_a_ruled_allow_survives_instead_of_degrading_to_default_allow(
        self,
    ) -> None:
        """A suppressed repeat stale-base warning is an ``allow`` that carries
        its rule; returning a bare allow would audit it as default-allow."""
        repeat = guard_rails.Verdict(
            "allow", rule="stale-worktree-base-repeat"
        )
        verdict, _ = self._aggregate([guard_rails.Verdict("allow"), repeat])
        self.assertEqual(verdict.rule, "stale-worktree-base-repeat")


class BashOverrideTests(unittest.TestCase):
    """evaluate_bash_override's deny/allow logic, with repo_info mocked so
    these stay fast and branch-independent; the real end-to-end behaviour
    against actual git repos is covered by
    test/test_guard_rails_topology.py."""

    def _on_main(self, command: str) -> guard_rails.Verdict:
        with mock.patch.object(guard_rails, "repo_info", return_value=_MAIN_INFO):
            return guard_rails.evaluate_bash_override(command, "/repo")

    def _on_feature(self, command: str) -> guard_rails.Verdict:
        with mock.patch.object(guard_rails, "repo_info", return_value=_FEATURE_INFO):
            return guard_rails.evaluate_bash_override(command, "/repo")

    def test_evaluate_dispatches_bash_family_here_not_to_write_logic(self) -> None:
        with mock.patch.object(
            guard_rails,
            "evaluate_bash_override",
            return_value=guard_rails.Verdict("deny", "x"),
        ) as ev:
            verdict = guard_rails.evaluate(
                guard_rails.Request(
                    "bash", "/repo", "", command="git commit --no-verify"
                ),
                FakeLookup(),
            )
        ev.assert_called_once_with("git commit --no-verify", "/repo")
        self.assertEqual(verdict.decision, "deny")

    def test_not_a_repo_or_unknown_branch_allows(self) -> None:
        with mock.patch.object(guard_rails, "repo_info", return_value=None):
            verdict = guard_rails.evaluate_bash_override(
                "git config --unset core.hooksPath", "/tmp"
            )
        self.assertEqual(verdict.decision, "allow")

    def test_feature_branch_allows_every_override_attempt(self) -> None:
        for command in (
            "git commit --no-verify -m x",
            "git -c core.hooksPath=/tmp/x commit -m x",
            "git config --unset core.hooksPath",
            "GIT_CONFIG_GLOBAL=/tmp/x git commit -m x",
        ):
            self.assertEqual(self._on_feature(command).decision, "allow", command)

    def test_no_verify_denied_but_short_n_alias_allowed(self) -> None:
        self.assertEqual(self._on_main("git commit --no-verify -m x").decision, "deny")
        self.assertEqual(self._on_main("git commit -n -m x").decision, "allow")

    def test_config_override_flag_denied(self) -> None:
        self.assertEqual(
            self._on_main("git -c core.hooksPath=/tmp/evil commit -m x").decision,
            "deny",
        )

    def test_config_override_flag_denied_when_not_the_first_dash_c(self) -> None:
        self.assertEqual(
            self._on_main(
                "git -c other=y -c core.hooksPath=/tmp/evil commit -m x"
            ).decision,
            "deny",
        )

    def test_env_var_forms_denied(self) -> None:
        for command in (
            "GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/tmp/x GIT_CONFIG_COUNT=1 git commit -m x",
            "GIT_CONFIG_GLOBAL=/tmp/evil git commit -m x",
            "GIT_CONFIG_SYSTEM=/tmp/evil git commit -m x",
            "GIT_CONFIG_PARAMETERS=\"'core.hooksPath='\" git commit -m x",
        ):
            self.assertEqual(self._on_main(command).decision, "deny", command)

    def test_git_config_mutation_forms_denied(self) -> None:
        for command in (
            "git config --unset core.hooksPath",
            "git config --unset-all core.hooksPath",
            "git config --replace-all core.hooksPath /tmp/x",
            "git config --edit",
            "git config core.hooksPath /tmp/x",
            "git config set core.hooksPath /tmp/x",
            "git config unset core.hooksPath",
        ):
            self.assertEqual(self._on_main(command).decision, "deny", command)

    def test_git_config_read_forms_and_chained_reads_allowed(self) -> None:
        for command in (
            "git config --get core.hooksPath",
            "git config core.hooksPath",
            "git config get core.hooksPath",
            "git config core.hooksPath || echo unset",
            "git config --get core.hooksPath && echo ok",
            "git config core.hooksPath | grep -q githooks",
        ):
            self.assertEqual(self._on_main(command).decision, "allow", command)

    def test_dollar_or_backtick_near_hookspath_denied(self) -> None:
        """Wording protects the safe route for a false alarm: a read-only
        query free of shell expansion, never a protected write."""
        verdict = self._on_main('VAL=""; git config core.hooksPath $VAL')
        self.assertEqual(verdict.decision, "deny")
        self.assertEqual(verdict.rule, "hookspath-shell-substitution")
        self.assertIn("$ or a backtick", verdict.reason)
        self.assertIn("free of $ and backticks", verdict.reason)
        backtick = self._on_main("git config core.hooksPath `echo x`")
        self.assertEqual(backtick.decision, "deny")
        self.assertEqual(backtick.rule, "hookspath-shell-substitution")

    def test_dollar_without_a_hookspath_reference_allowed(self) -> None:
        """The hazard is a hooksPath value the static scan cannot see, not
        every command line that expands a variable."""
        self.assertEqual(self._on_main('echo "$HOME"').decision, "allow")

    def test_rm_rf_refusal_advises_fresh_temp_dir_and_matches_pi(self) -> None:
        """Wording protects the safe way to clear a scratch folder, and the
        Python and pi harnesses must give the same advice."""
        verdict = guard_rails.evaluate_bash_destructive("rm -rf /tmp/x")
        self.assertEqual((verdict.decision, verdict.rule), ("deny", "rm-rf"))
        self.assertIn("mktemp -d", verdict.reason)
        pi_ts = (
            Path(__file__).resolve().parent.parent / "pi" / "extensions" / "guard-rails.ts"
        ).read_text()
        ts_line = next(
            line
            for line in pi_ts.splitlines()
            if '"rm -rf blocked: no human is watching' in line
        )
        self.assertEqual(verdict.reason, ts_line.split('"')[1])

    def test_git_config_file_direct_write_denied_bare_reference_allowed(self) -> None:
        for command in (
            "> .git/config",
            "echo x >> .git/config",
            "sed -i s/x/y/ .git/config",
            "tee .git/config",
        ):
            self.assertEqual(self._on_main(command).decision, "deny", command)
        for command in (
            "cat .git/config",
            "grep hooksPath .git/config",
            "test -f .git/config",
        ):
            self.assertEqual(self._on_main(command).decision, "allow", command)

    def test_combined_benign_and_denied_call_in_one_command_line_is_caught(
        self,
    ) -> None:
        verdict = self._on_main(
            "git config user.name && git config --unset core.hooksPath"
        )
        self.assertEqual(verdict.decision, "deny")

    def test_ordinary_commands_allowed(self) -> None:
        for command in ("ls -la", "git status", "git log --oneline -5"):
            self.assertEqual(self._on_main(command).decision, "allow", command)

    def test_checkout_off_default_on_the_live_install_denied(self) -> None:
        """Switching the live install checkout off its default branch would
        swap the scripts every harness runs from this checkout."""
        info = guard_rails.RepoInfo(
            toplevel="/nonexistent-live-install",
            common_dir="/nonexistent-live-install/.git",
            is_worktree=False,
            is_bare=False,
            branch="main",
        )
        with mock.patch.object(guard_rails, "repo_info", return_value=info):
            with mock.patch.object(
                guard_rails, "is_live_install_source", return_value=True
            ):
                verdict = guard_rails.evaluate_bash_override(
                    "git checkout release-1", "/nonexistent-live-install"
                )
        self.assertEqual(verdict.decision, "deny")
        self.assertEqual(verdict.rule, "live-checkout-off-default")

    def test_nested_shell_command_denial_is_propagated(self) -> None:
        """A `bash -c` payload is scanned as a command in its own right, so a
        denial inside it must reach the caller rather than dissolving into the
        outer token scan's allow."""
        verdict = self._on_main("bash -c 'git config --unset core.hooksPath'")
        self.assertEqual(verdict.decision, "deny")
        self.assertEqual(verdict.rule, "hookspath-mutation")


class MainTests(unittest.TestCase):
    def _run(self, argv, stdin_text=""):
        out, _err, code = self._run_capturing(argv, stdin_text)
        return out, code

    def _run_capturing(self, argv, stdin_text=""):
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin_text)):
            with mock.patch.object(sys, "stdout", out):
                with mock.patch.object(sys, "stderr", err):
                    code = guard_rails.main(argv)
        return out.getvalue(), err.getvalue(), code

    def test_bash_calls_reach_evaluate_as_bash_family(self) -> None:
        """Bash calls are no longer ignored entirely -- they reach evaluate()
        as tool="bash", which dispatches to evaluate_bash_override rather
        than the write-family R2/R3 logic (see BashOverrideTests)."""
        payload = json.dumps(
            {
                "cwd": "/repo",
                "tool_name": "Bash",
                "tool_input": {"command": "git commit"},
            }
        )
        with mock.patch.object(
            guard_rails, "evaluate", return_value=guard_rails.Verdict("allow")
        ) as ev:
            _, code = self._run(["--harness", "claude"], payload)
        self.assertEqual(code, 0)
        ev.assert_called_once()
        req, claims = ev.call_args.args
        self.assertEqual(req.tool, "bash")
        self.assertEqual(req.command, "git commit")
        self.assertIsInstance(claims, backlog_claim_lookup.LocalClaimLookup)

    def test_unparseable_stdin_allows_and_does_not_raise(self) -> None:
        _, code = self._run(["--harness", "claude"], "not json at all")
        self.assertEqual(code, 0)

    def test_neutral_form_forwards_every_flag_into_the_request(self) -> None:
        """pi and opencode pass the call as flags rather than a stdin payload:
        each flag must reach evaluate() verbatim, the session cwd included,
        since a blanked cwd changes which checkout a write is judged
        against."""
        with mock.patch.object(
            guard_rails, "evaluate", return_value=guard_rails.Verdict("allow")
        ) as ev:
            _, code = self._run(
                [
                    "--harness",
                    "pi",
                    "--tool",
                    "Write",
                    "--cwd",
                    "/wt",
                    "--path",
                    "/wt/a.py",
                ]
            )
        self.assertEqual(code, 0)
        req, _claims = ev.call_args.args
        self.assertEqual(
            req, guard_rails.Request("write", "/wt", "/wt/a.py", name="Write")
        )

    def test_agy_destructive_bash_call_denied_before_evaluate(self) -> None:
        """agy is one of the two harnesses with no layer that can ask a human,
        so its bash calls get the sudo/rm -rf check -- and a denial there ends
        the call without reaching the rule engine."""
        payload = json.dumps(
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "sudo ls"}}}
        )
        with mock.patch.object(guard_rails, "evaluate") as ev:
            out, code = self._run(["--harness", "agy"], payload)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["decision"], "deny")
        ev.assert_not_called()

    def test_destructive_check_is_scoped_to_harnesses_without_a_confirm(
        self,
    ) -> None:
        """Claude Code has a native permission flow and pi confirms in its own
        guard; only agy's and Copilot's bash calls get the sudo/rm -rf
        denial."""
        payload = json.dumps(
            {
                "cwd": "/repo",
                "tool_name": "Bash",
                "tool_input": {"command": "sudo ls"},
            }
        )
        with mock.patch.object(
            guard_rails, "evaluate", return_value=guard_rails.Verdict("allow")
        ) as ev:
            out, code = self._run(["--harness", "claude"], payload)
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(out)["hookSpecificOutput"], {"hookEventName": "PreToolUse"}
        )
        ev.assert_called_once()

    def test_guard_rails_off_skips_the_destructive_check(self) -> None:
        """The escape hatch disables every rule, the agy destructive check
        included."""
        payload = json.dumps(
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "sudo ls"}}}
        )
        with mock.patch.dict(os.environ, {"GUARD_RAILS_OFF": "1"}):
            out, code = self._run(["--harness", "agy"], payload)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["decision"], "allow")

    def test_copilot_denial_reason_reaches_stderr_only(self) -> None:
        """Copilot surfaces neither stream today; the reason is emitted on the
        chance a later release does, and no other harness gets it."""
        verdict = guard_rails.Verdict("deny", "no", rule="no-verify")
        copilot = json.dumps(
            {"toolName": "edit", "toolArgs": json.dumps({"path": "/repo/a.py"})}
        )
        with mock.patch.object(guard_rails, "evaluate", return_value=verdict):
            _, err, code = self._run_capturing(["--harness", "copilot"], copilot)
        self.assertEqual(code, 2)
        self.assertEqual(err, "no\n")
        claude = json.dumps(
            {
                "cwd": "/repo",
                "tool_name": "Edit",
                "tool_input": {"file_path": "/repo/a.py"},
            }
        )
        with mock.patch.object(guard_rails, "evaluate", return_value=verdict):
            _, err, code = self._run_capturing(["--harness", "claude"], claude)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")


class AuditLogTests(unittest.TestCase):
    """Ticket B: the durable JSONL audit trail in the guard-rail-log domain.
    Strictly additive -- stdout in IPC modes stays byte-for-byte unchanged,
    and an audit write failure can never break the guard."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        test_layouts.activate_sandbox_home(Path(tmp.name), self.addCleanup)
        self.log_path = agent_toolkit_paths.path_for("guard-rail-log")

    def _run(self, argv, stdin_text=""):
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin_text)):
            with mock.patch.object(sys, "stdout", out):
                code = guard_rails.main(argv)
        return out.getvalue(), code

    def _records(self):
        return [json.loads(line) for line in self.log_path.read_text().splitlines()]

    def test_harness_verdict_is_audited_with_expected_fields(self) -> None:
        payload = json.dumps(
            {
                "cwd": "/repo",
                "tool_name": "Bash",
                "tool_input": {"command": "git commit -m x"},
            }
        )
        verdict = guard_rails.Verdict("deny", "no", rule="no-verify")
        with mock.patch.object(guard_rails, "evaluate", return_value=verdict):
            out, code = self._run(["--harness", "claude"], payload)
        self.assertEqual(code, 0)
        # Byte-for-byte unchanged: the record matches render()'s output alone.
        self.assertEqual(out, guard_rails.render("claude", verdict)[0] + "\n")
        (record,) = self._records()
        self.assertEqual(record["harness"], "claude")
        self.assertEqual(record["tool"], "bash")
        self.assertEqual(record["target"], "git commit -m x")
        self.assertEqual(record["rule"], "no-verify")
        self.assertEqual(record["decision"], "deny")
        self.assertIn("ts", record)

    def test_target_is_redacted_before_storage(self) -> None:
        payload = json.dumps(
            {
                "cwd": "/repo",
                "tool_name": "Bash",
                "tool_input": {"command": "deploy --token=supersecret123456"},
            }
        )
        with mock.patch.object(
            guard_rails, "evaluate", return_value=guard_rails.Verdict("allow")
        ):
            self._run(["--harness", "claude"], payload)
        (record,) = self._records()
        self.assertNotIn("supersecret123456", record["target"])
        self.assertIn("[REDACTED]", record["target"])

    def test_guard_rails_off_records_allow_with_guard_rails_off_rule(self) -> None:
        payload = json.dumps(
            {
                "cwd": "/repo",
                "tool_name": "Bash",
                "tool_input": {"command": "git commit"},
            }
        )
        with mock.patch.dict(os.environ, {"GUARD_RAILS_OFF": "1"}):
            self._run(["--harness", "claude"], payload)
        (record,) = self._records()
        self.assertEqual(record["decision"], "allow")
        self.assertEqual(record["rule"], "GUARD_RAILS_OFF")

    def test_warn_verdict_is_recorded_as_allow(self) -> None:
        payload = json.dumps(
            {
                "cwd": "/repo",
                "tool_name": "Edit",
                "tool_input": {"file_path": "/repo/a.py"},
            }
        )
        verdict = guard_rails.Verdict("warn", "stale base", rule="stale-worktree-base")
        with mock.patch.object(guard_rails, "evaluate", return_value=verdict):
            self._run(["--harness", "claude"], payload)
        (record,) = self._records()
        self.assertEqual(record["decision"], "allow")
        self.assertEqual(record["rule"], "stale-worktree-base")

    def test_unparseable_payload_still_audits_one_allow(self) -> None:
        _, code = self._run(["--harness", "claude"], "not json at all")
        self.assertEqual(code, 0)
        (record,) = self._records()
        self.assertEqual(record["decision"], "allow")
        self.assertEqual(record["tool"], "")
        self.assertEqual(record["target"], "")

    def test_neutral_mode_records_empty_harness(self) -> None:
        with mock.patch.object(
            guard_rails, "evaluate", return_value=guard_rails.Verdict("allow")
        ):
            self._run(["--tool", "Bash", "--cwd", "/repo", "--command", "ls"])
        (record,) = self._records()
        self.assertEqual(record["harness"], "")
        self.assertEqual(record["tool"], "bash")
        self.assertEqual(record["target"], "ls")

    def test_neutral_mode_records_harness(self) -> None:
        for harness in ("pi", "opencode"):
            with self.subTest(harness=harness):
                with mock.patch.object(
                    guard_rails, "evaluate", return_value=guard_rails.Verdict("allow")
                ):
                    self._run(
                        [
                            "--harness",
                            harness,
                            "--tool",
                            "bash",
                            "--cwd",
                            "/repo",
                            "--command",
                            "ls",
                        ]
                    )
                record = self._records()[-1]
                self.assertEqual(record["harness"], harness)
                self.assertEqual(record["tool"], "bash")
                self.assertEqual(record["target"], "ls")

    def test_pi_neutral_mode_denial_records_pi_harness(self) -> None:
        with mock.patch.object(
            guard_rails,
            "evaluate",
            return_value=guard_rails.Verdict("deny", "no", rule="no-verify"),
        ):
            self._run(
                [
                    "--harness",
                    "pi",
                    "--tool",
                    "bash",
                    "--cwd",
                    "/repo",
                    "--command",
                    "git commit --no-verify",
                ]
            )
        (record,) = self._records()
        self.assertEqual(record["harness"], "pi")
        self.assertEqual(record["decision"], "deny")
        self.assertEqual(record["rule"], "no-verify")

    def test_layout_error_neutral_form_audits_the_call_it_blocked(self) -> None:
        """A blocking layout error in the neutral form still records what was
        attempted -- the tool family and the target -- since the audit trail is
        the only account of a call that never reached the rule engine."""
        err = agent_toolkit_paths.LayoutError("bad pointer")
        with mock.patch.object(backlog_claim_lookup, "layout_error", return_value=err):
            _, write_code = self._run(
                [
                    "--harness",
                    "pi",
                    "--tool",
                    "Write",
                    "--cwd",
                    "/wt",
                    "--path",
                    "/wt/a.py",
                ]
            )
            _, bash_code = self._run(
                [
                    "--harness",
                    "pi",
                    "--tool",
                    "Bash",
                    "--cwd",
                    "/wt",
                    "--command",
                    "ls",
                ]
            )
        self.assertEqual((write_code, bash_code), (0, 0))
        write_record, bash_record = self._records()
        self.assertEqual(write_record["harness"], "pi")
        self.assertEqual(write_record["tool"], "write")
        self.assertEqual(write_record["target"], "/wt/a.py")
        self.assertEqual(write_record["rule"], "layout-error")
        self.assertEqual(bash_record["tool"], "bash")
        self.assertEqual(bash_record["target"], "ls")

    def test_each_invocation_appends_exactly_one_line(self) -> None:
        payload = json.dumps(
            {
                "cwd": "/repo",
                "tool_name": "Bash",
                "tool_input": {"command": "git commit"},
            }
        )
        with mock.patch.object(
            guard_rails, "evaluate", return_value=guard_rails.Verdict("allow")
        ):
            self._run(["--harness", "claude"], payload)
            self._run(["--harness", "claude"], payload)
        self.assertEqual(len(self._records()), 2)

    def test_audit_write_failure_never_breaks_the_guard(self) -> None:
        # A directory where the log file should be makes append_jsonl's
        # open fail; the guard must still deliver its verdict unchanged.
        self.log_path.mkdir(parents=True)
        with (
            mock.patch.object(
                guard_rails, "evaluate", return_value=guard_rails.Verdict("allow")
            ),
        ):
            payload = json.dumps(
                {
                    "cwd": "/repo",
                    "tool_name": "Bash",
                    "tool_input": {"command": "git commit"},
                }
            )
            out, code = self._run(["--harness", "claude"], payload)
        self.assertEqual(code, 0)
        self.assertIn("hookSpecificOutput", out)


class LayoutErrorTests(unittest.TestCase):
    """Layout errors in hook modules must emit a blocking verdict."""

    def test_guard_module_layout_error_blocks_via_main(self) -> None:
        err = agent_toolkit_paths.LayoutError("bad pointer")
        with mock.patch.object(agent_toolkit_paths, "path_for", side_effect=err):
            out, code = MainTests()._run(
                ["--harness", "claude"],
                json.dumps(
                    {
                        "cwd": "/repo",
                        "tool_name": "Edit",
                        "tool_input": {"file_path": "/repo/a.py"},
                    }
                ),
            )
        self.assertEqual(code, 0)
        parsed = json.loads(out)
        self.assertEqual(parsed["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("bad pointer", parsed["hookSpecificOutput"]["permissionDecisionReason"])

    def test_claim_lookup_layout_error_blocks_via_main(self) -> None:
        err = agent_toolkit_paths.LayoutError("bad pointer")
        with mock.patch.object(backlog_claim_lookup, "layout_error", return_value=err):
            out, code = MainTests()._run(
                ["--harness", "claude"],
                json.dumps(
                    {
                        "cwd": "/repo",
                        "tool_name": "Edit",
                        "tool_input": {"file_path": "/repo/a.py"},
                    }
                ),
            )
        self.assertEqual(code, 0)
        parsed = json.loads(out)
        self.assertEqual(parsed["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("bad pointer", parsed["hookSpecificOutput"]["permissionDecisionReason"])

    def test_layout_error_raised_by_claims_becomes_blocking_verdict(self) -> None:
        class BrokenLookup:
            def in_progress_items(self) -> list[dict]:
                raise agent_toolkit_paths.LayoutError("store unreadable")

            def ready_items(self, prefix: str | None = None) -> list[dict]:
                return []

            def claim_info(self, slug: str) -> object:
                return None

        info = guard_rails.RepoInfo(
            toplevel="/repo",
            common_dir="/repo/.git",
            is_worktree=False,
            is_bare=False,
            branch="feature",
        )
        with mock.patch.object(guard_rails, "repo_info", return_value=info):
            req = guard_rails.Request(tool="write", cwd="/repo", path="/repo/a.py")
            verdict = guard_rails.evaluate(req, BrokenLookup())
        self.assertEqual(verdict.decision, "deny")
        self.assertIn("store unreadable", verdict.reason)

    def test_layout_error_main_harness_blocks_and_skips_audit(self) -> None:
        err = agent_toolkit_paths.LayoutError("bad pointer")
        with mock.patch.object(agent_toolkit_paths, "path_for", side_effect=err):
            out, code = MainTests()._run(
                ["--harness", "claude"],
                json.dumps(
                    {
                        "cwd": "/repo",
                        "tool_name": "Edit",
                        "tool_input": {"file_path": "/repo/a.py"},
                    }
                ),
            )
        self.assertEqual(code, 0)
        parsed = json.loads(out)
        self.assertEqual(parsed["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("bad pointer", parsed["hookSpecificOutput"]["permissionDecisionReason"])

    def test_layout_error_reason_reaches_copilots_stderr_only(self) -> None:
        """Copilot honours the exit code and surfaces neither stream today; the
        reason is emitted on the chance a later release does. Claude's JSON
        already carries its own copy, so it gets no stderr line."""
        err = agent_toolkit_paths.LayoutError("bad pointer")
        copilot = json.dumps(
            {"toolName": "edit", "toolArgs": json.dumps({"path": "/repo/a.py"})}
        )
        with mock.patch.object(backlog_claim_lookup, "layout_error", return_value=err):
            out, stderr, code = MainTests()._run_capturing(
                ["--harness", "copilot"], copilot
            )
        self.assertEqual(code, 2)
        self.assertEqual(stderr, "bad pointer\n")
        self.assertEqual(json.loads(out)["decision"], "deny")
        claude = json.dumps(
            {
                "cwd": "/repo",
                "tool_name": "Edit",
                "tool_input": {"file_path": "/repo/a.py"},
            }
        )
        with mock.patch.object(backlog_claim_lookup, "layout_error", return_value=err):
            _, stderr, code = MainTests()._run_capturing(
                ["--harness", "claude"], claude
            )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")

    def test_layout_error_bypassed_when_guard_rails_off(self) -> None:
        err = agent_toolkit_paths.LayoutError("bad pointer")
        with (
            mock.patch.dict(os.environ, {"GUARD_RAILS_OFF": "1"}),
            mock.patch.object(agent_toolkit_paths, "path_for", side_effect=err),
        ):
            req = guard_rails.Request(tool="write", cwd="/repo", path="/repo/a.py")
            verdict = guard_rails.evaluate(req, FakeLookup())
        self.assertEqual(verdict.decision, "allow")


class AuditRecordTests(unittest.TestCase):
    def test_worker_fields_only_in_worker_rows(self) -> None:
        with mock.patch.dict(os.environ, {"AGENT_TOOLKIT_WORKER": "atk-w1"}):
            worker = guard_rails._audit_record("pi", "bash", "ls", "worker-guard-error", "deny")
            worker2 = guard_rails._audit_record("pi", "bash", "ls", "worker-guard-error", "deny")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_TOOLKIT_WORKER", None)
            interactive = guard_rails._audit_record("pi", "bash", "ls", "default-allow", "allow")
        self.assertEqual(worker["worker"], "atk-w1")
        self.assertRegex(worker["nonce"], r"^[0-9a-f]{32}$")
        self.assertNotEqual(worker["nonce"], worker2["nonce"])
        self.assertNotIn("worker", interactive)
        self.assertNotIn("nonce", interactive)


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
