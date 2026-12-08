#!/usr/bin/env python3
"""Copilot writes files almost exclusively through ``apply_patch``, so a
Copilot ``apply_patch`` is write-family in guard_rails.py: every path its patch
body names is checked by the main-checkout rule (R2) and the claim rule (R4),
and a deny on any one of them denies the whole call.

Fixtures are shaped like a real Copilot ``preToolUse`` payload: the tool name
plus ``toolArgs``, which Copilot sends as a JSON string (probed live
2026-08-13, see copilot/CLAUDE_CODE_PARITY.md). The patch bodies are copied
from real ``events.jsonl`` ``tool.execution_start`` records for
``apply_patch`` — a bare string argument, not an object.
"""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))

import test_bootstrap  # noqa: E402
import test_layouts  # noqa: E402

import agent_toolkit_paths  # noqa: E402
import guard_rails  # noqa: E402
from pytest_shim import pytest  # noqa: E402


_HOOK_SCRIPT = Path(guard_rails.__file__).resolve()


_MAIN_INFO = guard_rails.RepoInfo(
    toplevel="/repo",
    common_dir="/repo/.git",
    is_worktree=False,
    is_bare=False,
    branch="main",
)


def _patch(*paths: str) -> str:
    """An apply_patch body in the shape a real Copilot call carries: one
    ``*** Update File:`` hunk per path, absolute or relative as given."""
    body = ["*** Begin Patch"]
    for path in paths:
        body.extend([f"*** Update File: {path}", "@@", "-old", "+new"])
    body.append("*** End Patch")
    return "\n".join(body)


def _payload(tool: str, args: object, cwd: str | None = "/repo") -> str:
    """A Copilot preToolUse stdin payload. ``args`` is JSON-encoded exactly as
    Copilot does for a dict-argument tool and for a string one alike."""
    payload: dict[str, object] = {"toolName": tool, "toolArgs": json.dumps(args)}
    if cwd is not None:
        payload["cwd"] = cwd
    return json.dumps(payload)


