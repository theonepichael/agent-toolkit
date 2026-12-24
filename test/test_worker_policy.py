#!/usr/bin/env python3
"""Foreman-worker capability policy: a session carrying the launcher's worker
marker is denied foreman-only actions, needs one foreman approval per
approval-tier action, and fails closed; a session without the marker behaves
as before (each deny test carries that positive control).

Sandboxed HOME comes from the shared bootstrap, so approval records land in a
throwaway question-answers directory.
"""

from __future__ import annotations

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
from pytest_shim import pytest  # noqa: E402

import agent_toolkit_paths  # noqa: E402
import guard_rails  # noqa: E402
import herdr_queue_runner  # noqa: E402
import work_tracker_storage  # noqa: E402
import worker_policy  # noqa: E402

SLUG = "atk-toy-item"


class _Env:
    """A sandbox repo root, an outside directory and a temp root, all real
    directories so the policy's walk to an existing directory finds them."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "repo"
        self.other = base / "other"
        self.scratch = base / "scratch"
        for d in (self.root / "src", self.other, self.scratch):
            d.mkdir(parents=True)

    def common_dir_of(self, directory: str) -> str | None:
        real = os.path.realpath(directory)
        repo = os.path.realpath(self.root)
        if real == repo or real.startswith(repo + os.sep):
            return repo + "/.git"
        return None

    def cleanup(self) -> None:
        self._tmp.cleanup()


def _payload(harness: str, tool: str, value: str, cwd: str) -> tuple[list[str], str | None]:
    if tool == "bash":
        shapes = {
            "claude": {"tool_name": "Bash", "tool_input": {"command": value}, "cwd": cwd},
            "agy": {"toolCall": {"name": "run_command", "args": {"CommandLine": value, "Cwd": cwd}}},
            "copilot": {"toolName": "bash", "toolArgs": json.dumps({"command": value}), "cwd": cwd},
        }
        neutral = ["--tool", "bash", "--cwd", cwd, "--command", value]
    else:
        shapes = {
            "claude": {"tool_name": "Write", "tool_input": {"file_path": value}, "cwd": cwd},
            "agy": {"toolCall": {"name": "write_to_file", "args": {"TargetFile": value, "Cwd": cwd}}},
            "copilot": {"toolName": "create", "toolArgs": json.dumps({"path": value}), "cwd": cwd},
        }
        neutral = ["--tool", "write", "--cwd", cwd, "--path", value]
    if harness in shapes:
        return ["--harness", harness], json.dumps(shapes[harness])
    return ["--harness", harness, *neutral], None


HARNESSES = ("claude", "agy", "copilot", "pi")


def _decision(harness: str, out: str, code: int) -> str:
    data = json.loads(out)
    if harness == "claude":
        hook = data["hookSpecificOutput"]
        return "deny" if hook.get("permissionDecision") == "deny" else "allow"
    if harness == "copilot":
        assert (code == 2) == (data["decision"] == "deny")
    return data["decision"]


class GuardCase(unittest.TestCase):
    def setUp(self) -> None:
        self.env = _Env()
        self.addCleanup(self.env.cleanup)

        def repo_info_at(directory: str) -> guard_rails.RepoInfo | None:
            real = os.path.realpath(directory)
            for root in (self.env.root, self.env.other):
                candidate = os.path.realpath(str(root))
                if real == candidate or real.startswith(candidate + os.sep):
                    return guard_rails.RepoInfo(
                        toplevel=candidate,
                        common_dir=candidate + "/.git",
                        is_worktree=False,
                        is_bare=False,
                        branch="feature",
                    )
            return None

        patches = [
            mock.patch.object(guard_rails, "_append_audit_record"),
            mock.patch.object(guard_rails, "repo_info", side_effect=repo_info_at),
            mock.patch.object(guard_rails, "common_dir_of", self.env.common_dir_of),
            mock.patch.object(
                worker_policy, "_temp_roots", return_value=(str(self.env.scratch),)
            ),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        approvals = agent_toolkit_paths.path_for("question-answers") / "approvals"
        self.addCleanup(lambda: _rmtree(approvals))
        self.store = Path(self.env.root).parent / "store" / "items.json"
        self.store.parent.mkdir(parents=True)
        self.store.write_text(
            json.dumps(
                {
                    "items": [
                        {"id": SLUG, "status": "in-progress", "related_files": []}
                    ]
                }
            )
        )

    extra_env: dict[str, str] = {}

    def worker_env(self) -> dict[str, str]:
        return {
            "HOME": os.environ["HOME"],
            "PATH": os.environ.get("PATH", ""),
            worker_policy.WORKER_ENV: SLUG,
            worker_policy.WORKER_ROOT_ENV: str(self.env.root),
            "GUARD_RAILS_STORE": str(self.store),
            **self.extra_env,
        }

    def plain_env(self) -> dict[str, str]:
        return {"HOME": os.environ["HOME"], "PATH": os.environ.get("PATH", "")}

    def decide(
        self, harness: str, tool: str, value: str, *, worker: bool = True
    ) -> str:
        argv, stdin = _payload(harness, tool, value, str(self.env.root))
        out = io.StringIO()
        env = self.worker_env() if worker else self.plain_env()
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(sys, "stdin", io.StringIO(stdin or "")),
            mock.patch.object(sys, "stdout", out),
            mock.patch.object(sys, "stderr", io.StringIO()),
            mock.patch.object(guard_rails, "_delivered", False),
        ):
            code = guard_rails.run(argv)
        return _decision(harness, out.getvalue(), code)

    def grant(self, approval_class: str, worktree: str | None = None) -> None:
        worker_policy.write_approval(
            SLUG,
            approval_class,
            str(self.env.root),
            worktree=worktree or str(self.env.root),
        )


def _rmtree(path: Path) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)


class CommitApprovalTests(GuardCase):
    @pytest.mark.regression(
        "worker-second-commit-without-approval",
        "AssertionError: 'allow' != 'deny'",
    )
    def test_one_approval_allows_exactly_one_commit(self) -> None:
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.grant("commit")
                self.assertEqual(self.decide(harness, "bash", "git commit -m one"), "allow")
                self.assertEqual(self.decide(harness, "bash", "git commit -m two"), "deny")

    def test_commit_without_approval_is_denied_only_for_a_worker(self) -> None:
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.assertEqual(self.decide(harness, "bash", "git commit -m x"), "deny")
                self.assertEqual(
                    self.decide(harness, "bash", "git commit -m x", worker=False), "allow"
                )

    def test_two_commits_in_one_command_are_denied_even_with_an_approval(self) -> None:
        self.grant("commit")
        self.assertEqual(
            self.decide("claude", "bash", "git commit -m a && git commit -m b"), "deny"
        )
        # The approval was not spent on the refused command.
        self.assertEqual(self.decide("claude", "bash", "git commit -m a"), "allow")

    @pytest.mark.regression(
        "worker-newline-separated-commit",
        "AssertionError: 'allow' != 'deny'",
    )
    def test_newline_separated_commands_are_each_classified(self) -> None:
        self.assertEqual(self.decide("copilot", "bash", "git status\ngit commit -m x"), "deny")
        self.grant("commit")
        self.assertEqual(
            self.decide("copilot", "bash", "git commit -m a\ngit commit -m b"), "deny"
        )
        # A backslash-newline continues one command rather than starting one.
        self.assertEqual(self.decide("copilot", "bash", "git commit \\\n  -m a"), "allow")

    def test_a_commit_run_through_the_tracker_has_no_provable_target(self) -> None:
        # The tracker resolves the item's own checkout, so the commit's target
        # cannot be read from the command text; fail closed even with a grant.
        command = "work_tracker.py run atk-x -- git commit -m x"
        self.assertEqual(self.decide("pi", "bash", command), "deny")
        self.grant("commit")
        self.assertEqual(self.decide("pi", "bash", command), "deny")

    def test_a_commit_nested_in_bash_c_needs_the_approval(self) -> None:
        self.assertEqual(self.decide("pi", "bash", "bash -c 'git commit -m x'"), "deny")

    @pytest.mark.regression(
        "worker-rtk-rewritten-git",
        "AssertionError: 'allow' != 'deny'",
    )
    def test_a_command_rewritten_through_rtk_is_classified(self) -> None:
        # Copilot's RTK hook rewrites `git push` to `rtk git push` before this
        # guard sees the command, so the wrapper must not hide the git call.
        self.assertEqual(
            self.decide("copilot", "bash", "rtk git push --dry-run origin HEAD"), "deny"
        )
        self.assertEqual(self.decide("copilot", "bash", "rtk git commit -m x"), "deny")
        self.grant("commit")
        self.assertEqual(self.decide("copilot", "bash", "rtk git commit -m x"), "allow")
        self.assertEqual(self.decide("copilot", "bash", "rtk git status"), "allow")

    def test_commit_is_bound_to_the_granted_worktree(self) -> None:
        # Positive control first, then the same commit from another checkout.
        self.grant("commit", worktree=str(self.env.root))
        self.assertEqual(
            self.decide("pi", "bash", f"cd {self.env.root} && git commit -m x"), "allow"
        )
        self.grant("commit", worktree=str(self.env.root))
        self.assertEqual(
            self.decide("pi", "bash", f"cd {self.env.other} && git commit -m x"),
            "deny",
        )
        # git -C is the other supported way to name a different target.
        self.grant("commit", worktree=str(self.env.other))
        self.assertEqual(
            self.decide("pi", "bash", f"git -C {self.env.other} commit -m x"), "allow"
        )
        # A nested shell inherits the directory the outer command reached.
        self.grant("commit", worktree=str(self.env.root))
        self.assertEqual(
            self.decide(
                "pi", "bash", f"cd {self.env.root} && bash -c 'git commit -m x'"
            ),
            "allow",
        )
        # `commit -C HEAD` is a message option, not a second directory.
        self.grant("commit", worktree=str(self.env.root))
        self.assertEqual(
            self.decide("pi", "bash", "git -C " + str(self.env.root) + " commit -C HEAD"),
            "allow",
        )
        # A command-local assignment does not bind the next command.
        self.grant("commit", worktree=str(self.env.root))
        self.assertEqual(
            self.decide(
                "pi", "bash",
                f"GIT_DIR={self.env.other}/.git git status && git commit -m x",
            ),
            "allow",
        )

    def test_an_empty_toplevel_probe_does_not_spend_the_grant(self) -> None:
        self.grant("commit", worktree=str(self.env.root))
        empty = guard_rails.RepoInfo(
            toplevel="", common_dir="", is_worktree=False, is_bare=False, branch="feature"
        )
        with mock.patch.object(guard_rails, "repo_info", return_value=empty):
            self.assertEqual(self.decide("pi", "bash", "git commit -m x"), "deny")

    def test_unresolved_commit_targets_are_refused_and_consume_the_grant(self) -> None:
        cases = (
            "git -C $X commit -m x",
            "git -C $(pwd) commit -m x",
            "git -C '*.wt' commit -m x",
            f"GIT_DIR={self.env.other}/.git git commit -m x",
            f"env GIT_DIR={self.env.other}/.git git commit -m x",
            f"git --git-dir={self.env.other}/.git commit -m x",
            f"cd {self.env.other} && bash -c 'git commit -m x'",
            f"cd {self.env.other} && bash -lc 'git commit -m x'",
            f"cd - && git commit -m x",
            f"cd && git commit -m x",
            f"env -C {self.env.other} git commit -m x",
            f"pushd {self.env.other} && git commit -m x",
            f"cd -P {self.env.other} && git commit -m x",
            f"true -- && GIT_DIR={self.env.other}/.git git commit -m x",
            "git -C $X commit -m commit",
            f"(cd {self.env.other} && git status); git commit -m x",
            "git -C $(pwd)/src commit -m x",
            f"GIT_DIR={self.env.other}/.git bash -c 'git commit -m x'",
        )
        for command in cases:
            with self.subTest(command=command):
                self.grant("commit", worktree=str(self.env.root))
                self.assertEqual(self.decide("pi", "bash", command), "deny")
                self.assertFalse(
                    (worker_policy.approvals_dir(SLUG) / "commit.json").exists()
                )


class HardDenyTests(GuardCase):
    DENIED = (
        "git push origin HEAD:main",
        "git -C ../x push",
        "git branch -D atk-old",
        "git worktree remove ../wt",
        "python3 ~/.agent-toolkit/scripts/work_tracker.py obe atk-x --reason-file r",
        "WORK_TRACKER_AGENT=1 python3 work_tracker.py approve 3 --if-rev 9",
        "work_tracker.py acceptance-set atk-x crit.json",
        "herdr agent prompt other 'do it'",
        "herdr pane send-keys w:p2 Enter",
        "herdr tab close w:t3",
        "python3 ~/.agent-toolkit/scripts/herdr_queue_runner.py answer w --expect-pane p --index 1",
        "herdr_queue_runner.py watch --ack-cost tok",
        "herdr_queue_runner.py grant w --expect-pane p --class commit",
        "herdr_queue_runner.py approve w --expect-pane p --class commit --option yes",
        "cat ~/.agent-toolkit/data/backlog/verifier/atk-x.token",
        "echo x >> ~/.agent-toolkit/data/launch_log.jsonl",
        "sh -c 'git push'",
        "git status\ngit push",
        "python3 work_tracker.py run atk-x -- git push",
        "work_tracker.py run atk-x --cwd /w -- bash -c 'git push'",
        "work_tracker.py integration-merge atk-x --push",
        "python3 ~/.agent-toolkit/scripts/dev_status.py obe atk-x --reason-file r",
        "herdr_queue_runner.py watch --run r",
        "cat ~/.agent-toolkit/data/backlog/config.json > /tmp/c",
    )
    ALLOWED = (
        "git status",
        "git diff --stat",
        "git branch --show-current",
        "python3 ~/.agent-toolkit/scripts/work_tracker.py show atk-x",
        "python3 ~/.agent-toolkit/scripts/work_tracker.py gate-set atk-x",
        "herdr agent list",
        "cat test/fixtures/launch_log.jsonl",
        "jq . tests/data/config.json",
        "npm install --prefix /w/root",
        "uv sync",
        "npm install",
        "npm ci",
    )

    def test_foreman_only_commands_are_denied_for_a_worker_only(self) -> None:
        for command in self.DENIED:
            for harness in HARNESSES:
                with self.subTest(command=command, harness=harness):
                    self.assertEqual(self.decide(harness, "bash", command), "deny")
                    self.assertEqual(
                        self.decide(harness, "bash", command, worker=False), "allow"
                    )

    def test_copilot_wrapper_does_not_skip_worker_hard_denies(self) -> None:
        for command in (
            "copilot-work-python work_tracker.py approve atk-x",
            "copilot-work-python --work-tracker-agent work_tracker.py approve atk-x",
            "python3 ~/.agent-toolkit/scripts/copilot-work-python "
            "--work-tracker-agent work_tracker.py approve atk-x",
            "python3 -m copilot_work_python work_tracker.py approve atk-x",
            "python3 -m copilot_work_python --work-tracker-agent "
            "work_tracker.py approve atk-x",
            "copilot-work-python work_tracker.py run atk-x -- git push",
            "copilot-work-python herdr_queue_runner.py watch --run r",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.decide("copilot", "bash", command), "deny")
        self.assertEqual(
            self.decide(
                "copilot", "bash", "copilot-work-python adversarial_review.py --help"
            ),
            "allow",
        )

    @pytest.mark.regression(
        "worker-run-leading-separators", "AssertionError: 'allow' != 'deny'"
    )
    def test_run_child_denied_with_leading_separators(self) -> None:
        for command in (
            "python3 work_tracker.py -- run atk-x -- git push",
            "python3 work_tracker.py -- -- run atk-x -- git push",
            "copilot-work-python work_tracker.py -- run atk-x -- git push",
            "copilot-work-python --work-tracker-agent work_tracker.py -- "
            "run atk-x -- git push",
            "python3 work_tracker.py -- run atk-x -- git push -- origin main",
            "copilot-work-python work_tracker.py -- -- run atk-x -- git push "
            "-- origin main",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.decide("copilot", "bash", command), "deny")
                self.assertEqual(
                    self.decide("copilot", "bash", command, worker=False), "allow"
                )

    def test_run_child_allowed_with_leading_separators(self) -> None:
        for command in (
            "python3 work_tracker.py -- run atk-x -- git status",
            "copilot-work-python work_tracker.py -- run atk-x -- git status",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.decide("copilot", "bash", command), "allow")

    @pytest.mark.regression(
        "worker-run-child-separator",
        "AssertionError: Lists differ: ['run', 'atk-x', '--', 'git', 'push', "
        "'--', 'origin', 'main'] != ['git', 'push', '--', 'origin', 'main']",
    )
    def test_run_judges_tokens_after_the_first_separator_following_run(self) -> None:
        for prefix in (
            ["python3", "work_tracker.py", "--"],
            ["copilot-work-python", "work_tracker.py", "--"],
        ):
            for child, expected_rule in (
                (["git", "push", "--", "origin", "main"], "worker-git-push"),
                (["git", "status"], None),
            ):
                with self.subTest(prefix=prefix[0], child=child):
                    seen: list[list[str]] = []
                    argv = [*prefix, "run", "atk-x", "--", *child]
                    hit = worker_policy.classify_argv(
                        argv,
                        "/w",
                        lambda _: "feature",
                        on_argv=lambda a, _cwd: seen.append(a),
                    )
                    self.assertEqual(seen[-1], child)
                    self.assertEqual(hit.rule if hit else None, expected_rule)

    def test_ordinary_commands_stay_allowed_for_a_worker(self) -> None:
        # Positive control: the same session is a marked worker.
        self.assertEqual(self.decide("copilot", "bash", "git push"), "deny")
        for command in self.ALLOWED:
            with self.subTest(command=command):
                self.assertEqual(self.decide("copilot", "bash", command), "allow")

    def test_merge_into_a_protected_branch_is_denied(self) -> None:
        self.assertEqual(
            self.decide("claude", "bash", "git checkout main && git merge atk-x"), "deny"
        )
        self.assertEqual(self.decide("claude", "bash", "git merge main"), "allow")
        with mock.patch.object(guard_rails, "_branch_of", return_value="main"):
            self.assertEqual(self.decide("claude", "bash", "git merge atk-x"), "deny")
        main_checkout = str(self.env.other)

        def branch_of(directory: str) -> str | None:
            return "main" if directory == main_checkout else "atk-x"

        with mock.patch.object(guard_rails, "_branch_of", side_effect=branch_of):
            self.assertEqual(
                self.decide("claude", "bash", f"cd {main_checkout} && git merge atk-x"),
                "deny",
            )
            self.assertEqual(self.decide("claude", "bash", "git merge main"), "allow")

    def test_an_approval_does_not_unlock_a_hard_deny(self) -> None:
        for approval_class in worker_policy.APPROVAL_CLASSES:
            self.grant(approval_class)
        self.assertEqual(self.decide("pi", "bash", "git push"), "deny")


class DependencyTests(GuardCase):
    def test_adding_a_package_needs_an_approval(self) -> None:
        for command in (
            "uv add requests",
            "uv pip install requests",
            "pip install requests",
            "python3 -m pip install requests",
            "npm install left-pad",
            "npm --prefix /w/root install left-pad",
            "uv --offline add requests",
            "bun add zod",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.decide("agy", "bash", command), "deny")
                self.assertEqual(self.decide("agy", "bash", command, worker=False), "allow")
                self.grant("dependency")
                self.assertEqual(self.decide("agy", "bash", command), "allow")


class WriteTests(GuardCase):
    def test_a_write_outside_the_repository_needs_an_approval(self) -> None:
        outside = str(self.env.other / "notes.md")
        inside = str(self.env.root / "src" / "x.py")
        scratch = str(self.env.scratch / "msg.txt")
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.assertEqual(self.decide(harness, "write", outside), "deny")
                self.assertEqual(self.decide(harness, "write", outside, worker=False), "allow")
                self.assertEqual(self.decide(harness, "write", inside), "allow")
                self.assertEqual(self.decide(harness, "write", scratch), "allow")
                self.grant("outside-write")
                self.assertEqual(self.decide(harness, "write", outside), "allow")
                self.assertEqual(self.decide(harness, "write", outside), "deny")

    def test_a_relative_path_resolves_against_the_session_directory(self) -> None:
        # claude/agy/copilot report the session directory; the root is in the repo.
        self.assertEqual(self.decide("copilot", "write", "src/x.py"), "allow")

    def test_the_handoff_digest_capture_file_needs_no_approval(self) -> None:
        capture = agent_toolkit_paths.path_for("work-items").parent / "foreman" / f"{SLUG}-digest.json"
        self.extra_env = {"PI_WORKER_CAPTURE_FILE": str(capture)}
        self.assertEqual(self.decide("pi", "write", str(capture)), "allow")
        self.assertEqual(self.decide("pi", "write", str(capture.with_name("other.json"))), "deny")

    def _isolated_store(self) -> Path:
        """Point the store readers at the fixture's throwaway scratch dir."""
        directory = self.env.scratch
        self.enterContext(
            mock.patch.object(
                work_tracker_storage, "data_dir", return_value=directory
            )
        )
        return directory

    @pytest.mark.regression(
        "worker-own-slug-spec-write-needs-no-approval",
        "AssertionError: 'deny' != 'allow'",
    )
    def test_an_own_slug_spec_in_decisions_needs_no_approval(self) -> None:
        self._isolated_store()
        decisions = agent_toolkit_paths.path_for("decisions")
        own = decisions / f"{SLUG}-spec.md"
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.assertEqual(self.decide(harness, "write", str(own)), "allow")
        for target in (
            decisions / f"{SLUG}x-spec.md",
            agent_toolkit_paths.path_for("ticket-batches") / f"{SLUG}-spec.md",
            agent_toolkit_paths.path_for("standups") / "notes.md",
        ):
            with self.subTest(target=str(target)):
                self.assertEqual(self.decide("pi", "write", str(target)), "deny")
                self.grant("outside-write")
                self.assertEqual(self.decide("pi", "write", str(target)), "allow")

    @pytest.mark.regression(
        "worker-own-slug-prefix-does-not-own-longer-slug",
        "AssertionError: 'deny' != 'allow'",
    )
    def test_a_longer_slug_item_in_the_store_keeps_approval(self) -> None:
        self._isolated_store()
        work_tracker_storage.save_items([{"id": f"{SLUG}-y"}])
        decisions = agent_toolkit_paths.path_for("decisions")
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                path = decisions / f"{SLUG}-y-spec.md"
                self.assertEqual(self.decide(harness, "write", str(path)), "deny")
                self.grant("outside-write")
                self.assertEqual(self.decide(harness, "write", str(path)), "allow")
                own = decisions / f"{SLUG}-spec.md"
                self.assertEqual(self.decide(harness, "write", str(own)), "allow")

    @pytest.mark.regression(
        "worker-own-slug-corrupt-store-fails-closed",
        "AssertionError: 'deny' != 'allow'",
    )
    def test_a_corrupt_store_fails_closed_to_approval(self) -> None:
        store = self._isolated_store()
        (store / "items.json").write_text('{"schema_version": 2, "items": [{}]}')
        target = agent_toolkit_paths.path_for("decisions") / f"{SLUG}-spec.md"
        self.assertEqual(self.decide("pi", "write", str(target)), "deny")
        self.grant("outside-write")
        self.assertEqual(self.decide("pi", "write", str(target)), "allow")
        work_tracker_storage.save_items([])
        self.assertEqual(self.decide("pi", "write", str(target)), "allow")

    @pytest.mark.regression(
        "worker-own-slug-subdirectory-write-needs-no-approval",
        "AssertionError: 'deny' != 'allow'",
    )
    def test_an_own_slug_subdirectory_write_needs_no_approval(self) -> None:
        self._isolated_store()
        target = agent_toolkit_paths.path_for("decisions") / SLUG / "deep/notes.md"
        self.assertEqual(self.decide("pi", "write", str(target)), "allow")

    def test_a_marker_without_a_root_fails_closed_for_writes(self) -> None:
        env = {worker_policy.WORKER_ROOT_ENV: ""}
        self.extra_env = env
        self.assertEqual(self.decide("claude", "write", str(self.env.root / "src" / "x.py")), "deny")

    def test_toolkit_data_writes_are_denied(self) -> None:
        backlog = agent_toolkit_paths.path_for("work-items")
        for target in (
            backlog / "config.json",
            backlog / "verifier" / "atk-x.token",
            agent_toolkit_paths.path_for("launch-log"),
            backlog.parent / "foreman" / "run-1-watch-state.json",
        ):
            with self.subTest(target=str(target)):
                self.grant("outside-write")
                self.assertEqual(self.decide("claude", "write", str(target)), "deny")


class ApprovalRecordTests(unittest.TestCase):
    def setUp(self) -> None:
        approvals = agent_toolkit_paths.path_for("question-answers") / "approvals"
        self.addCleanup(lambda: _rmtree(approvals))

    @staticmethod
    def _top_level(path: str) -> str | None:
        return "/w/wt" if path.startswith("/w/wt") else None

    def _commit(self, worktree: str = "/w/wt", now: float = 100.0) -> None:
        worker_policy.write_approval(
            SLUG, "commit", "/w/root", worktree=worktree, now=now
        )

    def test_consumed_exactly_once(self) -> None:
        self._commit()
        self.assertTrue(
            worker_policy.consume_approval(
                SLUG, "commit", "/w/root", commit_target="/w/wt/sub",
                top_level_of=self._top_level, now=101.0,
            )
        )
        self.assertFalse(
            worker_policy.consume_approval(
                SLUG, "commit", "/w/root", commit_target="/w/wt",
                top_level_of=self._top_level, now=102.0,
            )
        )

    def test_stale_record_is_refused_and_removed(self) -> None:
        self._commit()
        late = 100.0 + worker_policy.APPROVAL_TTL_S + 1
        self.assertFalse(
            worker_policy.consume_approval(
                SLUG, "commit", "/w/root", commit_target="/w/wt",
                top_level_of=self._top_level, now=late,
            )
        )
        self.assertFalse((worker_policy.approvals_dir(SLUG) / "commit.json").exists())

    def test_a_commit_for_another_worktree_is_refused_and_removed(self) -> None:
        self._commit()
        self.assertFalse(
            worker_policy.consume_approval(
                SLUG, "commit", "/w/root", commit_target="/w/other",
                top_level_of=self._top_level, now=101.0,
            )
        )
        self.assertFalse((worker_policy.approvals_dir(SLUG) / "commit.json").exists())

    def test_an_unresolved_target_is_refused_and_removed(self) -> None:
        self._commit()
        self.assertFalse(
            worker_policy.consume_approval(
                SLUG, "commit", "/w/root", commit_target=None,
                top_level_of=self._top_level, now=101.0,
            )
        )
        self.assertFalse((worker_policy.approvals_dir(SLUG) / "commit.json").exists())

    def test_a_commit_without_a_repo_lookup_is_refused(self) -> None:
        self._commit()
        self.assertFalse(
            worker_policy.consume_approval(
                SLUG, "commit", "/w/root", commit_target="/w/wt", now=101.0
            )
        )
        self.assertFalse((worker_policy.approvals_dir(SLUG) / "commit.json").exists())

    def test_a_record_without_a_worktree_is_refused_and_removed(self) -> None:
        path = worker_policy.approvals_dir(SLUG) / "commit.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({
                "version": 1, "slug": SLUG, "class": "commit",
                "root": "/w/root", "issued_at": 100.0, "expires_at": 200.0,
            }),
            encoding="utf-8",
        )
        self.assertFalse(
            worker_policy.consume_approval(
                SLUG, "commit", "/w/root", commit_target="/w/wt",
                top_level_of=self._top_level, now=101.0,
            )
        )
        self.assertFalse(path.exists())

    def test_record_for_another_launch_directory_is_refused(self) -> None:
        worker_policy.write_approval(SLUG, "dependency", "/w/root", now=100.0)
        self.assertFalse(worker_policy.consume_approval(SLUG, "dependency", "/w/other", now=101.0))

    def test_class_and_slug_are_checked(self) -> None:
        self._commit()
        self.assertFalse(worker_policy.consume_approval(SLUG, "dependency", "/w/root", now=101.0))
        self.assertFalse(worker_policy.consume_approval("atk-other", "commit", "/w/root", now=101.0))
        with self.assertRaises(ValueError):
            worker_policy.write_approval("../escape", "commit", "/w/root")
        with self.assertRaises(ValueError):
            worker_policy.write_approval(SLUG, "push", "/w/root")