class CopilotApplyPatchParsingTests(unittest.TestCase):
    @pytest.mark.regression(
        "copilot-apply-patch-write-family",
        "AssertionError: None != ('write', '/repo', '/repo/a.py', "
        "('/repo/a.py', '/repo/b.py'))",
    )
    def test_every_path_the_patch_body_names_is_a_write_target(self) -> None:
        req = guard_rails.parse_payload(
            "copilot",
            json.loads(_payload("apply_patch", _patch("/repo/a.py", "/repo/b.py"))),
        )
        self.assertEqual(
            req and (req.tool, req.cwd, req.path, req.paths),
            ("write", "/repo", "/repo/a.py", ("/repo/a.py", "/repo/b.py")),
        )

    def test_a_raw_unencoded_patch_body_is_accepted_too(self) -> None:
        """Copilot's measured shape JSON-encodes toolArgs; a release that sent
        the patch body verbatim must still parse, not silently allow."""
        req = guard_rails.parse_payload(
            "copilot",
            {"toolName": "apply_patch", "toolArgs": _patch("/repo/a.py"), "cwd": "/repo"},
        )
        assert req is not None
        self.assertEqual(req.paths, ("/repo/a.py",))

    def test_a_relative_patch_path_resolves_against_the_session_directory(
        self,
    ) -> None:
        """3 of 320 paths in the recorded corpus are relative; an unresolved
        relative path never matches a related_files entry."""
        req = guard_rails.parse_payload(
            "copilot", json.loads(_payload("apply_patch", _patch("test/x.py")))
        )
        assert req is not None
        self.assertEqual(req.paths, ("/repo/test/x.py",))

    def test_delete_and_move_headers_are_targets(self) -> None:
        body = (
            "*** Begin Patch\n"
            "*** Add File: /repo/new.py\n"
            "+created\n"
            "*** Delete File: /repo/gone.py\n"
            "*** Update File: /repo/a.py\n"
            "*** Move to: /repo/moved.py\n"
            "@@\n"
            "-old\n"
            "+new\n"
            "*** End Patch"
        )
        req = guard_rails.parse_payload(
            "copilot", {"toolName": "apply_patch", "toolArgs": json.dumps(body)}
        )
        assert req is not None
        self.assertEqual(
            req.paths,
            ("/repo/new.py", "/repo/gone.py", "/repo/a.py", "/repo/moved.py"),
        )

    def test_a_blank_header_and_a_repeated_path_name_one_target(self) -> None:
        body = (
            "*** Begin Patch\n"
            "*** Update File:   \n"
            "*** Update File: /repo/a.py\n"
            "*** Update File: /repo/a.py\n"
            "*** End Patch"
        )
        req = guard_rails.parse_payload(
            "copilot", {"toolName": "apply_patch", "toolArgs": json.dumps(body)}
        )
        assert req is not None
        self.assertEqual(req.paths, ("/repo/a.py",))

    def test_a_body_naming_no_path_yields_a_pathless_write(self) -> None:
        """An empty or commentary-only body names nothing: it keeps the
        existing path-less write behaviour rather than crashing or denying
        blanket."""
        req = guard_rails.parse_payload(
            "copilot",
            {"toolName": "apply_patch", "toolArgs": json.dumps("prose only")},
        )
        assert req is not None
        self.assertEqual(req.tool, "write")
        self.assertEqual(req.paths, ())
        self.assertEqual(req.path, "")

    def test_a_tilde_path_expands(self) -> None:
        req = guard_rails.parse_payload(
            "copilot",
            {"toolName": "apply_patch", "toolArgs": json.dumps(_patch("~/a.py"))},
        )
        assert req is not None
        self.assertEqual(req.paths, (str(Path("~/a.py").expanduser()),))

    def test_a_padded_crlf_header_still_expands(self) -> None:
        """A CRLF body and a header padded with spaces are both what a patch
        verbatim carries; the path must be stripped before it is expanded and
        resolved, or a padded ``~`` becomes a literal relative ``~`` dir."""
        body = "*** Begin Patch\r\n*** Update File:   ~/a.py \r\n@@\r\n-a\r\n+b\r\n*** End Patch\r\n"
        req = guard_rails.parse_payload(
            "copilot", {"toolName": "apply_patch", "toolArgs": json.dumps(body)}
        )
        assert req is not None
        self.assertEqual(req.paths, (str(Path("~/a.py").expanduser()),))

    def test_a_working_directory_key_stands_in_for_a_missing_cwd(self) -> None:
        """GitHub's hooks reference names the session directory
        ``workingDirectory``; relative targets need it resolved either way."""
        req = guard_rails.parse_payload(
            "copilot",
            {
                "toolName": "apply_patch",
                "toolArgs": json.dumps(_patch("rel/a.py")),
                "workingDirectory": "/repo",
            },
        )
        assert req is not None
        self.assertEqual(req.paths, ("/repo/rel/a.py",))

    def test_an_empty_cwd_falls_back_but_a_broken_one_does_not(self) -> None:
        """A missing or empty cwd is a fallback; a non-string one is malformed
        and must stay malformed (the existing non-string-field contract)."""
        req = guard_rails.parse_payload(
            "copilot",
            {
                "toolName": "apply_patch",
                "toolArgs": json.dumps(_patch("rel/a.py")),
                "cwd": "",
                "workingDirectory": "/repo",
            },
        )
        assert req is not None
        self.assertEqual(req.paths, ("/repo/rel/a.py",))
        self.assertIsNone(
            guard_rails.parse_payload(
                "copilot",
                {
                    "toolName": "apply_patch",
                    "toolArgs": json.dumps(_patch("/repo/a.py")),
                    "cwd": 0,
                    "workingDirectory": "/repo",
                },
            )
        )


class CopilotStringArgsScopeTests(unittest.TestCase):
    """Only apply_patch's whole argument is a bare string. For every other
    tool a string toolArgs is what it always was: malformed, so no request --
    never a path-less write that could deny against the session directory.

    Each of these passes on the pre-change tree too (that is the point: today's
    fail-open is preserved), so each carries a positive control in the same
    body -- a valid payload that parses only once the change is in."""

    def test_a_json_string_argument_for_an_edit_is_still_malformed(self) -> None:
        self.assertIsNone(
            guard_rails.parse_payload(
                "copilot", {"toolName": "edit", "toolArgs": json.dumps("hello")}
            )
        )
        # Positive control: the one tool whose argument may be a bare string.
        req = guard_rails.parse_payload(
            "copilot",
            {"toolName": "apply_patch", "toolArgs": json.dumps(_patch("/repo/a.py"))},
        )
        assert req is not None
        self.assertEqual(req.paths, ("/repo/a.py",))

    def test_a_decoded_non_object_argument_is_malformed(self) -> None:
        for raw in (json.dumps(123), json.dumps([1, 2]), json.dumps(None)):
            with self.subTest(raw=raw):
                self.assertIsNone(
                    guard_rails.parse_payload(
                        "copilot",
                        {"toolName": "apply_patch", "toolArgs": raw, "cwd": "/repo"},
                    )
                )
        # Positive control: a decoded string body does parse.
        req = guard_rails.parse_payload(
            "copilot",
            {"toolName": "apply_patch", "toolArgs": _patch("/repo/a.py")},
        )
        assert req is not None
        self.assertEqual(req.paths, ("/repo/a.py",))

    def test_an_empty_string_argument_is_malformed_for_other_tools(self) -> None:
        self.assertIsNone(
            guard_rails.parse_payload(
                "copilot", {"toolName": "edit", "toolArgs": "", "cwd": "/repo"}
            )
        )
        # Positive control: an empty body on apply_patch is a path-less write,
        # not a malformed payload.
        req = guard_rails.parse_payload(
            "copilot", {"toolName": "apply_patch", "toolArgs": "", "cwd": "/repo"}
        )
        assert req is not None
        self.assertEqual((req.tool, req.paths), ("write", ()))


class _Lookup:
    """Read-only claim lookup fake: items in, no claims out."""

    def __init__(self, items: list[dict]) -> None:
        self._items = items

    def in_progress_items(self) -> list[dict]:
        return list(self._items)

    def claim_info(self, slug: str) -> None:
        return None


def _busy_item() -> dict:
    return {"id": "demo-slug", "related_files": [{"path": "/repo/x.py"}]}


def _repo_info(directory: str) -> guard_rails.RepoInfo | None:
    return _MAIN_INFO if directory.startswith("/repo") else None


class CopilotApplyPatchMainTests(unittest.TestCase):
    """End to end through main(), where the exit code is what Copilot acts on.

    Pre-change code never parses ``apply_patch`` at all, so each of these fails
    on its own assertion (a deny/exit 2 it does not produce, or an audit record
    it writes with ``tool=""``), not in setup.
    """

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        test_layouts.activate_sandbox_home(Path(tmp.name), self.addCleanup)
        self.log_path = agent_toolkit_paths.path_for("guard-rail-log")

    def _run(self, stdin_text: str) -> tuple[str, str, int]:
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin_text)):
            with mock.patch.object(sys, "stdout", out):
                with mock.patch.object(sys, "stderr", err):
                    code = guard_rails.main(["--harness", "copilot"])
        return out.getvalue(), err.getvalue(), code

    def _records(self) -> list[dict]:
        return [json.loads(line) for line in self.log_path.read_text().splitlines()]

    def _guard_patches(self, side_effect=_repo_info):
        return (
            mock.patch.object(guard_rails, "repo_info", side_effect=side_effect),
            mock.patch.object(guard_rails, "common_dir_of", return_value="/repo/.git"),
            mock.patch.object(
                guard_rails, "LocalClaimLookup", lambda: _Lookup([_busy_item()])
            ),
        )

    @pytest.mark.regression(
        "copilot-apply-patch-main-checkout-deny",
        "AssertionError: 0 != 2",
    )
    def test_a_patch_into_a_busy_main_checkout_exits_two(self) -> None:
        payload = _payload("apply_patch", _patch("/repo/a.py"))
        repo_info, common_dir, claims = self._guard_patches()
        with repo_info, common_dir, claims:
            out, err, code = self._run(payload)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["decision"], "deny")
        self.assertIn("main checkout", err)

    @pytest.mark.regression(
        "copilot-apply-patch-later-path-deny",
        "AssertionError: 0 != 2",
    )
    def test_a_denied_later_path_denies_a_patch_whose_first_path_is_clean(
        self,
    ) -> None:
        """Any named path can deny the call. The control below shows the first
        path alone is allowed (it is outside any repository), so only the
        second path's check can produce the deny."""
        clean_only = _payload("apply_patch", _patch("/elsewhere/a.py"))
        both = _payload("apply_patch", _patch("/elsewhere/a.py", "/repo/b.py"))
        for payload, expected in ((clean_only, 0), (both, 2)):
            with self.subTest(expected=expected):
                repo_info, common_dir, claims = self._guard_patches()
                with repo_info, common_dir, claims:
                    out, err, code = self._run(payload)
                self.assertEqual(code, expected)
                if expected:
                    self.assertEqual(json.loads(out)["decision"], "deny")
                    self.assertIn("main checkout", err)
                else:
                    self.assertEqual(json.loads(out)["decision"], "allow")

    def test_an_allowed_patch_is_audited_as_a_write_of_its_path(self) -> None:
        """Positive control: pre-change code records ``tool=""`` for this same
        call, so a bare "exit 0" assertion would pass either way."""
        payload = _payload("apply_patch", _patch("/repo/a.py"))
        with mock.patch.object(guard_rails, "repo_info", return_value=None):
            out, _, code = self._run(payload)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["decision"], "allow")
        (record,) = self._records()
        self.assertEqual(record["tool"], "write")
        self.assertEqual(record["target"], "/repo/a.py")
        self.assertEqual(record["decision"], "allow")