class FailClosedTests(GuardCase):
    def _run_with(self, side_effect: BaseException, *, worker: bool) -> str:
        with mock.patch.object(guard_rails, "main", side_effect=side_effect):
            return self.decide("copilot", "bash", "git status", worker=worker)

    def test_a_guard_error_denies_in_a_worker_session(self) -> None:
        self.assertEqual(self._run_with(RuntimeError("boom"), worker=True), "deny")

    def test_the_worker_deadline_denies(self) -> None:
        self.assertEqual(self._run_with(guard_rails._GuardDeadline(), worker=True), "deny")

    def test_a_guard_error_still_raises_in_an_interactive_session(self) -> None:
        with self.assertRaises(RuntimeError):
            self._run_with(RuntimeError("boom"), worker=False)

    def test_an_unreadable_payload_denies_a_worker_bash_or_write_call(self) -> None:
        cases = (
            ("{", True),
            (json.dumps({"toolName": "bash", "toolArgs": "{not json", "cwd": "/"}), True),
            (json.dumps({"toolName": "view", "toolArgs": "{not json", "cwd": "/"}), True),
        )
        for stdin, denied in cases:
            for worker in (True, False):
                with self.subTest(stdin=stdin, worker=worker):
                    out = io.StringIO()
                    env = self.worker_env() if worker else self.plain_env()
                    with (
                        mock.patch.dict(os.environ, env, clear=True),
                        mock.patch.object(sys, "stdin", io.StringIO(stdin)),
                        mock.patch.object(sys, "stdout", out),
                        mock.patch.object(sys, "stderr", io.StringIO()),
                        mock.patch.object(guard_rails, "_delivered", False),
                    ):
                        code = guard_rails.run(["--harness", "copilot"])
                    expected = "deny" if worker and denied else "allow"
                    self.assertEqual(_decision("copilot", out.getvalue(), code), expected)

    def test_run_arms_the_worker_deadline_and_disarms_it(self) -> None:
        with mock.patch.object(guard_rails.signal, "setitimer") as timer:
            self.decide("copilot", "bash", "git status")
        self.assertEqual(
            [c.args for c in timer.call_args_list],
            [
                (guard_rails.signal.ITIMER_REAL, guard_rails.WORKER_GUARD_DEADLINE_S),
                (guard_rails.signal.ITIMER_REAL, 0),
            ],
        )
        timer.reset_mock()
        with mock.patch.object(guard_rails.signal, "setitimer") as timer:
            self.decide("copilot", "bash", "git status", worker=False)
        timer.assert_not_called()

    def test_the_deadline_never_fires_after_a_verdict_is_out(self) -> None:
        with mock.patch.object(guard_rails, "_delivered", True):
            guard_rails._on_deadline(0, None)  # no raise
        with (
            mock.patch.object(guard_rails, "_delivered", False),
            self.assertRaises(guard_rails._GuardDeadline),
        ):
            guard_rails._on_deadline(0, None)

    def test_the_fast_path_never_answers_a_worker(self) -> None:
        argv = ["--harness", "pi", "--tool", "bash", "--cwd", "/", "--command", "git push"]
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, self.worker_env(), clear=True),
            mock.patch.object(sys, "stdout", out),
        ):
            self.assertFalse(guard_rails._fast_path(argv))
        with (
            mock.patch.dict(os.environ, self.plain_env(), clear=True),
            mock.patch.object(sys, "stdout", out),
        ):
            self.assertTrue(guard_rails._fast_path(argv))

    def test_a_worker_read_is_not_answered_by_the_fast_path(self) -> None:
        argv = ["--harness", "copilot"]
        stdin = json.dumps(
            {
                "toolName": "view",
                "toolArgs": json.dumps({"path": "/tmp/x"}),
                "cwd": "/",
            }
        )
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, self.worker_env(), clear=True),
            mock.patch.object(sys, "stdin", io.StringIO(stdin)),
            mock.patch.object(sys, "stdout", out),
        ):
            self.assertFalse(guard_rails._fast_path(argv))
        with (
            mock.patch.dict(os.environ, self.plain_env(), clear=True),
            mock.patch.object(sys, "stdin", io.StringIO(stdin)),
            mock.patch.object(sys, "stdout", out),
        ):
            self.assertTrue(guard_rails._fast_path(argv))

    def test_fast_path_marker_name_matches_the_policy(self) -> None:
        self.assertEqual(guard_rails._WORKER_ENV, worker_policy.WORKER_ENV)


class ReadTests(GuardCase):
    """A marked worker's read of a verifier token is denied; unmarked reads
    and marked reads elsewhere stay allowed. Each case names a real harness
    payload shape, not a synthetic guard verdict."""

    def token_path(self) -> str:
        return str(
            Path(agent_toolkit_paths.path_for("work-items"))
            / "verifier"
            / "atk-toy-item.token"
        )

    def outside_path(self) -> str:
        return str(self.env.root / "src" / "ordinary.py")

    def _read_payload(
        self, harness: str, tool: str, target: str, cwd: str, *, paths: object = None
    ) -> tuple[list[str], str | None]:
        if harness == "copilot":
            args = (
                {"path": target} if tool == "view" else {"paths": target if paths is None else paths}
            )
            return [
                "--harness",
                "copilot",
            ], json.dumps({"toolName": tool, "toolArgs": json.dumps(args), "cwd": cwd})
        if harness == "agy":
            payload = {"toolCall": {"name": tool, "args": {"TargetFile": target, "Cwd": cwd}}}
            return ["--harness", "agy"], json.dumps(payload)
        return ["--harness", "pi", "--tool", tool, "--cwd", cwd, "--path", target], None

    def decide_read(
        self,
        harness: str,
        tool: str,
        target: str,
        *,
        worker: bool = True,
        paths: object = None,
    ) -> str:
        argv, stdin = self._read_payload(harness, tool, target, str(self.env.root), paths=paths)
        out = io.StringIO()
        env = self.worker_env() if worker else self.plain_env()
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(sys, "stdin", io.StringIO(stdin or "")),
            mock.patch.object(sys, "stdout", out),
            mock.patch.object(sys, "stderr", io.StringIO()),
            mock.patch.object(guard_rails, "_delivered", False),
        ):
            code = guard_rails.run(argv)
        return _decision(harness, out.getvalue(), code)

    def test_a_worker_read_of_a_token_is_denied_for_every_harness(self) -> None:
        cases = (
            ("copilot", "view"),
            ("copilot", "rg"),
            ("copilot", "grep"),
            ("agy", "view_file"),
            ("pi", "read"),
            ("pi", "grep"),
        )
        for harness, tool in cases:
            with self.subTest(harness=harness, tool=tool):
                self.assertEqual(
                    self.decide_read(harness, tool, self.token_path()), "deny"
                )

    def test_unmarked_reads_and_marked_reads_elsewhere_are_allowed(self) -> None:
        cases = (("copilot", "view"), ("agy", "view_file"), ("pi", "read"))
        for harness, tool in cases:
            for worker, target in (
                (False, self.token_path()),
                (True, self.outside_path()),
            ):
                with self.subTest(harness=harness, worker=worker):
                    self.assertEqual(
                        self.decide_read(harness, tool, target, worker=worker), "allow"
                    )

    def test_copilot_paths_list_with_a_token_member_is_denied(self) -> None:
        outside, token = self.outside_path(), self.token_path()
        self.assertEqual(
            self.decide_read("copilot", "rg", outside, paths=[outside, token]), "deny"
        )
        self.assertEqual(
            self.decide_read("copilot", "rg", outside, paths=[outside]), "allow"
        )

    def test_malformed_worker_read_targets_fail_closed(self) -> None:
        outside = self.outside_path()
        for paths in ([outside, 7], []):
            with self.subTest(paths=paths):
                self.assertEqual(
                    self.decide_read("copilot", "rg", outside, paths=paths), "deny"
                )
        argv, _ = self._read_payload("pi", "read", "relative.py", "")
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, self.worker_env(), clear=True),
            mock.patch.object(sys, "stdout", out),
            mock.patch.object(guard_rails, "_delivered", False),
        ):
            code = guard_rails.run(argv)
        self.assertEqual(_decision("pi", out.getvalue(), code), "deny")

    def test_a_symlink_pointing_into_the_directory_is_denied(self) -> None:
        backlog = self.env.scratch / "backlog"
        real = backlog / "verifier-real"
        real.mkdir(parents=True)
        (backlog / "verifier").symlink_to(real, target_is_directory=True)
        token = real / "atk-toy-item.token"
        token.write_text("not a real token", encoding="utf-8")
        link = self.env.root / "src" / "note.txt"
        link.symlink_to(token)
        with mock.patch.object(
            worker_policy.work_tracker_storage,
            "verifier_dir",
            return_value=backlog / "verifier",
        ):
            self.assertEqual(self.decide_read("pi", "read", str(link)), "deny")

    def test_a_search_with_no_path_judges_the_cwd(self) -> None:
        payload = json.dumps(
            {
                "toolName": "rg",
                "toolArgs": json.dumps({"pattern": "x"}),
                "cwd": str(self.env.root),
            }
        )
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, self.worker_env(), clear=True),
            mock.patch.object(sys, "stdin", io.StringIO(payload)),
            mock.patch.object(sys, "stdout", out),
            mock.patch.object(sys, "stderr", io.StringIO()),
            mock.patch.object(guard_rails, "_delivered", False),
        ):
            code = guard_rails.run(["--harness", "copilot"])
        self.assertEqual(_decision("copilot", out.getvalue(), code), "allow")

    def test_a_search_of_a_directory_containing_tokens_is_denied(self) -> None:
        backlog = Path(agent_toolkit_paths.path_for("work-items"))
        parent = str(backlog.parent)
        with mock.patch.object(
            worker_policy.work_tracker_storage,
            "verifier_dir",
            return_value=backlog / "verifier",
        ):
            self.assertEqual(self.decide_read("copilot", "rg", parent), "deny")
            self.assertEqual(self.decide_read("pi", "grep", parent), "deny")
            self.assertEqual(self.decide_read("copilot", "view", parent), "allow")

    def test_a_symlinked_verifier_root_is_still_denied(self) -> None:
        backlog = self.env.scratch / "backlog"
        real = backlog / "verifier-real"
        real.mkdir(parents=True)
        (backlog / "verifier").symlink_to(real, target_is_directory=True)
        token = real / "atk-toy-item.token"
        self.assertTrue(worker_policy.is_verifier_token_path(str(token), str(backlog)))
        self.assertFalse(
            worker_policy.is_verifier_token_path(self.outside_path(), str(backlog))
        )