class CopilotApplyPatchHookEntryTests(unittest.TestCase):
    """The hook's real entry point is the fast path, which answers or falls
    through *before* the heavy imports -- so no in-process test reaches it.

    It is also where ``apply_patch``'s family is decided: ``_fast_decide``
    returns early for a write-family tool and lets an unrecognised one claim a
    default allow. Drop ``apply_patch`` from ``WRITE_TOOLS`` and the hook allows
    the write without ``parse_payload`` ever running, which is why this case has
    to be driven through the script itself.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _repo(self) -> Path:
        repo = self.root / "repo"
        repo.mkdir()
        env = self._env()
        for args in (
            ["init", "-q", "-b", "main"],
            ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
             "--allow-empty", "-m", "init"],
        ):
            subprocess.run(
                ["git", *args], check=True, capture_output=True, cwd=repo, env=env
            )
        (repo / "README.md").write_text("x\n")
        return repo

    def _env(self) -> dict[str, str]:
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        return {
            **{k: v for k, v in os.environ.items() if not k.startswith("GUARD_RAILS")},
            "HOME": str(home),
            "GIT_CONFIG_NOSYSTEM": "1",
        }

    def _store(self, repo: Path) -> Path:
        store = self.root / "store" / "items.json"
        store.parent.mkdir(exist_ok=True)
        store.write_text(
            json.dumps(
                {
                    "items": [
                        {
                            "id": "demo-slug",
                            "status": "in-progress",
                            "related_files": [{"path": str(repo / "README.md")}],
                        }
                    ]
                }
            )
        )
        return store

    # A real script run is the only way to reach the fast path: it executes
    # before any import a test could mock, and it writes only inside this
    # test's throwaway HOME/store/repo.
    @pytest.mark.allow_real_subprocess
    @pytest.mark.regression(
        "copilot-apply-patch-hook-fast-path-deny",
        "AssertionError: 0 != 2",
    )
    def test_the_hook_entry_denies_a_patch_into_a_busy_main_checkout(self) -> None:
        repo = self._repo()
        env = {**self._env(), "GUARD_RAILS_STORE": str(self._store(repo))}
        payload = _payload("apply_patch", _patch("README.md"), cwd=str(repo))
        proc = subprocess.run(
            [sys.executable, str(_HOOK_SCRIPT), "--harness", "copilot"],
            input=payload,
            capture_output=True,
            text=True,
            env=env,
            cwd=repo,
        )
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["decision"], "deny")
        self.assertIn("main checkout", proc.stderr)


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