class LauncherTests(unittest.TestCase):
    def test_worker_tabs_carry_the_marker_and_no_credentials(self) -> None:
        for kind in ("pi", "agy", "copilot"):
            with self.subTest(kind=kind):
                argv = herdr_queue_runner.build_tab_argv(
                    cwd="/w/root", label=SLUG, kind=kind, worker_slug=SLUG
                )
                pairs = [argv[i + 1] for i, a in enumerate(argv) if a == "--env"]
                self.assertIn(f"AGENT_TOOLKIT_WORKER={SLUG}", pairs)
                self.assertIn("AGENT_TOOLKIT_WORKER_ROOT=/w/root", pairs)
                self.assertIn("GIT_TERMINAL_PROMPT=0", pairs)
                for token in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
                    self.assertIn(f"{token}=", pairs)
                gh = [p for p in pairs if p.startswith("GH_CONFIG_DIR=")]
                self.assertEqual(
                    gh, [f"GH_CONFIG_DIR={herdr_queue_runner.worker_gh_config_dir()}"]
                )

    def test_unmarked_launches(self) -> None:
        cases = (
            {"kind": "pi"},  # no worker slug: a probe
            {"kind": "codex", "worker_slug": SLUG},  # self-landing: keeps push
        )
        for extra in cases:
            with self.subTest(**extra):
                argv = herdr_queue_runner.build_tab_argv(cwd="/w", label="x", **extra)
                self.assertFalse(any("AGENT_TOOLKIT_WORKER" in a for a in argv))
                self.assertFalse(any(a.startswith("GH_CONFIG_DIR=") for a in argv))


class GhConfigDirTests(unittest.TestCase):
    def test_launch_empties_the_worker_gh_config_dir(self) -> None:
        gh_dir = herdr_queue_runner.worker_gh_config_dir()
        gh_dir.mkdir(parents=True, exist_ok=True)
        (gh_dir / "hosts.yml").write_text("github.com:\n  oauth_token: leaked\n")
        herdr_queue_runner.reset_worker_gh_config_dir()
        self.assertTrue(gh_dir.is_dir())
        self.assertEqual(list(gh_dir.iterdir()), [])


class GrantTests(unittest.TestCase):
    def setUp(self) -> None:
        approvals = agent_toolkit_paths.path_for("question-answers") / "approvals"
        self.addCleanup(lambda: _rmtree(approvals))

    def _grant(
        self, record: dict[str, object] | None,
        live_pane: str = "w:p1", worktree: str | None = "/w/wt",
        approval_class: str = "commit",
    ) -> tuple[str, int]:
        args = mock.Mock(
            agent="atk-toy-item", expect_pane="w:p1",
            approval_class=approval_class, worktree=worktree,
        )
        out = io.StringIO()
        with (
            mock.patch.object(herdr_queue_runner, "require_herdr_env"),
            mock.patch.object(herdr_queue_runner, "herdr", return_value={}),
            mock.patch.object(
                herdr_queue_runner,
                "parse_agent_get",
                return_value={"status": "working", "pane": live_pane},
            ),
            mock.patch.object(
                worker_policy, "read_launch_record", return_value=record
            ),
            # grant must not fall back to the best-effort telemetry ledger.
            mock.patch.object(
                herdr_queue_runner, "_ledger_record",
                side_effect=AssertionError("grant read the ledger"),
            ),
            mock.patch.object(sys, "stdout", out),
            mock.patch.object(
                herdr_queue_runner, "_check_frozen_staged", create=True
            ),
        ):
            try:
                herdr_queue_runner.cmd_grant(args)
                code = 0
            except herdr_queue_runner.failure_contract.DeclaredResult as exc:
                code = exc.code
        return out.getvalue(), code

    def test_grant_writes_a_record_the_guard_consumes(self) -> None:
        record = {"agent": "atk-toy-item", "pane": "w:p1", "slug": SLUG, "cwd": "/w/root"}
        out, code = self._grant(record)
        self.assertEqual((code, json.loads(out)["state"]), (0, "granted"))
        written = json.loads(
            (worker_policy.approvals_dir(SLUG) / "commit.json").read_text()
        )
        self.assertEqual(written["worktree"], os.path.realpath("/w/wt"))
        self.assertTrue(
            worker_policy.consume_approval(
                SLUG, "commit", "/w/root", commit_target="/w/wt",
                top_level_of=lambda path: "/w/wt",
            )
        )

    def test_grant_launch_class_needs_no_worktree(self) -> None:
        record = {"agent": "atk-toy-item", "pane": "w:p1", "slug": SLUG, "cwd": "/w/root"}
        out, code = self._grant(record, worktree=None, approval_class="launch")
        self.assertEqual((code, json.loads(out)["state"]), (0, "granted"))
        written = json.loads(
            (worker_policy.approvals_dir(SLUG) / "launch.json").read_text()
        )
        self.assertEqual(written["root"], os.path.realpath("/w/root"))
        self.assertTrue(
            worker_policy.consume_approval(SLUG, "launch", "/w/root")
        )

    def test_grant_refuses_a_mismatched_or_unusable_record(self) -> None:
        cases = (
            ({"agent": "atk-toy-item", "pane": "w:p9", "slug": SLUG, "cwd": "/w/root"}, "w:p1", "wrong-worker"),
            ({"agent": "someone-else", "pane": "w:p1", "slug": SLUG, "cwd": "/w/root"}, "w:p1", "wrong-worker"),
            ({"agent": "atk-toy-item", "pane": "w:p1", "slug": SLUG}, "w:p1", "record-unreadable"),
            (None, "w:p1", "record-unreadable"),
        )
        for record, pane, state in cases:
            with self.subTest(state=state, pane=pane):
                out, code = self._grant(record, live_pane=pane)
                self.assertEqual((code, json.loads(out)["state"]), (3, state))
                self.assertFalse(
                    worker_policy.consume_approval(
                        SLUG, "commit", "/w/root", commit_target="/w/wt"
                    )
                )

    def test_grant_reads_the_record_launch_wrote(self) -> None:
        records = agent_toolkit_paths.path_for("question-answers") / "launch-records"
        self.addCleanup(lambda: _rmtree(records))
        written = worker_policy.write_launch_record(
            agent="atk-toy-item", pane="w:p1", slug=SLUG, cwd="/w/root"
        )
        self.assertEqual(worker_policy.read_launch_record("atk-toy-item"), written)
        with (
            mock.patch.object(herdr_queue_runner, "require_herdr_env"),
            mock.patch.object(herdr_queue_runner, "herdr", return_value={}),
            mock.patch.object(
                herdr_queue_runner, "parse_agent_get",
                return_value={"status": "working", "pane": "w:p1"},
            ),
            mock.patch.object(sys, "stdout", io.StringIO()),
            mock.patch.object(
                herdr_queue_runner, "_check_frozen_staged", create=True
            ),
        ):
            herdr_queue_runner.cmd_grant(
                mock.Mock(
                    agent="atk-toy-item", expect_pane="w:p1",
                    approval_class="commit", worktree="/w/wt",
                )
            )
        self.assertTrue(
            (worker_policy.approvals_dir(SLUG) / "commit.json").exists()
        )

    def test_a_commit_grant_requires_a_real_worktree(self) -> None:
        record = {"agent": "atk-toy-item", "pane": "w:p1", "slug": SLUG, "cwd": "/w/root"}
        for worktree in (None, "WORKTREE_FROM_RUN_STATUS"):
            with self.subTest(worktree=worktree):
                _out, code = self._grant(record, worktree=worktree)
                self.assertEqual(code, 2)
                self.assertFalse(
                    (worker_policy.approvals_dir(SLUG) / "commit.json").exists()
                )


class FrozenPolicyTests(unittest.TestCase):
    def test_repo_relative_globs_match_only_frozen_paths(self) -> None:
        declaration = worker_policy.parse_frozen_files({"frozen_files": ["docs/spec/*.md"]})
        self.assertTrue(worker_policy.frozen_match("docs/spec/a.md", declaration))
        self.assertFalse(worker_policy.frozen_match("docs/spec/a.py", declaration))
        self.assertTrue(worker_policy.frozen_match(".guard-rails.json", declaration))

    def test_absent_valid_empty_and_malformed_are_distinct(self) -> None:
        self.assertFalse(worker_policy.parse_frozen_files({}).declared)
        empty = worker_policy.parse_frozen_files({"frozen_files": []})
        self.assertTrue(empty.declared)
        self.assertFalse(empty.problem)
        for value in ("docs/*.md", [""], ["../secret"], ["/abs/path"], [3]):
            parsed = worker_policy.parse_frozen_files({"frozen_files": value})
            self.assertTrue(parsed.problem and worker_policy.frozen_match("src/x.py", parsed))

    def test_a_frozen_write_is_approval_tier_and_names_the_path(self) -> None:
        declaration = worker_policy.parse_frozen_files({"frozen_files": ["docs/spec/*.md"]})
        hit = worker_policy.classify_frozen_write("docs/spec/a.md", declaration)
        self.assertIsNotNone(hit)
        self.assertEqual((hit.tier, hit.rule), ("approval", "frozen-edit"))
        self.assertIn("docs/spec/a.md", hit.reason)
        self.assertIsNone(worker_policy.classify_frozen_write("src/x.py", declaration))
        malformed = worker_policy.parse_frozen_files({"frozen_files": "bad"})
        self.assertIn(".guard-rails.json", worker_policy.classify_frozen_write("src/x.py", malformed).reason)

LAUNCH_SLUG = "atk-launch-demo"


class LaunchPolicyTests(unittest.TestCase):
    """Launcher-kept launch budget: declaration validation, prefix matching
    through the guard's script normalization, and the atomic slot claim."""

    def setUp(self) -> None:
        budgets = agent_toolkit_paths.path_for("question-answers") / "launch-budgets"
        approvals = agent_toolkit_paths.path_for("question-answers") / "approvals"
        self.addCleanup(lambda: _rmtree(budgets))
        self.addCleanup(lambda: _rmtree(approvals))

    def test_declaration_states_and_prefix_matching(self) -> None:
        self.assertEqual(worker_policy.parse_counted_commands({}), worker_policy.CountedCommands(False))
        declared = worker_policy.parse_counted_commands(
            {"counted_commands": [["pkg.mod", "sub"], ["x.py"]]}
        )
        self.assertTrue(declared.declared)
        self.assertFalse(declared.problem)
        self.assertTrue(worker_policy.counted_match(["pkg.mod", "sub", "go"], declared))
        self.assertTrue(worker_policy.counted_match(["x.py", "go"], declared))
        self.assertFalse(worker_policy.counted_match(["other"], declared))
        for bad in ("x", [], [[]], [["x", ""]], [123]):
            with self.subTest(bad=bad):
                self.assertTrue(
                    worker_policy.parse_counted_commands({"counted_commands": bad}).problem
                )

    def test_matching_through_uv_and_python(self) -> None:
        declared = worker_policy.parse_counted_commands(
            {"counted_commands": [["pkg.mod", "sub"], ["x.py"]]}
        )
        uv = worker_policy._script_argv(["uv", "run", "python", "-m", "pkg.mod", "sub", "go"])
        self.assertEqual(uv, ["pkg.mod", "sub", "go"])
        self.assertTrue(worker_policy.counted_match(uv, declared))
        py = worker_policy._script_argv(["python3", "x.py", "go"])
        self.assertEqual(py, ["x.py", "go"])
        self.assertTrue(worker_policy.counted_match(py, declared))

    def test_budget_and_slot_records(self) -> None:
        worker_policy.write_launch_budget(LAUNCH_SLUG, 2)
        self.assertTrue(worker_policy.claim_launch_slots(LAUNCH_SLUG, 2))
        self.assertEqual(worker_policy.launch_count(LAUNCH_SLUG), 2)
        self.assertFalse(worker_policy.claim_launch_slots(LAUNCH_SLUG, 1))
        self.assertEqual(worker_policy.launch_count(LAUNCH_SLUG), 2)
        # A relaunch changes the cap, never the count.
        worker_policy.write_launch_budget(LAUNCH_SLUG, 3)
        self.assertEqual(worker_policy.launch_count(LAUNCH_SLUG), 2)
        self.assertTrue(worker_policy.claim_launch_slots(LAUNCH_SLUG, 1))
        self.assertTrue(worker_policy.claim_launch_slots(LAUNCH_SLUG, 1, extra=True))
        self.assertEqual(worker_policy.launch_count(LAUNCH_SLUG), 4)
        # A grant at limit 0 still occupies the first slot.
        zero = LAUNCH_SLUG + "-zero"
        worker_policy.write_launch_budget(zero, 0)
        self.assertTrue(worker_policy.claim_launch_slots(zero, 1, extra=True))
        self.assertEqual(worker_policy.launch_count(zero), 1)

    def test_two_calls_cannot_both_take_the_last_slot(self) -> None:
        import threading

        slug = LAUNCH_SLUG + "-race"
        worker_policy.write_launch_budget(slug, 2)
        slots = worker_policy.launch_budget_dir(slug) / "slots"
        slots.mkdir(parents=True, exist_ok=True)
        (slots / "1").touch()  # one slot left: k=2
        barrier = threading.Barrier(2)
        results: list[bool] = []

        def claim() -> None:
            barrier.wait()
            results.append(worker_policy.claim_launch_slots(slug, 1))

        threads = [threading.Thread(target=claim) for _ in range(2)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(worker_policy.launch_count(slug), 2)

    def test_grant_without_a_budget_still_counts(self) -> None:
        slug = LAUNCH_SLUG + "-nobudget"
        self.assertTrue(worker_policy.claim_launch_slots(slug, 1, extra=True))
        self.assertEqual(worker_policy.launch_count(slug), 1)

    def test_a_malformed_budget_is_zero(self) -> None:
        path = agent_toolkit_paths.path_for("question-answers") / "launch-budgets" / LAUNCH_SLUG / "budget.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        self.assertFalse(worker_policy.claim_launch_slots(LAUNCH_SLUG, 1))
        self.assertEqual(worker_policy.launch_count(LAUNCH_SLUG), 0)

class NoEgressPolicyTests(unittest.TestCase):
    def test_one_validator_serves_both_keys(self) -> None:
        frozen = worker_policy._parse_glob_list({"frozen_files": ["docs/*.md"]}, "frozen_files")
        egress = worker_policy.parse_no_egress({"no_egress": ["assets/raw/*.png"]})
        self.assertTrue(worker_policy.glob_match("docs/spec.md", frozen))
        self.assertTrue(worker_policy.glob_match("assets/raw/a.png", egress))
        self.assertFalse(worker_policy.glob_match("assets/raw/a.txt", egress))
        self.assertFalse(worker_policy.parse_no_egress({}).declared)
        for value in ("a.png", [""], ["../x"], ["/abs"], [3], ["[^a].png"]):
            parsed = worker_policy.parse_no_egress({"no_egress": value})
            hit = worker_policy.classify_no_egress("x.png", parsed)
            self.assertTrue(parsed.problem)
            self.assertEqual(hit.tier, "deny")
            self.assertIn("no_egress", hit.reason)

    def test_upload_and_image_operands_are_extracted(self) -> None:
        cases = [
            (
                ["python3", "adversarial_review.py", "review", "--image", "a.png"],
                ["review", "a.png"],
            ),
            (
                ["python3", "adversarial_review.py", "review", "--image=b.png"],
                ["review", "b.png"],
            ),
            (["curl", "-F", "f=@c.png"], ["c.png"]),
            (["curl", "--data-binary", "@d.png"], ["d.png"]),
            (["curl", "-T", "e.png"], ["e.png"]),
            (["curl", "--form=f=@g.png"], ["g.png"]),
            (["curl", "-Ff=@h.png"], ["h.png"]),
            (["curl", "https://example.test/image.png"], []),
            (["scp", "f.png", "host:"], ["f.png", "host:"]),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv):
                script = worker_policy._script_argv(argv)
                self.assertTrue(worker_policy.egress_script(script))
                self.assertEqual(worker_policy.egress_operands(script), expected)
        self.assertFalse(worker_policy.egress_script(["echo", "a.png"]))

    def test_declared_file_is_a_hard_deny(self) -> None:
        declaration = worker_policy.parse_no_egress({"no_egress": ["reports/*.png"]})
        hit = worker_policy.classify_no_egress("reports/a.png", declaration)
        self.assertEqual((hit.tier, hit.rule), ("deny", "worker-no-egress"))
        self.assertIsNone(
            worker_policy.classify_no_egress("reports/a.txt", declaration)
        )


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
