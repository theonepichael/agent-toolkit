#!/usr/bin/env python3
"""Tests for llm_backends.py. Run with: python3 test_llm_backends.py

Uses real subprocesses (via `sys.executable -c ...`) for `_run_command`/
`_kill_active_process` rather than mocking `subprocess.Popen` — those two
functions' entire job is process lifecycle management (timeouts, process
groups, kill signals), which a mock would just assert away instead of
exercising. Higher-level logic (argv-building, opencode's event parsing)
mocks `_run_command`/`run_backend_command` instead, since real
`agy`/`opencode`/`pi`/`copilot` binaries aren't available in CI.
"""

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, redirect_stderr
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch


sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402
from pytest_shim import pytest
import agent_toolkit_paths  # noqa: E402
import cli_common
import llm_backends
import migration_lock  # noqa: E402
import quota_status  # noqa: E402

LayoutError = agent_toolkit_paths.LayoutError


pytestmark = pytest.mark.usefixtures("git_finds_no_repo")


def py(code: str) -> list[str]:
    """Build a command that runs `code` as a Python one-liner."""
    return [sys.executable, "-c", code]


class SafeGetTests(unittest.TestCase):
    def test_01_nested_success(self) -> None:
        obj = {"a": {"b": {"c": "value"}}}
        self.assertEqual(llm_backends._safe_get(obj, "a", "b", "c"), "value")

    def test_02_missing_key_returns_none(self) -> None:
        self.assertIsNone(llm_backends._safe_get({"a": {}}, "a", "b", "c"))

    def test_03_non_dict_intermediate_returns_none_not_crash(self) -> None:
        obj = {"a": {"b": "just a string"}}
        self.assertIsNone(llm_backends._safe_get(obj, "a", "b", "c"))

    def test_04_non_dict_root_returns_none(self) -> None:
        self.assertIsNone(llm_backends._safe_get("not a dict", "a"))

    def test_05_empty_keys_returns_obj_itself(self) -> None:
        obj = {"a": 1}
        self.assertEqual(llm_backends._safe_get(obj), obj)


class OpencodeJsonEventsTests(unittest.TestCase):
    def test_06_valid_lines_parsed(self) -> None:
        raw = '{"type": "text", "part": {"text": "hi"}}\n{"type": "done"}\n'
        events = llm_backends._opencode_json_events(raw)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["type"], "text")

    def test_07_invalid_json_lines_skipped(self) -> None:
        raw = 'not json\n{"type": "text", "part": {"text": "hi"}}\ngarbage{{{\n'
        events = llm_backends._opencode_json_events(raw)
        self.assertEqual(len(events), 1)

    def test_08_blank_lines_skipped(self) -> None:
        raw = '\n  \n{"type": "done"}\n\n'
        events = llm_backends._opencode_json_events(raw)
        self.assertEqual(len(events), 1)

    def test_09_non_dict_json_values_skipped_not_crash(self) -> None:
        raw = '[1, 2, 3]\n"just a string"\n42\n{"type": "done"}\n'
        events = llm_backends._opencode_json_events(raw)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "done")


class OpencodeTextChunksTests(unittest.TestCase):
    def test_10_normal_chunks_extracted(self) -> None:
        events: list[dict[str, object]] = [
            {"type": "text", "part": {"text": "Hello "}},
            {"type": "text", "part": {"text": "world"}},
            {"type": "done"},
        ]
        self.assertEqual(
            llm_backends._opencode_text_chunks(events), ["Hello ", "world"]
        )

    def test_11_missing_part_skipped_not_crash(self) -> None:
        events: list[dict[str, object]] = [{"type": "text"}]
        self.assertEqual(llm_backends._opencode_text_chunks(events), [])

    def test_12_part_not_a_dict_skipped_not_crash(self) -> None:
        events: list[dict[str, object]] = [{"type": "text", "part": "not a dict"}]
        self.assertEqual(llm_backends._opencode_text_chunks(events), [])

    def test_13_non_text_type_ignored(self) -> None:
        events: list[dict[str, object]] = [
            {"type": "other", "part": {"text": "should not appear"}}
        ]
        self.assertEqual(llm_backends._opencode_text_chunks(events), [])

    def test_14_empty_text_not_included(self) -> None:
        events: list[dict[str, object]] = [{"type": "text", "part": {"text": ""}}]
        self.assertEqual(llm_backends._opencode_text_chunks(events), [])


class AvailableBackendsTests(unittest.TestCase):
    def test_15_priority_order_preserved(self) -> None:
        with patch("shutil.which", side_effect=lambda b: f"/usr/bin/{b}"):
            self.assertEqual(
                llm_backends.available_backends(),
                ["codex", "agy", "pi", "opencode", "copilot"],
            )

    def test_16_only_installed_backends_returned(self) -> None:
        with patch(
            "shutil.which",
            side_effect=lambda b: "/usr/bin/opencode" if b == "opencode" else None,
        ):
            self.assertEqual(llm_backends.available_backends(), ["opencode"])

    def test_17_none_installed_returns_empty(self) -> None:
        with patch("shutil.which", return_value=None):
            self.assertEqual(llm_backends.available_backends(), [])

    def test_18_resolve_backend_picks_first_priority(self) -> None:
        """resolve_backend now filters on contract eligibility, not merely on
        presence -- an installed backend that cannot be isolated must never be
        selected."""
        with (
            patch("shutil.which", side_effect=lambda b: f"/usr/bin/{b}"),
            patch.object(llm_backends, "containment_available", lambda: True),
            patch.object(
                llm_backends,
                "containment_preflight",
                lambda backend, mode="text-only", target_dir=None: None,
            ),
            patch.object(llm_backends, "daemon_listening", lambda b: False),
        ):
            self.assertEqual(llm_backends.resolve_backend(), "codex")

    def test_18b_resolve_backend_skips_a_backend_it_cannot_isolate(self) -> None:
        """On a host with no working namespaces and no codex, agy and opencode are
        ineligible (both need containment) and resolution falls to pi, which
        isolates by flags alone."""
        with (
            patch(
                "shutil.which",
                side_effect=lambda b: f"/usr/bin/{b}" if b != "codex" else None,
            ),
            patch.object(llm_backends, "containment_available", lambda: False),
            patch.object(
                llm_backends,
                "containment_preflight",
                lambda backend, mode="text-only", target_dir=None: None,
            ),
        ):
            self.assertEqual(llm_backends.resolve_backend(), "pi")

    def test_19_resolve_backend_none_when_unavailable(self) -> None:
        with (
            patch("shutil.which", return_value=None),
            patch.object(llm_backends, "containment_available", lambda: False),
        ):
            self.assertIsNone(llm_backends.resolve_backend())

    @pytest.mark.regression(
        "eligibility-report-marks-opencode-daemon-ineligible",
        "AssertionError: True is not false : text-only",
    )
    def test_20_eligibility_report_marks_opencode_ineligible_when_daemon_listening(
        self,
    ) -> None:
        which_pair = lambda b: f"/usr/bin/{b}" if b in ("opencode", "pi") else None
        # Grounded opencode is exempt; GroundedOpencodeBesideServiceTests covers it.
        for mode in ("text-only",):
            with (
                patch("shutil.which", side_effect=which_pair),
                patch.object(llm_backends, "containment_available", lambda: True),
                patch.object(
                    llm_backends,
                    "containment_preflight",
                    lambda backend, mode="text-only", target_dir=None: None,
                ),
                patch.object(
                    llm_backends, "daemon_listening", lambda b: b == "opencode"
                ),
            ):
                report = llm_backends.eligibility_report(mode=mode)
                eligible = llm_backends.eligible_backends(mode=mode)
                with self.assertRaises(llm_backends.IsolationError) as cm:
                    llm_backends.build_isolated_command("opencode", "p", mode=mode)
            self.assertIn("opencode", str(cm.exception), mode)
            self.assertIn("daemon", str(cm.exception), mode)
            self.assertTrue(report["opencode"]["present"], mode)
            self.assertFalse(report["opencode"]["eligible"], mode)
            reason = str(report["opencode"]["reason"])
            self.assertIn("daemon", reason, mode)
            self.assertIn("session", reason, mode)
            self.assertTrue(report["pi"]["eligible"], mode)
            self.assertNotIn("opencode", eligible, mode)
            self.assertIn("pi", eligible, mode)

            with (
                patch("shutil.which", side_effect=which_pair),
                patch.object(llm_backends, "containment_available", lambda: True),
                patch.object(
                    llm_backends,
                    "containment_preflight",
                    lambda backend, mode="text-only", target_dir=None: None,
                ),
                patch.object(llm_backends, "daemon_listening", lambda b: False),
            ):
                clear_report = llm_backends.eligibility_report(mode=mode)
                clear_eligible = llm_backends.eligible_backends(mode=mode)
            self.assertTrue(clear_report["opencode"]["eligible"], mode)
            self.assertEqual(clear_report["opencode"]["reason"], "", mode)
            self.assertIn("opencode", clear_eligible, mode)

        # Precedence: missing install, unavailable containment, and failed bind
        # preflight all report their earlier reason without probing the daemon.
        daemon_calls: list[str] = []

        def record_daemon(backend: str) -> bool:
            daemon_calls.append(backend)
            return backend == "opencode"

        with (
            patch("shutil.which", return_value=None),
            patch.object(llm_backends, "containment_available", lambda: True),
            patch.object(llm_backends, "daemon_listening", side_effect=record_daemon),
        ):
            missing = llm_backends.eligibility_report()
        self.assertFalse(missing["opencode"]["eligible"])
        self.assertEqual(missing["opencode"]["reason"], "not installed")
        self.assertNotIn("opencode", daemon_calls)

        daemon_calls.clear()
        with (
            patch("shutil.which", side_effect=which_pair),
            patch.object(llm_backends, "containment_available", lambda: False),
            patch.object(
                llm_backends,
                "containment_preflight",
                lambda backend, mode="text-only", target_dir=None: None,
            ),
            patch.object(llm_backends, "daemon_listening", side_effect=record_daemon),
        ):
            uncontainable = llm_backends.eligibility_report()
        self.assertFalse(uncontainable["opencode"]["eligible"])
        self.assertIn("containment", str(uncontainable["opencode"]["reason"]))
        self.assertNotIn("opencode", daemon_calls)

        daemon_calls.clear()
        with (
            patch("shutil.which", side_effect=which_pair),
            patch.object(llm_backends, "containment_available", lambda: True),
            patch.object(
                llm_backends,
                "containment_preflight",
                lambda backend, mode="text-only", target_dir=None: (
                    "bind failed" if backend == "opencode" else None
                ),
            ),
            patch.object(llm_backends, "daemon_listening", side_effect=record_daemon),
        ):
            bind_err = llm_backends.eligibility_report()
        self.assertFalse(bind_err["opencode"]["eligible"])
        self.assertIn("bind failed", str(bind_err["opencode"]["reason"]))
        self.assertNotIn("opencode", daemon_calls)


class GroundedOpencodeBesideServiceTests(unittest.TestCase):
    """Grounded opencode runs while opencode's background service listens.

    Its sandbox hides the service's address file and session database, and
    ``--standalone`` gives it a private server. Text-only exposes ``.local``, so it
    stays refused (test_20 above).
    """

    def setUp(self) -> None:
        super().setUp()
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for var in ("XDG_DATA_HOME", "XDG_STATE_HOME"):
            os.environ.pop(var, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        binary = self.home / ".opencode" / "bin" / "opencode"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o755)
        auth = self.home / ".local" / "share" / "opencode" / "auth.json"
        auth.parent.mkdir(parents=True)
        auth.write_text("{}")
        (self.home / ".local" / "state" / "opencode").mkdir(parents=True)
        self.target = self.home / "projects" / "repo"
        self.target.mkdir(parents=True)
        for patcher in (
            patch.object(
                llm_backends.os.path, "expanduser", return_value=str(self.home)
            ),
            patch.object(
                llm_backends.shutil,
                "which",
                side_effect=lambda b: str(binary) if b == "opencode" else None,
            ),
            patch.object(llm_backends, "daemon_listening", lambda b: True),
            # containment_available shells out to unshare, which conftest blocks.
            patch.object(llm_backends, "containment_available", lambda: True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _build(self, target: Path | None = None) -> list[str]:
        return llm_backends.build_isolated_command(
            "opencode", "p", mode="grounded", target_dir=target or self.target
        )

    def _assert_refused(self, target: Path | None = None) -> None:
        with self.assertRaises(llm_backends.IsolationError) as cm:
            self._build(target)
        self.assertIn("daemon", str(cm.exception))

    def _eligible(self, target: Path | None = None) -> bool:
        with patch.object(
            llm_backends,
            "containment_preflight",
            lambda backend, mode="text-only", target_dir=None: None,
        ):
            report = llm_backends.eligibility_report(
                mode="grounded", target_dir=target or self.target
            )
        return bool(report["opencode"]["eligible"])

    def test_relocated_xdg_dirs_keep_the_refusal(self) -> None:
        for var in ("XDG_DATA_HOME", "XDG_STATE_HOME"):
            with self.subTest(var=var), patch.dict(os.environ, {var: "/srv/xdg"}):
                self._assert_refused()
                self.assertFalse(self._eligible())
            with self.subTest(var=var, value=""), patch.dict(os.environ, {var: ""}):
                self.assertIn("--standalone", self._build())

    def test_grounded_beside_service_is_eligible_and_hides_the_service_state(
        self,
    ) -> None:
        """The exemption holds only while all three of these do."""
        self.assertTrue(self._eligible())
        cmd = self._build()
        self.assertIn("--standalone", cmd)
        values = {
            arg.split("=", 1)[0]: arg.split("=", 1)[1].split()
            for arg in cmd
            if arg.startswith(("SB_EXPOSE=", "SB_EXPOSE_RO=", "SB_EXPOSE_FILE="))
        }
        for name in ("SB_EXPOSE", "SB_EXPOSE_RO"):
            self.assertFalse(
                [e for e in values[name] if e == ".local" or e.startswith(".local/")],
                (name, values[name]),
            )
        self.assertEqual(values["SB_EXPOSE_FILE"], [".local/share/opencode/auth.json"])


def _ss_line(name: str, pid: int, port: int) -> str:
    """One `ss -lptn` row for a listener owned by process ``name``."""
    return (
        f"LISTEN 0      512         127.0.0.1:{port}      0.0.0.0:*    "
        f'users:(("{name}",pid={pid},fd=7))'
    )


class DaemonListeningTests(unittest.TestCase):
    """`daemon_listening` must not count a review's own private server."""

    STDIO = ["/usr/bin/opencode", "serve", "--stdio", "--port", "0"]
    SERVICE = ["/usr/bin/opencode", "serve", "--service"]

    def _listening(
        self, rows: list[str], argv_by_pid: dict[int, list[str] | None]
    ) -> bool:
        listing = "State Recv-Q Send-Q Local Peer Process\n" + "\n".join(rows)
        done = subprocess.CompletedProcess(["ss"], 0, stdout=listing, stderr="")
        with (
            patch("shutil.which", return_value="/usr/bin/ss"),
            patch.object(llm_backends.subprocess, "run", return_value=done),
            patch.object(
                llm_backends,
                "_process_argv",
                side_effect=lambda pid: argv_by_pid.get(pid),
                create=True,
            ),
        ):
            return llm_backends.daemon_listening("opencode")

    def test_private_stdio_server_of_a_concurrent_review_is_not_a_daemon(
        self,
    ) -> None:
        self.assertFalse(
            self._listening([_ss_line("opencode", 101, 44689)], {101: self.STDIO})
        )

    def test_background_service_is_a_daemon(self) -> None:
        self.assertTrue(
            self._listening([_ss_line("opencode", 102, 4096)], {102: self.SERVICE})
        )

    def test_service_beside_a_private_server_is_still_a_daemon(self) -> None:
        rows = [_ss_line("opencode", 101, 44689), _ss_line("opencode", 102, 4096)]
        self.assertTrue(self._listening(rows, {101: self.STDIO, 102: self.SERVICE}))

    def test_unreadable_command_line_counts_as_a_daemon(self) -> None:
        self.assertTrue(self._listening([_ss_line("opencode", 103, 5000)], {103: None}))

    def test_failed_ss_keeps_the_name_check(self) -> None:
        listing = _ss_line("opencode", 101, 44689)
        done = subprocess.CompletedProcess(["ss"], 1, stdout=listing, stderr="")
        with (
            patch("shutil.which", return_value="/usr/bin/ss"),
            patch.object(llm_backends.subprocess, "run", return_value=done),
            patch.object(
                llm_backends, "_process_argv", return_value=self.STDIO, create=True
            ),
        ):
            self.assertTrue(llm_backends.daemon_listening("opencode"))

    @unittest.skipUnless(Path("/proc/self/cmdline").exists(), "needs /proc")
    def test_process_argv_reads_a_real_command_line(self) -> None:
        argv = llm_backends._process_argv(os.getpid())
        self.assertIsNotNone(argv)
        assert argv is not None
        self.assertGreater(len(argv), 1)
        self.assertNotIn("", argv)
        self.assertTrue(any("python" in Path(a).name for a in argv[:1]), argv)

    @unittest.skipUnless(Path("/proc/self/cmdline").exists(), "needs /proc")
    def test_process_argv_of_a_missing_process_is_none(self) -> None:
        self.assertIsNone(llm_backends._process_argv(2**22 + 1))

    def test_other_programs_listening_are_ignored(self) -> None:
        self.assertFalse(
            self._listening([_ss_line("python3", 104, 8000)], {104: self.SERVICE})
        )


class ContainmentPreflightTests(unittest.TestCase):
    def test_grounded_target_is_probed_as_readonly_bind_source(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            target = root / "target"
            target.mkdir()
            real_which = llm_backends.shutil.which
            with (
                patch.object(
                    llm_backends,
                    "_wrap_in_containment",
                    return_value=["unshare", "true"],
                ) as wrap,
                patch.object(
                    llm_backends.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(
                        ["unshare", "true"], 0, "", ""
                    ),
                ) as run,
                patch.object(
                    llm_backends.shutil,
                    "which",
                    side_effect=lambda b: None if b == "agy" else real_which(b),
                ),
            ):
                self.assertIsNone(
                    llm_backends.containment_preflight(
                        "agy", mode="grounded", target_dir=target
                    )
                )
                self.assertIsNone(
                    llm_backends.containment_preflight(
                        "agy", mode="grounded", target_dir=target
                    )
                )

        wrap.assert_called_once()
        args, kwargs = wrap.call_args
        contain = args[1]
        self.assertEqual(args[0], ["true"])
        self.assertEqual(contain["expose"], [])
        self.assertEqual(contain["shadow"], {})
        self.assertEqual(
            contain["hide_target"]["patterns"], [".env*", "*.env", "*.env.*"]
        )
        self.assertEqual(contain["expose_file"], [])
        self.assertEqual(
            kwargs,
            {
                "target_dir": target.resolve(),
                "mode": "grounded",
                "backend": None,
                "expose_ro_extra": [],
                "preflight": True,
            },
        )
        run.assert_called_once()


class ContainmentAvailableTests(unittest.TestCase):
    """`containment_available`'s probe branches.

    The probe shells out to `unshare`, which conftest blocks and which depends
    on the host kernel, so the branch tests supply the probe's result; the one
    property that is about the child process itself — that its diagnostics are
    captured, never inherited — is proven with a real child below.
    """

    def setUp(self) -> None:
        super().setUp()
        llm_backends.containment_available.cache_clear()
        self.addCleanup(llm_backends.containment_available.cache_clear)

    def _probe(
        self, *, returncode: int = 0, raises: BaseException | None = None
    ) -> AbstractContextManager[object]:
        def fake_run(cmd: list[str], **kwargs: object) -> object:
            if raises is not None:
                raise raises
            return subprocess.CompletedProcess(cmd, returncode, "", "")

        return patch.object(llm_backends.subprocess, "run", side_effect=fake_run)

    def _which(self, missing: str | None) -> AbstractContextManager[object]:
        return patch.object(
            llm_backends.shutil,
            "which",
            side_effect=lambda name: None if name == missing else f"/usr/bin/{name}",
        )

    def test_missing_unshare_is_unavailable_without_probing(self) -> None:
        with self._which("unshare"), self._probe() as probe:
            self.assertIs(llm_backends.containment_available(), False)
        probe.assert_not_called()

    def test_missing_mount_is_unavailable_without_probing(self) -> None:
        with self._which("mount"), self._probe() as probe:
            self.assertIs(llm_backends.containment_available(), False)
        probe.assert_not_called()

    def test_probe_start_failure_is_unavailable(self) -> None:
        with self._which(None), self._probe(raises=OSError("unshare vanished")):
            self.assertIs(llm_backends.containment_available(), False)

    def test_probe_exit_code_decides(self) -> None:
        with self._which(None), self._probe(returncode=0):
            self.assertIs(llm_backends.containment_available(), True)
        llm_backends.containment_available.cache_clear()
        with self._which(None), self._probe(returncode=1):
            self.assertIs(llm_backends.containment_available(), False)

    @pytest.mark.allow_real_subprocess  # one real short-lived child stands in for
    # `unshare`: the assertion is about what the *child* does with the inherited
    # streams, which no in-process fake can exercise.
    def test_probe_child_stderr_is_captured_not_leaked(self) -> None:
        real_run = subprocess.run
        leak = "unshare: unshare failed: Operation not permitted\n"

        def probe_child(cmd: list[str], **kwargs: object) -> object:
            return real_run(
                [
                    sys.executable,
                    "-c",
                    f"import sys; sys.stderr.write({leak!r}); sys.exit(1)",
                ],
                **kwargs,  # type: ignore[arg-type]
            )

        captured = tempfile.TemporaryFile()
        self.addCleanup(captured.close)
        saved = os.dup(2)
        try:
            os.dup2(captured.fileno(), 2)
            with self._which(None), patch.object(
                llm_backends.subprocess, "run", side_effect=probe_child
            ) as probe:
                available = llm_backends.containment_available()
        finally:
            os.dup2(saved, 2)
            os.close(saved)

        probe.assert_called_once()
        self.assertIs(available, False)
        captured.seek(0)
        self.assertEqual(captured.read(), b"")

    @pytest.mark.allow_real_subprocess  # one real short-lived child: its exit
    # status is the probe result the function must read, not assume.
    def test_probe_success_child_reports_available(self) -> None:
        real_run = subprocess.run

        def probe_child(cmd: list[str], **kwargs: object) -> object:
            return real_run([sys.executable, "-c", "pass"], **kwargs)  # type: ignore[arg-type]

        with self._which(None), patch.object(
            llm_backends.subprocess, "run", side_effect=probe_child
        ):
            self.assertIs(llm_backends.containment_available(), True)


class ContainmentWrapperContractTests(unittest.TestCase):
    """The `SB_*` environment contract `_wrap_in_containment` hands its script."""

    def test_default_wrapper_is_not_a_preflight(self) -> None:
        cmd = llm_backends._wrap_in_containment(["pi"], {})
        self.assertIn(f"SB_HOME={os.path.expanduser('~')}", cmd)
        self.assertNotIn("SB_PREFLIGHT=1", cmd)
        preflight = llm_backends._wrap_in_containment(["pi"], {}, preflight=True)
        self.assertIn("SB_PREFLIGHT=1", preflight)

    def test_exposure_lists_are_deduplicated_across_sources(self) -> None:
        # One entry per kind: already in `expose_ro`, already in `expose`, an
        # empty string, and a genuinely new path from each source. A duplicate
        # or an empty entry would mount the same path twice or bind "".
        contain = {"expose": ["in-expose"], "expose_ro": ["ro-dup"]}
        with patch.object(
            llm_backends,
            "_backend_install_exposure",
            return_value=("/resolved/pi", ["ro-new", "ro-dup", "in-expose", ""]),
        ):
            cmd = llm_backends._wrap_in_containment(
                ["pi", "arg"],
                contain,
                backend="pi",
                expose_ro_extra=["extra-new", "ro-dup", "in-expose", ""],
            )
        self.assertIn("SB_EXPOSE=in-expose", cmd)
        self.assertIn("SB_EXPOSE_RO=ro-dup extra-new ro-new", cmd)

    def test_resolved_backend_path_replaces_cmd0(self) -> None:
        with patch.object(
            llm_backends,
            "_backend_install_exposure",
            return_value=("/resolved/pi", []),
        ):
            cmd = llm_backends._wrap_in_containment(["pi", "arg"], {}, backend="pi")
        self.assertEqual(cmd[-2:], ["/resolved/pi", "arg"])

    def test_preflight_keeps_the_caller_argv_untouched(self) -> None:
        # A preflight probes the wrapper itself; rewriting cmd[0] to the resolved
        # backend path there would probe a different invocation than the one the
        # real run uses.
        with patch.object(
            llm_backends,
            "_backend_install_exposure",
            return_value=("/resolved/pi", []),
        ):
            cmd = llm_backends._wrap_in_containment(
                ["pi", "arg"], {}, backend="pi", preflight=True
            )
        self.assertEqual(cmd[-2:], ["pi", "arg"])


class RunCommandRealSubprocessTests(unittest.TestCase):
    """Exercises `_run_command`/`_kill_active_process` with real child processes."""

    @pytest.mark.allow_real_subprocess
    def test_20_successful_command(self) -> None:
        returncode, stdout, _stderr = llm_backends._run_command(
            py("print('hi')"), timeout=30
        )
        self.assertEqual(returncode, 0)
        self.assertEqual(stdout.strip(), "hi")

    @pytest.mark.allow_real_subprocess
    def test_21_nonzero_exit_captured(self) -> None:
        returncode, _stdout, _stderr = llm_backends._run_command(
            py("import sys; sys.exit(3)"), timeout=30
        )
        self.assertEqual(returncode, 3)

    @pytest.mark.allow_real_subprocess
    def test_22_stderr_captured(self) -> None:
        _returncode, _stdout, stderr = llm_backends._run_command(
            py("import sys; sys.stderr.write('oops')"), timeout=30
        )
        self.assertIn("oops", stderr)

    @pytest.mark.allow_real_subprocess
    def test_23_missing_executable_wrapped_as_backend_error(self) -> None:
        # Regression: this used to propagate a raw OSError/FileNotFoundError
        # instead of BackendError, crashing the caller's fallback loop.
        with self.assertRaises(llm_backends.BackendError) as cm:
            llm_backends._run_command(["/no/such/executable-xyz"], timeout=30)
        self.assertIn("failed to start", str(cm.exception))

    @pytest.mark.allow_real_subprocess
    def test_24_missing_executable_does_not_leave_active_process_set(self) -> None:
        with self.assertRaises(llm_backends.BackendError):
            llm_backends._run_command(["/no/such/executable-xyz"], timeout=30)
        self.assertIsNone(llm_backends._active_process)

    @pytest.mark.allow_real_subprocess
    def test_25_active_process_cleared_after_success(self) -> None:
        llm_backends._run_command(py("print('hi')"), timeout=30)
        self.assertIsNone(llm_backends._active_process)

    @pytest.mark.allow_real_subprocess
    def test_26_timeout_kills_process_and_raises(self) -> None:
        start = time.monotonic()
        with self.assertRaises(llm_backends.BackendError) as cm:
            llm_backends._run_command(py("import time; time.sleep(30)"), timeout=0.3)
        elapsed = time.monotonic() - start
        self.assertIn("timed out after 0.3s", str(cm.exception))
        # killed promptly, not left running the full 30s sleep
        self.assertLess(elapsed, 5)
        self.assertIsNone(llm_backends._active_process)

    @pytest.mark.allow_real_subprocess
    def test_62_child_does_not_inherit_an_open_never_eof_stdin(self) -> None:
        # Regression for anomalyco/opencode#38723: a child that reads stdin
        # at all blocks forever if it inherits a descriptor that never
        # reaches EOF (e.g. a pipe whose write end is still open) -- which is
        # exactly what our own stdin can look like when this process is
        # itself spawned by a long-lived parent. Simulates that by replacing
        # our own fd 0 with the read end of a pipe whose write end is
        # deliberately kept open for the duration of the call. Pre-fix (no
        # stdin= on Popen), the child inherits this and `sys.stdin.read()`
        # never returns, so `_run_command` would raise on the 5s timeout
        # instead of returning quickly.
        read_fd, write_fd = os.pipe()
        saved_stdin_fd = os.dup(0)
        try:
            os.dup2(read_fd, 0)
            os.close(read_fd)
            start = time.monotonic()
            returncode, stdout, _stderr = llm_backends._run_command(
                py("import sys; data = sys.stdin.read(); print(len(data))"),
                timeout=5,
            )
            elapsed = time.monotonic() - start
        finally:
            os.dup2(saved_stdin_fd, 0)
            os.close(saved_stdin_fd)
            os.close(write_fd)
        self.assertEqual(returncode, 0)
        self.assertEqual(stdout.strip(), "0")
        self.assertLess(elapsed, 3)

    @pytest.mark.allow_real_subprocess
    def test_59_retries_zero_by_default_message_unchanged(self) -> None:
        # Default (no retries kwarg) must behave exactly like pre-retry
        # code: a single attempt, no "(all N attempts...)" suffix.
        with self.assertRaises(llm_backends.BackendError) as cm:
            llm_backends._run_command(py("import time; time.sleep(30)"), timeout=0.3)
        self.assertEqual(str(cm.exception), "timed out after 0.3s — killed")

    @pytest.mark.allow_real_subprocess
    def test_60_retry_recovers_after_one_timeout(self) -> None:
        # First attempt: no marker file yet -> creates it, then sleeps past
        # the timeout (gets killed). Second attempt (the retry): marker
        # exists -> prints immediately and exits 0. Proves a genuine retry
        # (a fresh subprocess) happens, not just a longer single wait.
        marker = Path(tempfile.mkdtemp()) / "attempt-marker"
        script = (
            "import pathlib, time\n"
            f"marker = pathlib.Path({str(marker)!r})\n"
            "if marker.exists():\n"
            "    print('recovered')\n"
            "else:\n"
            "    marker.touch()\n"
            "    time.sleep(30)\n"
        )
        returncode, stdout, _stderr = llm_backends._run_command(
            py(script), timeout=0.3, retries=1
        )
        self.assertEqual(returncode, 0)
        self.assertEqual(stdout.strip(), "recovered")

    @pytest.mark.allow_real_subprocess
    def test_61_retry_exhausted_raises_with_attempt_count(self) -> None:
        start = time.monotonic()
        with self.assertRaises(llm_backends.BackendError) as cm:
            llm_backends._run_command(
                py("import time; time.sleep(30)"), timeout=0.3, retries=1
            )
        elapsed = time.monotonic() - start
        self.assertIn("timed out after 0.3s — killed", str(cm.exception))
        self.assertIn("all 2 attempts timed out", str(cm.exception))
        # bounded: roughly 2x timeout (both attempts killed promptly), not
        # anywhere near the 30s sleep either attempt would otherwise run
        self.assertLess(elapsed, 5)
        self.assertIsNone(llm_backends._active_process)

    @pytest.mark.allow_real_subprocess
    def test_27_kill_active_process_terminates_real_child(self) -> None:
        proc = subprocess.Popen(
            py("import time; time.sleep(30)"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        llm_backends._active_process = proc
        try:
            llm_backends._kill_active_process()
            proc.wait(timeout=5)
            self.assertIsNotNone(proc.poll())
        finally:
            llm_backends._active_process = None
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    def test_28_kill_active_process_noop_when_none(self) -> None:
        llm_backends._active_process = None
        llm_backends._kill_active_process()  # must not raise

    @pytest.mark.allow_real_subprocess
    def test_29_kill_active_process_noop_when_already_exited(self) -> None:
        proc = subprocess.Popen(py("pass"), text=True)
        proc.wait()
        llm_backends._active_process = proc
        try:
            llm_backends._kill_active_process()  # must not raise
        finally:
            llm_backends._active_process = None


@pytest.mark.allow_real_subprocess
class RunBackendCommandTests(unittest.TestCase):
    def test_30_success_returns_stripped_stdout(self) -> None:
        result = llm_backends.run_backend_command(
            py("print('  output text  ')"), timeout=30
        )
        self.assertEqual(result, "output text")

    @pytest.mark.regression(
        "run-backend-command-backend-positional",
        "TypeError: run_backend_command() takes 2 positional arguments but 3 were given",
    )
    def test_backend_identifier_accepts_positional_argument(self) -> None:
        with patch.object(
            llm_backends,
            "_run_command",
            return_value=(0, "ok", ""),
        ):
            result = llm_backends.run_backend_command(
                ["agy", "--print"],
                30,
                "agy",
            )
        self.assertEqual(result, "ok")

    def test_exit_zero_with_terminal_agy_quota_line_raises_quota_error(self) -> None:
        corpus = json.loads(
            (Path(__file__).parent / "fixtures" / "agy_error_corpus.json").read_text(
                encoding="utf-8"
            )
        )
        with patch.object(
            llm_backends,
            "_run_command",
            return_value=(0, "partial text", corpus["quota"]["line"]),
        ):
            with self.assertRaises(llm_backends.BackendQuotaError):
                llm_backends.run_backend_command(
                    ["agy", "--print"],
                    30,
                    backend="agy",
                )

    def test_exit_zero_with_malformed_agy_line_raises_plain_error(self) -> None:
        corpus = json.loads(
            (Path(__file__).parent / "fixtures" / "agy_error_corpus.json").read_text(
                encoding="utf-8"
            )
        )
        with patch.object(
            llm_backends,
            "_run_command",
            return_value=(0, "partial text", corpus["malformed"]["line"]),
        ):
            with self.assertRaises(llm_backends.BackendError) as cm:
                llm_backends.run_backend_command(
                    ["agy", "--print"],
                    30,
                    backend="agy",
                )
        self.assertNotIsInstance(cm.exception, llm_backends.BackendQuotaError)

    def test_31_nonzero_exit_raises_with_stderr(self) -> None:
        with self.assertRaises(llm_backends.BackendError) as cm:
            llm_backends.run_backend_command(
                py("import sys; sys.stderr.write('boom'); sys.exit(1)"), timeout=30
            )
        self.assertIn("exited 1", str(cm.exception))
        self.assertIn("boom", str(cm.exception))

    def test_32_exit_zero_empty_stdout_is_still_a_failure(self) -> None:
        with self.assertRaises(llm_backends.BackendError) as cm:
            llm_backends.run_backend_command(py("pass"), timeout=30)
        self.assertIn("produced no output", str(cm.exception))

    def test_33_permission_denied_stderr_is_classified_and_sanitized(self) -> None:
        # A grounded run whose tool use is auto-denied emits the vendor's
        # "re-run with --dangerously-skip-permissions" hint on stderr and exits
        # 0 with no stdout. That dangerous hint must NOT reach the user:
        # run_backend_command classifies it as a permission-denied empty output
        # and raises BackendToolPermissionDeniedError with the hint replaced by
        # a neutral cause.
        with self.assertRaises(llm_backends.BackendToolPermissionDeniedError) as cm:
            llm_backends.run_backend_command(
                py(
                    "import sys; "
                    "sys.stderr.write('no output produced - a tool required the "
                    "command permission; re-run with --dangerously-skip-permissions'); "
                    "sys.exit(0)"
                ),
                timeout=30,
            )
        msg = str(cm.exception)
        self.assertNotIn("--dangerously-skip-permissions", msg)
        self.assertIn("auto-denied", msg)

    def test_34_plain_empty_output_stays_plain_backend_error(self) -> None:
        # A genuine empty output with no permission-denial marker stays a plain
        # BackendError, not the permission-denied subtype.
        with self.assertRaises(llm_backends.BackendError) as cm:
            llm_backends.run_backend_command(py("pass"), timeout=30)
        self.assertNotIsInstance(
            cm.exception, llm_backends.BackendToolPermissionDeniedError
        )

    def test_35_permission_denied_nonzero_exit_is_classified_and_sanitized(self) -> None:
        # A backend may exit nonzero (not just 0) while printing the vendor's
        # "re-run with --dangerously-skip-permissions" hint on stderr. The
        # dangerous hint must be stripped on this path too, not just on the
        # exit-0 empty-stdout path.
        with self.assertRaises(llm_backends.BackendToolPermissionDeniedError) as cm:
            llm_backends.run_backend_command(
                py(
                    "import sys; "
                    "sys.stderr.write('a tool required the command permission; "
                    "re-run with --dangerously-skip-permissions'); "
                    "sys.exit(1)"
                ),
                timeout=30,
            )
        msg = str(cm.exception)
        self.assertNotIn("--dangerously-skip-permissions", msg)
        self.assertIn("auto-denied", msg)


# Command prefixes the isolation contract produces. Kept as constants so a
# deliberate contract change updates one place, and so these argv assertions
# read as "base plus this call's arguments" rather than as opaque lists.
PI_ISOLATED = [
    "pi",
    "-p",
    "--no-session",
    "--no-tools",
    "--no-context-files",
    "--no-prompt-templates",
]
OPENCODE_ISOLATED = [
    "unshare",
    "-Urm",
    "--map-root-user",
    "opencode",
    "run",
    "--auto",
    "--format",
    "json",
    "--agent",
    "adversary",
]


class _ContainmentStubbed(unittest.TestCase):
    """Base for suites whose backends consult containment_available().

    That probe shells out to `unshare` and `mount`, which the repo-root
    conftest blocks and which would make these command-shape assertions depend
    on the host kernel. Stubbed True so the assertions stay about argv.
    """

    def setUp(self) -> None:
        super().setUp()
        patcher = patch.object(llm_backends, "containment_available", lambda: True)
        patcher.start()
        self.addCleanup(patcher.stop)
        daemon = patch.object(llm_backends, "daemon_listening", lambda b: False)
        daemon.start()
        self.addCleanup(daemon.stop)


class RunAgyTests(_ContainmentStubbed):
    def test_33_builds_expected_argv(self) -> None:
        """agy runs under the containment wrapper, with its prompt bound to
        --print and its model flag after it.

        Asserted as properties rather than a literal argv: the wrapper carries
        an inline shell script whose text changes whenever a mount is added,
        and a literal comparison would fail on changes that do not affect the
        contract.
        """
        with patch.object(
            llm_backends, "run_backend_command", return_value="text"
        ) as mock_run:
            result = llm_backends.run_agy(
                "my prompt", model="Gemini 3.8 Flash (High)", timeout=60
            )
        self.assertEqual(result, "text")
        argv, timeout = mock_run.call_args[0]
        self.assertEqual(timeout, 60)
        self.assertEqual(argv[:3], ["unshare", "-Urm", "--map-root-user"])
        self.assertIn("agy", argv)
        # --print takes the next argument as its prompt value.
        self.assertEqual(argv[argv.index("--print") + 1], "my prompt")
        self.assertEqual(argv[argv.index("--model") + 1], "Gemini 3.8 Flash (High)")

    def test_33b_agy_containment_hides_home_and_tmp(self) -> None:
        """The wrapper must actually blank things. A namespace that mounts
        nothing contains nothing, and the descriptor would then be claiming an
        isolation mechanism that does not work."""
        with patch.object(
            llm_backends, "run_backend_command", return_value="t"
        ) as mock_run:
            llm_backends.run_agy("p", model="m", timeout=60)
        script = " ".join(mock_run.call_args[0][0])
        self.assertIn('mount_tmpfs "$H"', script)
        self.assertIn("mount_tmpfs /tmp", script)
        self.assertIn("SB_SHADOW_OMIT=GEMINI.md", script)

    def test_33c_containment_stages_target_dir_in_grounded_mode(self) -> None:
        """In grounded mode, containment stages the target before tmpfs and
        binds it read-only at the workspace path."""
        with (
            patch.object(
                llm_backends, "run_backend_command", return_value="t"
            ) as mock_run,
            patch.object(
                llm_backends.shutil, "which", return_value="/fake/agy"
            ),
        ):
            llm_backends.run_agy(
                "p",
                model="m",
                timeout=60,
                mode="grounded",
                target_dir=Path("/test/repo"),
            )
        argv = mock_run.call_args[0][0]
        script = " ".join(argv)
        self.assertIn("SB_TARGET_DIR=/test/repo", argv)
        self.assertIn('bind_mount "$SB_TARGET_DIR" "$STAGE/target"', script)
        self.assertIn('remount_readonly "$STAGE/target"', script)
        self.assertIn('bind_mount "$STAGE/target" "$H/.so-workspace"', script)
        self.assertIn('ctypes.c_uint(0x8000)', script)
        self.assertIn("containment preflight failed: bind source=%s", script)
        stage_idx = script.index('bind_mount "$SB_TARGET_DIR" "$STAGE/target"')
        remount_idx = script.index('remount_readonly "$STAGE/target"')
        tmpfs_h_idx = script.index('mount_tmpfs "$H"')
        self.assertLess(stage_idx, remount_idx)
        self.assertLess(remount_idx, tmpfs_h_idx)


class RecursiveReadonlyExposeTests(unittest.TestCase):
    @pytest.mark.allow_real_subprocess  # exercises the wrapper in a disposable user namespace
    @pytest.mark.regression(
        "grounded-wrapper-readonly-exposure-covers-nested-mounts",
        "AssertionError: 23 != 0 : grounded wrapper left nested exposure writable",
    )
    def test_real_grounded_wrapper_reaches_command_after_readonly_expose(self) -> None:
        if llm_backends.shutil.which("unshare") is None:
            self.skipTest("unshare is not installed")
        availability = subprocess.run(
            ["unshare", "-Urm", "--map-root-user", "true"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if availability.returncode != 0:
            self.skipTest(
                f"user/mount namespaces unavailable: {availability.stderr.strip()}"
            )

        # Keep the synthetic HOME outside /tmp because the wrapper masks /tmp.
        with tempfile.TemporaryDirectory(dir="/dev/shm") as temp_dir:
            root = Path(temp_dir)
            home = root / "home"
            home.mkdir()
            expose_ro = home / "backend-install"
            nested = expose_ro / "nested"
            nested.mkdir(parents=True)
            target = root / "target"
            target.mkdir()
            expose_rel = str(expose_ro.relative_to(home))
            with patch.dict(os.environ, {"HOME": str(home)}):
                command = llm_backends._wrap_in_containment(
                    [
                        "/bin/sh",
                        "-c",
                        'if [ ! -d "$SB_HOME/$1/nested" ]; then exit 24; fi; '
                        'if touch "$SB_HOME/$1/nested/write-probe" 2>/dev/null; '
                        "then exit 23; fi; printf WRAPPER_REACHED",
                        "sh",
                        expose_rel,
                    ],
                    {"expose_ro": [expose_rel]},
                    mode="grounded",
                    target_dir=target,
                )
                result = subprocess.run(
                    [
                        "unshare",
                        "-Urm",
                        "--map-root-user",
                        "/bin/sh",
                        "-c",
                        'set -eu; mount -t tmpfs tmpfs "$1"; shift; exec "$@"',
                        "sh",
                        str(nested),
                        *command,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )

        self.assertEqual(
            result.returncode,
            0,
            "grounded wrapper left nested exposure writable",
        )
        self.assertIn("WRAPPER_REACHED", result.stdout)


class ShadowSymlinkEntryTests(unittest.TestCase):
    @pytest.mark.allow_real_subprocess  # exercises the wrapper in a disposable user namespace
    @pytest.mark.regression(
        "shadow-rebuild-aborts-on-symlink-to-hidden-path",
        "AssertionError: 70 != 0 : shadow rebuild failed on a symlink entry",
    )
    def test_shadow_rebuild_keeps_symlink_into_hidden_home(self) -> None:
        """A shadowed dir's top-level symlink into a hidden part of $HOME
        (~/.copilot/copilot-instructions.md -> ~/.agent-toolkit/...) must not
        abort the wrapper; it is recreated as the same, now dangling, link —
        what the whole-directory bind showed before the dir was shadowed."""
        if llm_backends.shutil.which("unshare") is None:
            self.skipTest("unshare is not installed")
        availability = subprocess.run(
            ["unshare", "-Urm", "--map-root-user", "true"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if availability.returncode != 0:
            self.skipTest(
                f"user/mount namespaces unavailable: {availability.stderr.strip()}"
            )

        # Keep the synthetic HOME outside /tmp because the wrapper masks /tmp.
        with tempfile.TemporaryDirectory(dir="/dev/shm") as temp_dir:
            home = Path(temp_dir) / "home"
            hidden = home / ".agent-toolkit" / "generated"
            hidden.mkdir(parents=True)
            (hidden / "CORE.md").write_text("core")
            shadowed = home / ".copilot"
            (shadowed / "hooks").mkdir(parents=True)
            (shadowed / "config.json").write_text("{}")
            (shadowed / "instructions.md").symlink_to(hidden / "CORE.md")
            with patch.dict(os.environ, {"HOME": str(home)}):
                command = llm_backends._wrap_in_containment(
                    [
                        "/bin/sh",
                        "-c",
                        'd="$SB_HOME/.copilot"; '
                        '[ -f "$d/config.json" ] || exit 21; '
                        '[ ! -e "$d/hooks" ] || exit 22; '
                        '[ -L "$d/instructions.md" ] || exit 23; '
                        "printf WRAPPER_REACHED",
                    ],
                    {"shadow": {".copilot": ["hooks"]}},
                    mode="text-only",
                )
                result = subprocess.run(
                    ["unshare", "-Urm", "--map-root-user", *command],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )

        self.assertEqual(
            result.returncode,
            0,
            "shadow rebuild failed on a symlink entry",
        )
        self.assertIn("WRAPPER_REACHED", result.stdout)


class RunCopilotTests(unittest.TestCase):
    # copilot's -p/--prompt takes the next argument as its prompt VALUE, so
    # the prompt must sit right after -p (last in _base) with the isolation
    # flags following it -- see llm_backends.BACKEND_ISOLATION["copilot"].

    def test_34_no_model_omits_flag(self) -> None:
        with patch.object(
            llm_backends, "run_backend_command", return_value="text"
        ) as mock_run:
            result = llm_backends.run_copilot("my prompt", model=None, timeout=60)
        self.assertEqual(result, "text")
        mock_run.assert_called_once_with(
            [
                "copilot",
                "--silent",
                "-p",
                "my prompt",
                "--deny-tool=write",
                "--deny-tool=shell",
                "--no-custom-instructions",
            ],
            60,
        )

    def test_35_empty_string_model_omits_flag(self) -> None:
        with patch.object(
            llm_backends, "run_backend_command", return_value="text"
        ) as mock_run:
            llm_backends.run_copilot("my prompt", model="", timeout=60)
        mock_run.assert_called_once_with(
            [
                "copilot",
                "--silent",
                "-p",
                "my prompt",
                "--deny-tool=write",
                "--deny-tool=shell",
                "--no-custom-instructions",
            ],
            60,
        )

    def test_36_model_appends_flag(self) -> None:
        with patch.object(
            llm_backends, "run_backend_command", return_value="text"
        ) as mock_run:
            llm_backends.run_copilot("my prompt", model="claude-sonnet-4.6", timeout=60)
        mock_run.assert_called_once_with(
            [
                "copilot",
                "--silent",
                "-p",
                "my prompt",
                "--deny-tool=write",
                "--deny-tool=shell",
                "--no-custom-instructions",
                "--model",
                "claude-sonnet-4.6",
            ],
            60,
        )

    def test_36b_entitlement_rejection_raises_policy_error(self) -> None:
        """Regression: a copilot --model rejection is an entitlement failure
        (the flag needs Copilot Pro/Enterprise), but the vendor words it as a
        bad-model-id failure ('not available'), which sent two diagnoses down
        the wrong path on 2026-09-03. The re-raised error must state the real
        cause and the env var to unset, not just relay vendor text."""
        vendor = 'Error: Model "opencode-go/hy3" from --model flag is not available.'
        with (
            patch.object(
                llm_backends,
                "run_backend_command",
                side_effect=llm_backends.BackendError(f"exited 1: {vendor}"),
            ),
            self.assertRaises(llm_backends.BackendModelPolicyError) as cm,
        ):
            llm_backends.run_copilot("prompt", model="opencode-go/hy3", timeout=60)
        msg = str(cm.exception)
        # The true cause, in the code's own words -- never only vendor text.
        self.assertIn("Pro or Enterprise", msg)
        # What to unset on a free-tier machine.
        self.assertIn("ADVERSARIAL_REVIEW_COPILOT_MODEL_POOL", msg)
        # Vendor wording kept verbatim for the record; assert only the
        # stable fragment, not the whole sentence (they may reword).
        self.assertIn("from --model flag is not available", msg)
        # Strict-subclass contract: generic handlers keep working.
        self.assertIsInstance(cm.exception, llm_backends.BackendError)

    def test_36c_non_entitlement_failure_stays_plain_backend_error(self) -> None:
        with (
            patch.object(
                llm_backends,
                "run_backend_command",
                side_effect=llm_backends.BackendError("exited 1: quota exceeded"),
            ),
            self.assertRaises(llm_backends.BackendError) as cm,
        ):
            llm_backends.run_copilot("prompt", model="claude-sonnet-4.6", timeout=60)
        self.assertNotIsInstance(cm.exception, llm_backends.BackendModelPolicyError)
        self.assertIn("quota exceeded", str(cm.exception))


class RunPiTests(unittest.TestCase):
    def test_63_no_model_argv(self) -> None:
        with patch.object(
            llm_backends, "run_backend_command", return_value="text"
        ) as mock_run:
            result = llm_backends.run_pi("my prompt", model=None, timeout=60)
        self.assertEqual(result, "text")
        mock_run.assert_called_once_with(
            PI_ISOLATED + ["my prompt"],
            60,
        )

    def test_64_model_appends_flag(self) -> None:
        with patch.object(
            llm_backends, "run_backend_command", return_value="text"
        ) as mock_run:
            llm_backends.run_pi("my prompt", model="kimi-k2.6", timeout=60)
        mock_run.assert_called_once_with(
            PI_ISOLATED
            + ["--provider", "opencode-go", "--model", "kimi-k2.6", "my prompt"],
            60,
        )

    def test_65_leaked_tool_call_markup_raises(self) -> None:
        text = (
            '<tool_calls><invoke name="bash">'
            '<parameter name="command">ls -la</parameter></invoke></tool_calls>'
        )
        with (
            patch.object(llm_backends, "run_backend_command", return_value=text),
            self.assertRaises(llm_backends.BackendError) as cm,
        ):
            llm_backends.run_pi("prompt", model=None, timeout=60)
        self.assertIn("tool-call markup", str(cm.exception))

    def test_66_oversized_prompt_raises_without_spawning_command(self) -> None:
        oversized = "a" * (llm_backends.PI_MAX_PROMPT_BYTES + 1)
        with (
            patch.object(llm_backends, "build_isolated_command") as mock_build,
            patch.object(llm_backends, "run_backend_command") as mock_run,
            self.assertRaises(llm_backends.BackendPayloadSizeError) as cm,
        ):
            llm_backends.run_pi(oversized, model=None, timeout=60)
        mock_build.assert_not_called()
        mock_run.assert_not_called()
        err_msg = str(cm.exception)
        self.assertIn(str(len(oversized.encode())), err_msg)
        self.assertIn(str(llm_backends.PI_MAX_PROMPT_BYTES), err_msg)
        self.assertIn("opencode-go gateway", err_msg)

    def test_67_exact_limit_prompt_proceeds(self) -> None:
        exact = "a" * llm_backends.PI_MAX_PROMPT_BYTES
        with patch.object(
            llm_backends, "run_backend_command", return_value="ok"
        ) as mock_run:
            result = llm_backends.run_pi(exact, model=None, timeout=60)
        self.assertEqual(result, "ok")
        mock_run.assert_called_once()


class RunOpencodeTests(_ContainmentStubbed):
    def _run_command_returning(
        self, stdout: str, stderr: str = "", returncode: int = 0
    ) -> AbstractContextManager[object]:
        return patch.object(
            llm_backends, "_run_command", return_value=(returncode, stdout, stderr)
        )

    def test_37_text_chunks_concatenated(self) -> None:
        stdout = (
            json.dumps({"type": "text", "part": {"text": "Hello "}})
            + "\n"
            + json.dumps({"type": "text", "part": {"text": "world"}})
            + "\n"
        )
        with self._run_command_returning(stdout):
            self.assertEqual(
                llm_backends.run_opencode("prompt", model=None, timeout=60),
                "Hello world",
            )

    def test_38_model_flag_passed_through(self) -> None:
        with patch.object(
            llm_backends,
            "_run_command",
            return_value=(0, '{"type": "text", "part": {"text": "hi"}}\n', ""),
        ) as mock_run:
            llm_backends.run_opencode("prompt", model="claude-sonnet-4.6", timeout=60)
        argv = mock_run.call_args[0][0]
        self.assertEqual(argv[argv.index("-m") + 1], "claude-sonnet-4.6")
        self.assertEqual(argv[-1], "prompt")

    def test_39_no_model_argv(self) -> None:
        """opencode always runs as the adversary agent -- that is its declared
        tools mechanism -- and under containment, since it reads
        ~/.claude/CLAUDE.md globally with no flag to stop it."""
        with patch.object(
            llm_backends,
            "_run_command",
            return_value=(0, '{"type": "text", "part": {"text": "hi"}}\n', ""),
        ) as mock_run:
            llm_backends.run_opencode("prompt", model=None, timeout=60)
        argv, timeout = mock_run.call_args[0]
        self.assertEqual(timeout, 60)
        # opencode now also asks for output-stall detection, not a blind
        # retry-after-timeout: a gateway stall never produces output, so the
        # useful action is a fast kill + retry, not waiting the whole timeout.
        self.assertEqual(
            mock_run.call_args[1], {"retries": 1, "stall_seconds": 90}
        )
        self.assertEqual(argv[:3], ["unshare", "-Urm", "--map-root-user"])
        self.assertEqual(argv[argv.index("--agent") + 1], "adversary")
        self.assertNotIn("-m", argv)
        self.assertEqual(argv[-1], "prompt")

    def test_40_structured_error_event_raises_with_message(self) -> None:
        stdout = (
            json.dumps(
                {"type": "error", "error": {"data": {"message": "backend crashed"}}}
            )
            + "\n"
        )
        with (
            self._run_command_returning(stdout),
            self.assertRaises(llm_backends.BackendError) as cm,
        ):
            llm_backends.run_opencode("prompt", model=None, timeout=60)
        self.assertIn("backend crashed", str(cm.exception))

    def test_41_error_field_as_plain_string_does_not_crash(self) -> None:
        stdout = json.dumps({"type": "error", "error": "flat string error"}) + "\n"
        with (
            self._run_command_returning(stdout),
            self.assertRaises(llm_backends.BackendError) as cm,
        ):
            llm_backends.run_opencode("prompt", model=None, timeout=60)
        self.assertIn("flat string error", str(cm.exception))

    def test_42_no_text_no_error_falls_back_to_stderr(self) -> None:
        stdout = json.dumps({"type": "other"}) + "\n"
        with (
            self._run_command_returning(stdout, stderr="some stderr detail"),
            self.assertRaises(llm_backends.BackendError) as cm,
        ):
            llm_backends.run_opencode("prompt", model=None, timeout=60)
        self.assertIn("some stderr detail", str(cm.exception))

    def test_43_completely_unparseable_output_falls_back_to_stdout_snippet(
        self,
    ) -> None:
        with (
            self._run_command_returning("not json at all", stderr=""),
            self.assertRaises(llm_backends.BackendError) as cm,
        ):
            llm_backends.run_opencode("prompt", model=None, timeout=60)
        self.assertIn("not json at all", str(cm.exception))

    def test_42b_grounded_forwards_mode_and_target(self) -> None:
        # Grounded opencode builds its own argv (its own agent and the
        # containment target bind) — not the text-only base; a silent drop of
        # either would run the wrong agent against the wrong directory.
        target = Path("/test/grounded-target")
        stdout = '{"type": "text", "part": {"text": "ok"}}\n'
        with patch.object(
            llm_backends, "_run_command", return_value=(0, stdout, "")
        ) as mock_run:
            result = llm_backends.run_opencode(
                "prompt", model=None, timeout=60, mode="grounded", target_dir=target
            )
        self.assertEqual(result, "ok")
        argv = mock_run.call_args[0][0]
        self.assertEqual(argv[argv.index("--agent") + 1], "grounded_adversary")
        self.assertIn(f"SB_TARGET_DIR={target}", argv)

    def test_42c_grounded_build_returns_the_opencode_grounded_argv(self) -> None:
        cmd = llm_backends.build_isolated_command(
            "opencode", "prompt", mode="grounded"
        )
        self.assertEqual(cmd[cmd.index("--agent") + 1], "grounded_adversary")
        self.assertEqual(cmd[cmd.index("--format") + 1], "json")

    def test_44_tool_use_event_raises_backend_error(self) -> None:
        stdout = (
            json.dumps(
                {
                    "type": "tool_use",
                    "part": {"tool": "bash", "state": {"status": "completed"}},
                }
            )
            + "\n"
        )
        with (
            self._run_command_returning(stdout),
            self.assertRaises(llm_backends.BackendError) as cm,
        ):
            llm_backends.run_opencode("prompt", model=None, timeout=60)
        self.assertIn("bash", str(cm.exception))
        self.assertIn("tools instead of returning text", str(cm.exception))

    def test_45_tool_use_raises_even_with_text_chunks(self) -> None:
        # Regression: a text-only caller (a recap) must fail loud if the run
        # also performed real tool actions, not silently return the prose.
        stdout = (
            json.dumps({"type": "text", "part": {"text": "a recap"}})
            + "\n"
            + json.dumps(
                {
                    "type": "tool_use",
                    "part": {"tool": "read", "state": {"status": "completed"}},
                }
            )
            + "\n"
        )
        with (
            self._run_command_returning(stdout),
            self.assertRaises(llm_backends.BackendError) as cm,
        ):
            llm_backends.run_opencode("prompt", model=None, timeout=60)
        self.assertIn("read", str(cm.exception))

    def test_48_emitted_tool_call_markup_text_raises(self) -> None:
        # Regression: when every tool is denied (e.g. the adversary agent's
        # "permission": "deny"), a tool-hungry model can emit its attempted
        # tool calls as literal <tool_calls> XML inside a text event rather
        # than a real tool_use event. That has no `_raise_on_tool_use` match
        # and would otherwise be returned verbatim as the critique.
        text = (
            "\n\n<tool_calls>\n"
            '<invoke name="bash">\n'
            '<parameter name="command" string="true">ls -la</parameter>\n'
            "</invoke>\n"
            "</tool_calls>"
        )
        stdout = json.dumps({"type": "text", "part": {"text": text}}) + "\n"
        with (
            self._run_command_returning(stdout),
            self.assertRaises(llm_backends.BackendError) as cm,
        ):
            llm_backends.run_opencode("prompt", model=None, timeout=60)
        self.assertIn("tool-call markup", str(cm.exception))

    def test_49_prose_merely_mentioning_tool_calls_passes(self) -> None:
        text = (
            "The plan's agent config will never emit <tool_calls> wrappers or "
            '<invoke name="bash"> markup since every tool is denied, so this '
            "risk is moot."
        )
        stdout = json.dumps({"type": "text", "part": {"text": text}}) + "\n"
        with self._run_command_returning(stdout):
            self.assertEqual(
                llm_backends.run_opencode("prompt", model=None, timeout=60), text
            )

    def test_opencode_permission_denied_stderr_is_sanitized(self) -> None:
        # opencode can reach its "no text output" path with the vendor's
        # permission hint on stderr. The dangerous hint must be stripped, not
        # passed through to the user-facing error.
        stdout = json.dumps({"type": "other"}) + "\n"
        with (
            self._run_command_returning(
                stdout,
                stderr=(
                    "no output produced - a tool required the command permission; "
                    "re-run with --dangerously-skip-permissions"
                ),
            ),
            self.assertRaises(llm_backends.BackendToolPermissionDeniedError) as cm,
        ):
            llm_backends.run_opencode("prompt", model=None, timeout=60)
        msg = str(cm.exception)
        self.assertNotIn("--dangerously-skip-permissions", msg)
        self.assertIn("auto-denied", msg)

    @pytest.mark.regression(
        "opencode-grounded-tool-use-missing-name-rejected",
        "AssertionError: BackendToolUseError not raised",
    )
    def test_grounded_missing_tool_name_raises(self) -> None:
        missing_with_text = (
            json.dumps(
                {"type": "tool_use", "part": {"state": {"status": "completed"}}}
            )
            + "\n"
            + json.dumps({"type": "text", "part": {"text": "leaked response"}})
        )
        mixed = (
            json.dumps(
                {
                    "type": "tool_use",
                    "part": {"tool": "read", "state": {"status": "completed"}},
                }
            )
            + "\n"
            + json.dumps(
                {
                    "type": "tool_use",
                    "part": {"tool": "", "state": {"status": "completed"}},
                }
            )
            + "\n"
            + json.dumps({"type": "text", "part": {"text": "leaked"}})
        )
        for stdout in (missing_with_text + "\n", mixed + "\n"):
            with (
                self._run_command_returning(stdout),
                self.assertRaises(llm_backends.BackendToolUseError) as cm,
            ):
                llm_backends.run_opencode("prompt", model=None, timeout=60, mode="grounded")
            self.assertIn("unknown tools", str(cm.exception))

    def test_grounded_forwards_standalone_and_extra_env(self) -> None:
        target = Path("/tmp/grounded-sample")
        stdout = '{"type": "text", "part": {"text": "ok"}}\n'
        with patch.object(
            llm_backends, "_run_command", return_value=(0, stdout, "")
        ) as mock_run:
            result = llm_backends.run_opencode(
                "prompt", model=None, timeout=60, mode="grounded", target_dir=target
            )
        self.assertEqual(result, "ok")
        argv = mock_run.call_args[0][0]
        self.assertIn("--standalone", argv)
        self.assertFalse(any("OPENCODE_CONFIG_CONTENT" in tok for tok in argv))
        extra_env = mock_run.call_args.kwargs.get("extra_env")
        self.assertIsInstance(extra_env, dict)
        assert isinstance(extra_env, dict)
        self.assertIn("OPENCODE_CONFIG_CONTENT", extra_env)

        with patch.object(
            llm_backends, "_run_command", return_value=(0, stdout, "")
        ) as mock_text:
            llm_backends.run_opencode("prompt", model=None, timeout=60, mode="text-only")
        # A plain `opencode run` starts opencode's background service.
        self.assertIn("--standalone", mock_text.call_args[0][0])
        self.assertIsNone(mock_text.call_args.kwargs.get("extra_env"))


class ToolCallLeakDetectionTests(unittest.TestCase):
    """Direct tests of _raise_on_emitted_tool_call's shape coverage and the
    dominance-ratio false-positive guard, bypassing the subprocess/event
    plumbing that OpencodeCommandTests exercises above."""

    def _assert_leak(self, text: str) -> None:
        with self.assertRaises(llm_backends.BackendError) as cm:
            llm_backends._raise_on_emitted_tool_call(text, context="ctx")
        self.assertIn("tool-call markup", str(cm.exception))

    def _assert_no_leak(self, text: str) -> None:
        llm_backends._raise_on_emitted_tool_call(text, context="ctx")  # no raise

    def test_50_reordered_invoke_attributes_raises(self) -> None:
        # Regression: attribute order isn't guaranteed — `name` need not be
        # the first attribute on <invoke>.
        self._assert_leak(
            '<invoke id="1" name="bash"><parameter name="command">ls</parameter></invoke>'
        )

    def test_51_zero_argument_invoke_raises(self) -> None:
        # Regression: a no-argument tool call has no <parameter> tag at all.
        self._assert_leak('<invoke name="list_files"></invoke>')

    def test_52_invoke_without_tool_calls_wrapper_raises(self) -> None:
        # Regression: a swapped-in model can emit the inner <invoke> block
        # without ever wrapping it in <tool_calls>.
        self._assert_leak(
            '<invoke name="bash"><parameter name="command">ls</parameter></invoke>'
        )

    def test_53_json_tool_calls_array_raises(self) -> None:
        self._assert_leak('{"tool_calls": [{"name": "bash", "arguments": {}}]}')

    def test_54_json_tool_use_type_raises(self) -> None:
        self._assert_leak('{"type": "tool_use", "name": "bash", "input": {}}')

    def test_55_fenced_tool_call_block_raises(self) -> None:
        # Regression: wrapping the leaked markup in a code fence must not
        # hide it from detection.
        self._assert_leak(
            '```xml\n<tool_calls><invoke name="bash">'
            '<parameter name="command">ls</parameter></invoke></tool_calls>\n```'
        )

    def test_56_unclosed_tag_mention_passes(self) -> None:
        # No closing marker anywhere — must not fall back to matching to
        # end-of-string, or any prose mentioning an opening tag would leak-flag.
        self._assert_no_leak(
            "If a tool would help here, note that <tool_calls> is unavailable."
        )

    def test_57_quoted_example_in_larger_critique_passes(self) -> None:
        # Regression: a real, multi-paragraph critique that illustrates this
        # exact failure mode with one fully-closed example snippet must not
        # be rejected as if the whole response were the leaked call — the
        # snippet is a small fraction of the total response.
        critique = (
            "The plan's regex backstop for the adversary agent has a real gap: "
            "several tool-call leak shapes still pass through undetected. For "
            "example, catching leaks shaped like "
            '<tool_calls><invoke name="bash"><parameter name="command">ls -la'
            "</parameter></invoke></tool_calls> is good, but the plan's regex "
            "requires that exact attribute order and tag sequence, so a "
            "reordered or zero-argument invoke slips through silently. "
            "I'd also flag that the plan never accounts for JSON-shaped "
            'tool-call blocks like {"tool_calls": [...]}, which some backends '
            "emit instead of XML. Recommend broadening the pattern set and "
            "adding a dominance check so a quoted example like the one above, "
            "embedded in an otherwise-substantive critique, isn't itself "
            "mistaken for a leaked call. Overall the core permission-deny "
            "approach is sound; it's specifically the text-based backstop "
            "that needs the extra coverage described above before this is "
            "ready to rely on for every model that might get swapped in."
        )
        self._assert_no_leak(critique)

    def test_58_scan_is_bounded_on_repetitive_input(self) -> None:
        # Regression: unbounded scanning measured 15-42s on 500KB-2MB of
        # repeated markup-like text (a realistic LLM repetition-loop output).
        # The scan window must keep this well under a second regardless of
        # total input size.
        huge = '<tool_calls><invoke name="x">' * 200_000  # ~5.8MB, never closed
        start = time.monotonic()
        self._assert_no_leak(huge)  # never closes -> no match, must return fast
        self.assertLess(time.monotonic() - start, 2.0)


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


class _LogPathRedirected(unittest.TestCase):
    """Base for suites that exercise real logging: redirects
    _backend_call_log_path to a tmp file so nothing touches the sandboxed
    HOME's ~/.claude/data/ directly."""

    def setUp(self) -> None:
        super().setUp()
        self.log_path = Path(tempfile.mkdtemp()) / "backend_calls.jsonl"
        patcher = patch.object(
            llm_backends, "_backend_call_log_path", lambda: self.log_path
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class LogBackendCallTests(_LogPathRedirected):
    def test_66_appends_one_line_with_expected_fields(self) -> None:
        llm_backends._log_backend_call("pi", "kimi-k2.6", "success", 1.234, 512)
        lines = _read_jsonl(self.log_path)
        self.assertEqual(len(lines), 1)
        record = lines[0]
        self.assertEqual(record["backend"], "pi")
        self.assertEqual(record["model"], "kimi-k2.6")
        self.assertEqual(record["outcome"], "success")
        self.assertEqual(record["wall_seconds"], 1.23)
        self.assertEqual(record["prompt_bytes"], 512)
        self.assertIn("ts", record)

    @pytest.mark.regression(
        "quota-error-kind-not-logged",
        "TypeError: _log_backend_call() got an unexpected keyword argument "
        "'error_kind'",
    )
    def test_quota_error_kind_is_additive_in_jsonl(self) -> None:
        llm_backends._log_backend_call(
            "agy",
            "gemini",
            "error",
            0.1,
            10,
            error_snippet="agy account quota exhausted (HTTP 429)",
            error_kind="quota",
        )
        record = _read_jsonl(self.log_path)[0]
        self.assertEqual(record["error_kind"], "quota")

    def test_67_model_none_serializes_to_null(self) -> None:
        llm_backends._log_backend_call("opencode", None, "success", 0.5, 10)
        record = _read_jsonl(self.log_path)[0]
        self.assertIsNone(record["model"])

    def test_68_creates_parent_directory(self) -> None:
        nested = self.log_path.parent / "not-yet-created" / "backend_calls.jsonl"
        with patch.object(llm_backends, "_backend_call_log_path", lambda: nested):
            self.assertFalse(nested.parent.exists())
            llm_backends._log_backend_call("agy", "m", "success", 0.1, 1)
            self.assertTrue(nested.exists())

    def test_69_write_failure_swallowed_not_raised(self) -> None:
        with patch.object(Path, "open", side_effect=OSError("disk full")):
            llm_backends._log_backend_call("agy", "m", "error", 0.1, 1)  # no raise

    def test_69b_layout_error_in_path_resolution_is_swallowed(self) -> None:
        with patch.object(
            llm_backends, "_backend_call_log_path", side_effect=LayoutError("bad layout")
        ):
            llm_backends._log_backend_call("agy", "m", "success", 0.1, 1)  # no raise

    def test_70_two_calls_append_two_separate_lines(self) -> None:
        llm_backends._log_backend_call("agy", "m1", "success", 0.1, 1)
        llm_backends._log_backend_call("copilot", "m2", "timeout", 5.0, 999)
        lines = _read_jsonl(self.log_path)
        self.assertEqual(len(lines), 2)
        self.assertEqual([r["backend"] for r in lines], ["agy", "copilot"])

    def test_79_error_snippet_and_fallback_reason_null_without_arguments(self) -> None:
        # Additive schema: callers that don't pass the new fields (including
        # every pre-existing call site) get explicit nulls, and no old field
        # changes shape.
        llm_backends._log_backend_call("pi", "m", "success", 0.1, 1)
        record = _read_jsonl(self.log_path)[0]
        self.assertIsNone(record["error_snippet"])
        self.assertIsNone(record["fallback_reason"])

    def test_attribution_fields_come_from_the_call_scope(self) -> None:
        # A driver establishes these once around its dispatch; the record
        # written inside that scope names the command and its run id.
        with llm_backends.call_attribution("adversarial_review:review", "run:7"):
            llm_backends._log_backend_call("pi", "m", "success", 0.1, 1)
        record = _read_jsonl(self.log_path)[0]
        self.assertEqual(record["caller"], "adversarial_review:review")
        self.assertEqual(record["run_id"], "run:7")

    def test_attribution_is_null_outside_any_scope(self) -> None:
        llm_backends._log_backend_call("pi", "m", "success", 0.1, 1)
        record = _read_jsonl(self.log_path)[0]
        self.assertIsNone(record["caller"])
        self.assertIsNone(record["run_id"])

    def test_attribution_scope_restores_after_an_exception(self) -> None:
        # Set-and-hope would leak this caller into every later call in the
        # process; the scope has to unwind on the error path too.
        with self.assertRaises(RuntimeError):
            with llm_backends.call_attribution("work_tracker:recap", "r1"):
                raise RuntimeError("dispatch blew up")
        llm_backends._log_backend_call("pi", "m", "success", 0.1, 1)
        record = _read_jsonl(self.log_path)[0]
        self.assertIsNone(record["caller"])
        self.assertIsNone(record["run_id"])

    def test_run_id_is_masked_and_bounded(self) -> None:
        # --run-id is an unrestricted user string: it ships to disk, so it gets
        # the same masking as every other shipped text, and a cap so one odd
        # id cannot bloat every row.
        with llm_backends.call_attribution("review", "Bearer abc123def456ghi789"):
            llm_backends._log_backend_call("pi", "m", "success", 0.1, 1)
        printed = _read_jsonl(self.log_path)[0]["run_id"]
        self.assertIn("[REDACTED]", printed)
        self.assertNotIn("abc123def456ghi789", printed)

        long_id = "r" * 500
        with llm_backends.call_attribution("review", long_id):
            llm_backends._log_backend_call("pi", "m", "success", 0.1, 1)
        self.assertEqual(len(_read_jsonl(self.log_path)[1]["run_id"]), 200)

    def test_mode_and_timeout_null_without_arguments(self) -> None:
        # Additive schema, same rule as error_snippet/fallback_reason: a writer
        # call that supplies neither gets explicit nulls, never a missing key.
        llm_backends._log_backend_call("pi", "m", "success", 0.1, 1)
        record = _read_jsonl(self.log_path)[0]
        self.assertIsNone(record["mode"])
        self.assertIsNone(record["timeout_seconds"])

    def test_80_error_snippet_redacted_before_logging(self) -> None:
        llm_backends._log_backend_call(
            "agy",
            "m",
            "error",
            0.1,
            1,
            error_snippet="exited 1: auth failed with Bearer abc123def456ghi",
        )
        snippet = _read_jsonl(self.log_path)[0]["error_snippet"]
        self.assertIn("[REDACTED]", snippet)
        self.assertNotIn("abc123def456ghi", snippet)
        self.assertIn("exited 1", snippet)

    def test_81_error_snippet_keeps_both_ends_within_budget(self) -> None:
        # The snippet is what a post-mortem reads: the failing line lives at
        # the end of a backend's output, so a head-only cut dropped it.
        llm_backends._log_backend_call(
            "agy",
            "m",
            "error",
            0.1,
            1,
            error_snippet="HEADTAG " + ("x" * 5000) + " TAILTAG",
        )
        snippet = _read_jsonl(self.log_path)[0]["error_snippet"]
        self.assertLessEqual(len(snippet), llm_backends._LOG_SNIPPET_MAX_CHARS)
        self.assertIn("HEADTAG", snippet)
        self.assertIn("TAILTAG", snippet)
        self.assertIn(cli_common.EXCERPT_MARKER, snippet)

    def test_82_fallback_reason_passed_through_verbatim(self) -> None:
        llm_backends._log_backend_call(
            "copilot", "m", "timeout", 5.0, 999, fallback_reason="timeout"
        )
        record = _read_jsonl(self.log_path)[0]
        self.assertEqual(record["fallback_reason"], "timeout")
        self.assertIsNone(record["error_snippet"])

    def test_refused_telemetry_stays_quiet_when_the_observation_cannot_be_written(
        self,
    ) -> None:
        # The migration lock refused the write. Recording that refusal is
        # telemetry too: if the observation store is also unavailable, nothing
        # may reach the caller's stderr — a backend call must not print because
        # of its own logging.
        stderr = io.StringIO()
        with (
            patch.object(
                migration_lock,
                "shared",
                side_effect=migration_lock.MigrationLockBusy(
                    "lock held",
                    state=migration_lock.failure_contract.SharedState.MIGRATION_LOCK,
                ),
            ),
            patch.object(
                migration_lock, "observations_path", side_effect=OSError("no store")
            ),
            patch.object(
                migration_lock, "observe", wraps=migration_lock.observe
            ) as observe,
            redirect_stderr(stderr),
        ):
            llm_backends._log_backend_call("agy", "m", "success", 0.1, 1)
        self.assertEqual(observe.call_args.args[:2], ("backend-log", "refused-telemetry"))
        self.assertEqual(stderr.getvalue(), "")

    def test_would_block_observation_stays_quiet_and_still_logs(self) -> None:
        # In observe-only lock mode a held lock is recorded and the append still
        # proceeds; if the observation store is unavailable, that must stay
        # silent too.
        stderr = io.StringIO()
        with (
            patch.object(migration_lock, "ENFORCE", False),
            patch.object(
                migration_lock, "_open_lock_file", side_effect=BlockingIOError()
            ),
            patch.object(
                migration_lock, "observations_path", side_effect=OSError("no store")
            ),
            patch.object(
                migration_lock, "observe", wraps=migration_lock.observe
            ) as observe,
            redirect_stderr(stderr),
        ):
            llm_backends._log_backend_call("agy", "m", "success", 0.1, 1)
        self.assertEqual(observe.call_args.args[:2], ("backend-log", "would-block"))
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(len(_read_jsonl(self.log_path)), 1)


class TrackBackendCallTests(_LogPathRedirected):
    def test_71_success_logs_success_outcome(self) -> None:
        with llm_backends._track_backend_call("pi", "m", "a prompt", mode="text-only", timeout_seconds=30):
            pass
        record = _read_jsonl(self.log_path)[0]
        self.assertEqual(record["outcome"], "success")
        self.assertEqual(record["prompt_bytes"], len(b"a prompt"))

    def test_72_backend_timeout_error_logs_timeout_and_reraises(self) -> None:
        with (
            self.assertRaises(llm_backends.BackendTimeoutError),
            llm_backends._track_backend_call("opencode", "m", "p", mode="text-only", timeout_seconds=30),
        ):
            raise llm_backends.BackendTimeoutError("timed out after 60s — killed")
        record = _read_jsonl(self.log_path)[0]
        self.assertEqual(record["outcome"], "timeout")

    def test_73_backend_error_logs_error_and_reraises(self) -> None:
        with (
            self.assertRaises(llm_backends.BackendError),
            llm_backends._track_backend_call("copilot", "m", "p", mode="text-only", timeout_seconds=30),
        ):
            raise llm_backends.BackendError("exited 1: boom")
        record = _read_jsonl(self.log_path)[0]
        self.assertEqual(record["outcome"], "error")

    @pytest.mark.regression(
        "quota-track-call-error-kind",
        "AttributeError: module 'llm_backends' has no attribute 'BackendQuotaError'",
    )
    def test_quota_exception_logs_quota_error_kind_end_to_end(self) -> None:
        with (
            self.assertRaises(llm_backends.BackendQuotaError),
            llm_backends._track_backend_call(
                "agy",
                "gemini",
                "p",
                mode="text-only",
                timeout_seconds=30,
            ),
        ):
            raise llm_backends.BackendQuotaError(
                "agy account quota exhausted (HTTP 429)"
            )
        record = _read_jsonl(self.log_path)[0]
        self.assertEqual(record["outcome"], "error")
        self.assertEqual(record["error_kind"], "quota")

    def test_74_unanticipated_exception_logs_error_and_reraises(self) -> None:
        # Not a BackendError at all -- proves the broad except in
        # _track_backend_call still logs one "error" line and still
        # re-raises the original exception unchanged, rather than either
        # silently dropping the log line or masking the real error.
        with (
            self.assertRaises(ValueError),
            llm_backends._track_backend_call("agy", "m", "p", mode="text-only", timeout_seconds=30),
        ):
            raise ValueError("something else broke")
        record = _read_jsonl(self.log_path)[0]
        self.assertEqual(record["outcome"], "error")
        self.assertEqual(record["error_snippet"], "something else broke")

    def test_83_success_logs_null_error_snippet_and_fallback_reason(self) -> None:
        with llm_backends._track_backend_call("pi", "m", "p", mode="text-only", timeout_seconds=30):
            pass
        record = _read_jsonl(self.log_path)[0]
        self.assertIsNone(record["error_snippet"])
        self.assertIsNone(record["fallback_reason"])

    def test_84_timeout_error_snippet_is_redacted_exception_text(self) -> None:
        with (
            self.assertRaises(llm_backends.BackendTimeoutError),
            llm_backends._track_backend_call("opencode", "m", "p", mode="text-only", timeout_seconds=30),
        ):
            raise llm_backends.BackendTimeoutError(
                "timed out after 60s — killed: Bearer abc123def456ghi789"
            )
        record = _read_jsonl(self.log_path)[0]
        self.assertEqual(record["outcome"], "timeout")
        self.assertIn("[REDACTED]", record["error_snippet"])
        self.assertNotIn("abc123def456ghi789", record["error_snippet"])

    @pytest.mark.regression(
        "interrupted-backend-call-logged-as-success",
        "AssertionError: 'success' != 'error'",
    )
    def test_interrupt_logs_error_not_success_and_reraises(self) -> None:
        # A SIGTERM/SIGINT handler kills the child and exits via sys.exit, so
        # SystemExit unwinds through the context manager. It bypasses the
        # `except Exception` below, and the `finally` then wrote whatever
        # `outcome` still held -- "success" -- putting a killed call into the
        # success latency series.
        with (
            self.assertRaises(SystemExit),
            llm_backends._track_backend_call("opencode", "m", "p", mode="text-only", timeout_seconds=30),
        ):
            raise SystemExit(143)
        record = _read_jsonl(self.log_path)[0]
        self.assertEqual(record["outcome"], "error")
        self.assertIn("interrupted", record["error_snippet"])


class RunFunctionsLoggingTests(_ContainmentStubbed, _LogPathRedirected):
    """Integration: each run_* function's actual logging wiring, not just
    _track_backend_call in isolation."""

    def test_75_run_pi_success_appends_line(self) -> None:
        with patch.object(llm_backends, "run_backend_command", return_value="text"):
            result = llm_backends.run_pi("my prompt", model="kimi-k2.6", timeout=60)
        self.assertEqual(result, "text")
        record = _read_jsonl(self.log_path)[0]
        self.assertEqual(record, record | {"backend": "pi", "outcome": "success"})

    def test_76_run_opencode_success_appends_line_no_extraction_break(self) -> None:
        stdout = json.dumps({"type": "text", "part": {"text": "hi"}}) + "\n"
        with patch.object(llm_backends, "_run_command", return_value=(0, stdout, "")):
            result = llm_backends.run_opencode("prompt", model=None, timeout=60)
        self.assertEqual(result, "hi")
        record = _read_jsonl(self.log_path)[0]
        self.assertEqual(record["backend"], "opencode")
        self.assertEqual(record["outcome"], "success")

    def _run_backend(self, backend: str, *, mode: str, timeout: float) -> None:
        """Drive one shared runner end-to-end with its subprocess boundary mocked."""
        codex_stdout = (
            '{"type":"item.completed","item":{"type":"agent_message",'
            '"text":"ok"}}\n'
        )
        opencode_stdout = json.dumps({"type": "text", "part": {"text": "ok"}})
        if backend == "codex":
            patcher = patch.object(
                llm_backends, "_run_command", return_value=(0, codex_stdout, "")
            )
        elif backend == "opencode":
            patcher = patch.object(
                llm_backends, "_run_command", return_value=(0, opencode_stdout, "")
            )
        else:
            patcher = patch.object(
                llm_backends, "run_backend_command", return_value="ok"
            )
        runner = {
            "codex": llm_backends.run_codex,
            "agy": llm_backends.run_agy,
            "copilot": llm_backends.run_copilot,
            "pi": llm_backends.run_pi,
            "opencode": llm_backends.run_opencode,
        }[backend]
        with patcher:
            if backend == "agy":
                # Grounded agy resolves its executable; CI has no agy binary.
                with patch.object(
                    llm_backends.shutil, "which", return_value="/fake/agy"
                ):
                    runner("p", model="m", timeout=timeout, mode=mode)
            else:
                runner("p", model="m", timeout=timeout, mode=mode)

    def test_every_shared_runner_records_mode_and_budget(self) -> None:
        # Each runner has its own call site, so a dropped keyword in one of them
        # is invisible to a test that drives only pi.
        for backend in ("codex", "agy", "copilot", "pi", "opencode"):
            with self.subTest(backend=backend):
                self.log_path.unlink(missing_ok=True)
                self._run_backend(backend, mode="grounded", timeout=77)
                record = _read_jsonl(self.log_path)[0]
                self.assertEqual(record["backend"], backend)
                self.assertEqual(record["mode"], "grounded")
                self.assertEqual(record["timeout_seconds"], 77)

    def test_arbitrary_mode_string_is_logged_as_the_text_only_enum(self) -> None:
        # build_isolated_command treats anything but "grounded" as text-only, so
        # the log must say text-only too -- and must not carry caller text.
        self._run_backend("pi", mode="not-a-mode", timeout=77)
        record = _read_jsonl(self.log_path)[0]
        self.assertEqual(record["mode"], "text-only")

    def test_every_shared_runner_records_mode_and_budget_on_timeout(self) -> None:
        # The record is written from the context manager's `finally`, so the
        # fields must survive the exception path too, not only a clean return —
        # and each runner has its own call site that has to supply them.
        for backend in ("codex", "agy", "copilot", "pi", "opencode"):
            with self.subTest(backend=backend):
                self.log_path.unlink(missing_ok=True)
                timeout_exc = llm_backends.BackendTimeoutError(
                    "timed out after 77s — killed"
                )
                runner = {
                    "codex": llm_backends.run_codex,
                    "agy": llm_backends.run_agy,
                    "copilot": llm_backends.run_copilot,
                    "pi": llm_backends.run_pi,
                    "opencode": llm_backends.run_opencode,
                }[backend]
                target = (
                    "_run_command"
                    if backend in ("codex", "opencode")
                    else "run_backend_command"
                )
                with (
                    patch.object(llm_backends, target, side_effect=timeout_exc),
                    self.assertRaises(llm_backends.BackendTimeoutError),
                ):
                    runner("p", model="m", timeout=77)
                record = _read_jsonl(self.log_path)[0]
                self.assertEqual(record["backend"], backend)
                self.assertEqual(record["outcome"], "timeout")
                self.assertEqual(record["mode"], "text-only")
                self.assertEqual(record["timeout_seconds"], 77)
                self.assertIsNone(record["fallback_reason"])

    def test_77_run_opencode_backend_error_appends_error_line(self) -> None:
        with (
            patch.object(
                llm_backends, "_run_command", return_value=(0, "not json", "")
            ),
            self.assertRaises(llm_backends.BackendError),
        ):
            llm_backends.run_opencode("prompt", model=None, timeout=60)
        record = _read_jsonl(self.log_path)[0]
        self.assertEqual(record["outcome"], "error")

    def test_78_isolation_error_before_call_is_never_logged(self) -> None:
        with (
            patch.object(llm_backends, "containment_available", lambda: False),
            self.assertRaises(llm_backends.IsolationError),
        ):
            llm_backends.run_agy("p", model="m", timeout=60)
        self.assertEqual(_read_jsonl(self.log_path), [])

    def test_86_track_parks_the_attempt_budget_for_a_follow_up_record(self) -> None:
        # adversarial_review's skip marker names the failed attempt's own
        # budget; it reads this parked value instead of re-resolving the env.
        # Driven through a real runner, so the runner's own call site is what
        # supplies the budget.
        with (
            patch.object(
                llm_backends,
                "run_backend_command",
                side_effect=llm_backends.BackendTimeoutError("timed out after 321s"),
            ),
            self.assertRaises(llm_backends.BackendTimeoutError),
        ):
            llm_backends.run_pi("p", model="m", timeout=321, mode="grounded")
        record = _read_jsonl(self.log_path)[0]
        self.assertEqual(record["mode"], "grounded")
        self.assertEqual(record["timeout_seconds"], 321)
        self.assertEqual(llm_backends._last_attempt_timeout, 321)

    def test_85_run_function_fallback_chain_logs_fallback_reason(self) -> None:
        # End-to-end: run_with_fallback dispatches through the real run_*
        # wrappers — pi times out, copilot succeeds — and copilot's record
        # carries fallback_reason="timeout" plus a redacted error_snippet.
        def runner(backend: str) -> str:
            run = {
                "pi": llm_backends.run_pi,
                "copilot": llm_backends.run_copilot,
            }[backend]
            return run("p", model="m", timeout=60)  # type: ignore[arg-type]

        def fake_run_backend_command(cmd: list[str], timeout: float) -> str:
            if cmd[0] == "pi":
                raise llm_backends.BackendTimeoutError(
                    "timed out after 60s — killed: Bearer abc123def456ghi"
                )
            return "ok"

        with (
            patch.object(
                llm_backends,
                "build_isolated_command",
                lambda backend, prompt, *, model: [backend],
            ),
            patch.object(
                llm_backends,
                "run_backend_command",
                side_effect=fake_run_backend_command,
            ),
        ):
            backend, out = llm_backends.run_with_fallback(
                runner, backends=["pi", "copilot"]
            )
        self.assertEqual((backend, out), ("copilot", "ok"))
        first, second = _read_jsonl(self.log_path)
        self.assertIsNone(first["fallback_reason"])
        self.assertEqual(second["fallback_reason"], "timeout")
        self.assertIn("[REDACTED]", first["error_snippet"])
        self.assertNotIn("abc123def456ghi", first["error_snippet"])
        self.assertIsNone(second["error_snippet"])


class FallbackReasonTests(_LogPathRedirected):
    """run_with_fallback's fallback_reason handoff: the second attempt's
    record names the prior attempt's bounded outcome, the first attempt's
    is null, and a stale handoff never leaks into an unrelated later call."""

    @staticmethod
    def _runner(failures: dict[str, Exception]) -> Callable[[str], str]:
        def run(backend: str) -> str:
            with llm_backends._track_backend_call(backend, "m", "p", mode="text-only", timeout_seconds=30):
                if backend in failures:
                    raise failures[backend]
                return "ok"

        return run

    def test_quota_cooled_backend_logs_skip_and_falls_through(self) -> None:
        def runner(backend: str) -> str:
            return "ok"

        with (
            patch.object(
                llm_backends,
                "_quota_cooldown_remaining_seconds",
                side_effect=lambda backend: 900 if backend == "agy" else 0,
            ),
            patch.object(llm_backends, "_log_backend_call") as log_skip,
        ):
            backend, out = llm_backends.run_with_fallback(
                runner,
                backends=["agy", "pi"],
            )
        self.assertEqual((backend, out), ("pi", "ok"))
        log_skip.assert_called_once()
        kwargs = log_skip.call_args.kwargs
        self.assertEqual(kwargs["fallback_reason"], "quota_cooldown")

    def test_86_first_attempt_logs_no_fallback_reason(self) -> None:
        backend, out = llm_backends.run_with_fallback(self._runner({}), backends=["pi"])
        self.assertEqual((backend, out), ("pi", "ok"))
        record = _read_jsonl(self.log_path)[0]
        self.assertIsNone(record["fallback_reason"])

    def test_87_fallback_records_prior_error_outcome(self) -> None:
        runner = self._runner({"pi": llm_backends.BackendError("exited 1: boom")})
        backend, out = llm_backends.run_with_fallback(
            runner, backends=["pi", "copilot"]
        )
        self.assertEqual((backend, out), ("copilot", "ok"))
        first, second = _read_jsonl(self.log_path)
        self.assertIsNone(first["fallback_reason"])
        self.assertEqual(second["fallback_reason"], "error")
        self.assertEqual(second["backend"], "copilot")

    def test_88_fallback_records_prior_timeout_outcome(self) -> None:
        runner = self._runner(
            {"pi": llm_backends.BackendTimeoutError("timed out after 60s")}
        )
        llm_backends.run_with_fallback(runner, backends=["pi", "copilot"])
        second = _read_jsonl(self.log_path)[1]
        self.assertEqual(second["fallback_reason"], "timeout")

    def test_89_no_stale_fallback_reason_after_chain_ends(self) -> None:
        # The chain exhausts every candidate and raises; a later, unrelated
        # direct call must not inherit the dead chain's fallback_reason.
        runner = self._runner(
            {
                "pi": llm_backends.BackendError("boom"),
                "copilot": llm_backends.BackendError("boom"),
            }
        )
        with self.assertRaises(llm_backends.BackendError):
            llm_backends.run_with_fallback(runner, backends=["pi", "copilot"])
        with llm_backends._track_backend_call("agy", "m", "p", mode="text-only", timeout_seconds=30):
            pass
        last = _read_jsonl(self.log_path)[-1]
        self.assertIsNone(last["fallback_reason"])

    def test_90_isolation_error_mid_chain_never_leaks_fallback_reason(self) -> None:
        # The next candidate refuses to build a command at all
        # (IsolationError propagates, not caught by run_with_fallback); the
        # pending handoff must still not reach a later unrelated call.
        runner = self._runner({"pi": llm_backends.BackendError("boom")})

        def failing_runner(backend: str) -> str:
            if backend == "copilot":
                raise llm_backends.IsolationError("no descriptor")
            return runner(backend)

        with self.assertRaises(llm_backends.IsolationError):
            llm_backends.run_with_fallback(failing_runner, backends=["pi", "copilot"])
        with llm_backends._track_backend_call("agy", "m", "p", mode="text-only", timeout_seconds=30):
            pass
        last = _read_jsonl(self.log_path)[-1]
        self.assertIsNone(last["fallback_reason"])


class RunWithFallbackNoCandidateTests(unittest.TestCase):
    def test_no_candidates_error_names_each_backend_and_reason(self) -> None:
        # A capability failure must say *why* each backend is ineligible; the
        # "none installed" placeholder is only for a report with no reasons at
        # all.
        report = {"pi": {"eligible": False, "reason": "no-descriptor"}}
        with patch.object(llm_backends, "eligibility_report", return_value=report):
            with self.assertRaises(llm_backends.IsolationError) as cm:
                llm_backends.run_with_fallback(lambda backend: "ok", backends=[])
        self.assertIn("pi: no-descriptor", str(cm.exception))

        with patch.object(llm_backends, "eligibility_report", return_value={}):
            with self.assertRaises(llm_backends.IsolationError) as cm:
                llm_backends.run_with_fallback(lambda backend: "ok", backends=[])
        self.assertIn("none installed", str(cm.exception))


class OpencodeToolUseEventsTests(unittest.TestCase):
    def test_46_filters_only_tool_use_events(self) -> None:
        events: list[dict[str, object]] = [
            {"type": "text", "part": {"text": "hi"}},
            {"type": "tool_use", "part": {"tool": "bash"}},
            {"type": "step_start"},
            {"type": "tool_use", "part": {"tool": "read"}},
        ]
        self.assertEqual(
            [
                e["part"]["tool"]  # type: ignore[index]
                for e in llm_backends._opencode_tool_use_events(events)
            ],
            ["bash", "read"],
        )

    def test_47_no_tool_use_returns_empty(self) -> None:
        events: list[dict[str, object]] = [
            {"type": "text", "part": {"text": "hi"}},
            {"type": "step_finish"},
        ]
        self.assertEqual(llm_backends._opencode_tool_use_events(events), [])


class GlobalMaxPromptBytesTests(_ContainmentStubbed):
    def test_oversized_prompt_rejected_before_spawning_across_backends(self) -> None:
        oversized = "a" * (llm_backends.GLOBAL_MAX_PROMPT_BYTES + 1)
        for backend, runner in [
            ("agy", lambda: llm_backends.run_agy(oversized, model="m", timeout=60)),
            (
                "copilot",
                lambda: llm_backends.run_copilot(oversized, model=None, timeout=60),
            ),
            ("pi", lambda: llm_backends.run_pi(oversized, model=None, timeout=60)),
        ]:
            with self.subTest(backend=backend):
                with (
                    patch.object(llm_backends, "build_isolated_command") as mock_build,
                    patch.object(llm_backends, "run_backend_command") as mock_run,
                    self.assertRaises(llm_backends.BackendPayloadSizeError) as cm,
                ):
                    runner()
                mock_build.assert_not_called()
                mock_run.assert_not_called()
                err_msg = str(cm.exception)
                self.assertIn(str(len(oversized.encode())), err_msg)
                self.assertIn(str(llm_backends.GLOBAL_MAX_PROMPT_BYTES), err_msg)


class RunCommandEnvSanitizationTests(unittest.TestCase):
    def test_run_command_sanitizes_huge_env_vars(self) -> None:
        huge_val = "x" * 40000
        with (
            patch.dict(os.environ, {"HUGE_BLOB": huge_val, "NORMAL_VAR": "normal"}),
            patch("subprocess.Popen") as mock_popen,
        ):
            mock_proc = mock_popen.return_value
            mock_proc.communicate.return_value = ("stdout", "stderr")
            mock_proc.returncode = 0
            llm_backends._run_command(["echo", "hi"], timeout=10)
            mock_popen.assert_called_once()
            passed_env = mock_popen.call_args.kwargs.get("env")
            self.assertIsNotNone(passed_env)
            self.assertNotIn("HUGE_BLOB", passed_env)
            self.assertEqual(passed_env.get("NORMAL_VAR"), "normal")

class CodexBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        # Grounded codex now wraps in OS containment (its read tools are back
        # on, so tools_reach is containment-dependent); stub the probe that
        # would otherwise shell out to `unshare` and be blocked by conftest.
        patcher = patch.object(llm_backends, "containment_available", lambda: True)
        patcher.start()
        self.addCleanup(patcher.stop)
        # These are command-shape tests; stub PATH resolution so the resolved
        # install-root rewrite (tested in GroundedContainmentExposureTests)
        # does not fire and cmd[0] stays the bare backend name.
        which = patch.object(llm_backends.shutil, "which", return_value=None)
        which.start()
        self.addCleanup(which.stop)

    def test_codex_in_backend_priority(self) -> None:
        self.assertEqual(llm_backends.BACKEND_PRIORITY[0], "codex")
        self.assertEqual(
            llm_backends.BACKEND_PRIORITY,
            ["codex", "agy", "pi", "opencode", "copilot"],
        )

    def test_codex_text_only_command(self) -> None:
        cmd = llm_backends.build_isolated_command(
            "codex", "my prompt", model=None, mode="text-only"
        )
        self.assertIn("codex", cmd)
        self.assertIn("exec", cmd)
        self.assertIn("--color", cmd)
        self.assertIn("never", cmd)
        self.assertIn("--ephemeral", cmd)
        self.assertIn("--ignore-rules", cmd)
        self.assertIn("--ignore-user-config", cmd)
        self.assertIn("--disable", cmd)
        self.assertIn("shell_tool", cmd)
        self.assertIn("my prompt", cmd)

    def test_codex_grounded_command(self) -> None:
        target = Path("/tmp/sample-repo")
        cmd = llm_backends.build_isolated_command(
            "codex", "my prompt", model="o3", mode="grounded", target_dir=target
        )
        self.assertIn("codex", cmd)
        self.assertIn("exec", cmd)
        self.assertIn("-s", cmd)
        self.assertIn("read-only", cmd)
        # Grounded codex wraps in OS containment; its working dir is the
        # wrapper's target bind, so -C (which would name a blanked path) is
        # dropped.
        self.assertEqual(cmd[0], "unshare")
        self.assertNotIn("-C", cmd)
        self.assertIn("-m", cmd)
        self.assertIn("o3", cmd)
        self.assertIn("--ephemeral", cmd)
        self.assertIn("my prompt", cmd)

    def test_codex_text_only_skips_git_repo_check(self) -> None:
        # codex refuses to start when its working root is outside a git
        # repository unless --skip-git-repo-check is passed; a text-only
        # review run from a non-git cwd would otherwise fail before any model
        # call.
        cmd = llm_backends.build_isolated_command(
            "codex", "-my prompt", model="o3", mode="text-only"
        )
        self.assertIn("--skip-git-repo-check", cmd)
        self.assertEqual(cmd[-1], "-my prompt")
        self.assertEqual(cmd[cmd.index("-m") + 1], "o3")

    def test_codex_grounded_skips_git_repo_check(self) -> None:
        # The check applies to the -C root, so a grounded review whose --dir is
        # not a git repository (e.g. a plan directory) needs the flag too.
        target = Path("/tmp/not-a-repo")
        cmd = llm_backends.build_isolated_command(
            "codex", "my prompt", model="o3", mode="grounded", target_dir=target
        )
        self.assertIn("--skip-git-repo-check", cmd)
        self.assertEqual(cmd[-1], "my prompt")
        # -C is dropped under containment (the wrapper binds the target as cwd).
        self.assertNotIn("-C", cmd)
        self.assertEqual(cmd[cmd.index("-m") + 1], "o3")
        self.assertEqual(cmd[cmd.index("-s") + 1], "read-only")

    def test_codex_grounded_without_target_skips_git_repo_check(self) -> None:
        cmd = llm_backends.build_isolated_command(
            "codex", "my prompt", model=None, mode="grounded"
        )
        self.assertIn("--skip-git-repo-check", cmd)
        self.assertNotIn("-C", cmd)
        self.assertEqual(cmd[-1], "my prompt")

    def test_codex_isolation_descriptor_base_skips_git_repo_check(self) -> None:
        base = llm_backends.BACKEND_ISOLATION["codex"]["_base"]
        self.assertIn("--skip-git-repo-check", base)

    def test_run_codex_json_parsing(self) -> None:
        stdout = (
            '{"type":"thread.started","thread_id":"123"}\n'
            '{"type":"turn.started"}\n'
            '{"type":"item.completed","item":{"id":"item_0","type":"agent_message","text":"critique content"}}\n'
            '{"type":"turn.completed","usage":{}}\n'
        )
        with patch.object(
            llm_backends, "_run_command", return_value=(0, stdout, "")
        ) as mock_run:
            result = llm_backends.run_codex("prompt", model=None, timeout=60)
        self.assertEqual(result, "critique content")

    def test_run_codex_grounded_forwards_mode_and_target(self) -> None:
        # Grounded codex runs read-only inside containment, with its target as
        # the wrapper's bind source. Dropping either forward would silently run
        # the text-only command, which reads outside --dir.
        target = Path("/test/grounded-target")
        stdout = (
            '{"type":"item.completed","item":{"type":"agent_message",'
            '"text":"ok"}}\n'
        )
        with patch.object(
            llm_backends, "_run_command", return_value=(0, stdout, "")
        ) as mock_run:
            result = llm_backends.run_codex(
                "prompt", model=None, timeout=60, mode="grounded", target_dir=target
            )
        self.assertEqual(result, "ok")
        argv = mock_run.call_args[0][0]
        self.assertEqual(argv[0], "unshare")
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        self.assertIn(f"SB_TARGET_DIR={target}", argv)

    def test_run_codex_effort_reaches_argv_in_both_modes_only_when_set(self) -> None:
        stdout = (
            '{"type":"item.completed","item":{"type":"agent_message",'
            '"text":"ok"}}\n'
        )
        for mode in ("text-only", "grounded"):
            for effort in ("medium", None):
                with (
                    self.subTest(mode=mode, effort=effort),
                    patch.object(
                        llm_backends, "_run_command", return_value=(0, stdout, "")
                    ) as mock_run,
                ):
                    llm_backends.run_codex(
                        "prompt",
                        model=None,
                        timeout=60,
                        mode=mode,
                        target_dir=Path("/test/target"),
                        effort=effort,
                    )
                    argv = mock_run.call_args[0][0]
                    settings = [a for a in argv if a.startswith("model_reasoning_")]
                    if effort is None:
                        self.assertEqual(settings, [])
                    else:
                        self.assertEqual(settings, ["model_reasoning_effort=medium"])
                        self.assertEqual(argv[argv.index(settings[0]) - 1], "-c")

    def test_run_codex_forwards_images(self) -> None:
        stdout = (
            '{"type":"item.completed","item":{"type":"agent_message",'
            '"text":"ok"}}\n'
        )
        with patch.object(
            llm_backends, "_run_command", return_value=(0, stdout, "")
        ) as mock_run:
            llm_backends.run_codex(
                "prompt", model=None, timeout=60, images=["/img/a.png"]
            )
        argv = mock_run.call_args[0][0]
        self.assertEqual(argv[argv.index("-i") + 1], "/img/a.png")

    def test_run_codex_skips_malformed_event_shapes(self) -> None:
        # The event stream is external data: a JSON value that is not an object,
        # an item.completed without an item, and an agent_message with no text
        # are all skipped. The valid message comes first, so anything the parser
        # wrongly appends for a malformed line would replace it (only the last
        # message is returned).
        stdout = "\n".join(
            [
                '{"type":"item.completed","item":{"type":"agent_message",'
                '"text":"real message"}}',
                '["not", "an", "object"]',
                '{"type":"item.completed"}',
                '{"type":"item.completed","item":{"type":"agent_message",'
                '"text":null}}',
            ]
        ) + "\n"
        with patch.object(llm_backends, "_run_command", return_value=(0, stdout, "")):
            self.assertEqual(
                llm_backends.run_codex("prompt", model=None, timeout=60),
                "real message",
            )

    def test_run_codex_falls_back_to_raw_stdout_text(self) -> None:
        # A codex build that prints plain text instead of the JSON event stream
        # must still yield its critique rather than a failure.
        with patch.object(
            llm_backends, "_run_command", return_value=(0, "  plain critique  \n", "")
        ):
            self.assertEqual(
                llm_backends.run_codex("prompt", model=None, timeout=60),
                "plain critique",
            )

    def test_codex_nonzero_exit_permission_denied_is_sanitized(self) -> None:
        # A codex run can exit nonzero while printing the vendor's
        # "re-run with --dangerously-skip-permissions" hint on stderr. The
        # dangerous hint must be stripped on this path, not just on the
        # exit-0 empty-stdout path.
        with patch.object(
            llm_backends,
            "_run_command",
            return_value=(
                1,
                "",
                "a tool required the command permission; "
                "re-run with --dangerously-skip-permissions",
            ),
        ):
            with self.assertRaises(llm_backends.BackendToolPermissionDeniedError) as cm:
                llm_backends.run_codex("prompt", model=None, timeout=60)
        msg = str(cm.exception)
        self.assertNotIn("--dangerously-skip-permissions", msg)
        self.assertIn("auto-denied", msg)

    def test_codex_empty_output_permission_denied_is_sanitized(self) -> None:
        # codex exits 0 with empty stdout and the permission hint on stderr.
        # The dangerous hint must be stripped on this path too.
        with patch.object(
            llm_backends,
            "_run_command",
            return_value=(
                0,
                "",
                "no output produced - a tool required the command permission; "
                "re-run with --dangerously-skip-permissions",
            ),
        ):
            with self.assertRaises(llm_backends.BackendToolPermissionDeniedError) as cm:
                llm_backends.run_codex("prompt", model=None, timeout=60)
        msg = str(cm.exception)
        self.assertNotIn("--dangerously-skip-permissions", msg)
        self.assertIn("auto-denied", msg)


class CodexQuotaClassificationTests(_LogPathRedirected):
    """A failing codex run whose account is at its limit must raise
    BackendQuotaError, record error_kind="quota", and reach the longer
    real-reset cooldown — through the real run_codex path, with the quota
    source faked."""

    @pytest.mark.regression(
        "codex-quota-classification-reachable",
        "AttributeError: module 'llm_backends' does not have the attribute "
        "'_codex_account_at_limit'",
    )
    def test_failing_codex_run_at_limit_records_quota_and_extends_cooldown(
        self,
    ) -> None:
        with (
            patch.object(
                llm_backends, "_codex_account_at_limit", return_value=True
            ),
            patch.object(
                llm_backends,
                "_run_command",
                return_value=(1, "", "account quota exhausted"),
            ),
        ):
            with self.assertRaises(llm_backends.BackendQuotaError):
                llm_backends.run_codex("prompt", model=None, timeout=60)

        record = _read_jsonl(self.log_path)[0]
        self.assertEqual(record["backend"], "codex")
        self.assertEqual(record["error_kind"], "quota")

        # The recorded quota outcome now reaches the real-reset cooldown:
        # the override extends the guessed 15-minute window to the faked
        # one-hour reset.
        ts = cli_common.parse_utc_timestamp(record["ts"])
        assert ts is not None
        now = ts + timedelta(seconds=60)
        with patch.object(
            llm_backends, "_real_reset_remaining_seconds", return_value=3600
        ):
            remaining = llm_backends._quota_cooldown_remaining_seconds(
                "codex", now=now, path=self.log_path
            )
        self.assertEqual(remaining, 3600)

    def test_failing_codex_run_not_at_limit_stays_ordinary_error(self) -> None:
        with (
            patch.object(
                llm_backends, "_codex_account_at_limit", return_value=False
            ),
            patch.object(
                llm_backends,
                "_run_command",
                return_value=(1, "", "some other failure"),
            ),
        ):
            with self.assertRaises(llm_backends.BackendError) as cm:
                llm_backends.run_codex("prompt", model=None, timeout=60)
        self.assertNotIsInstance(cm.exception, llm_backends.BackendQuotaError)

    def test_failing_codex_run_unknown_limit_stays_ordinary_error(self) -> None:
        with (
            patch.object(
                llm_backends, "_codex_account_at_limit", return_value=None
            ),
            patch.object(
                llm_backends,
                "_run_command",
                return_value=(1, "", "some other failure"),
            ),
        ):
            with self.assertRaises(llm_backends.BackendError) as cm:
                llm_backends.run_codex("prompt", model=None, timeout=60)
        self.assertNotIsInstance(cm.exception, llm_backends.BackendQuotaError)

    _USABLE_CREDITS_SNAPSHOT = {
        "rateLimits": {
            "rateLimitReachedType": "rate_limit_reached",
            "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1797556435},
            "secondary": {"usedPercent": 50, "windowDurationMins": 10080, "resetsAt": 1798050468},
            "credits": {"hasCredits": True, "unlimited": False, "balance": "2215.43"},
            "spendControlReached": False,
        }
    }

    @pytest.mark.regression(
        "codex-usable-credits-not-quota",
        "AssertionError: BackendQuotaError('codex account quota exhausted') is "
        "an instance of <class 'llm_backends.BackendQuotaError'>",
    )
    def test_usable_credits_snapshot_stays_ordinary_error(self) -> None:
        # The real-account state from send-back 2: reached type and primary at
        # 100%, but usable credits and no spend-control block — codex still
        # works, so a failing run is an ordinary error, not quota.
        with (
            patch.object(
                quota_status, "_drive_codex", return_value=self._USABLE_CREDITS_SNAPSHOT
            ),
            patch.object(
                llm_backends,
                "_run_command",
                return_value=(1, "", "account quota exhausted"),
            ),
        ):
            with self.assertRaises(llm_backends.BackendError) as cm:
                llm_backends.run_codex("prompt", model=None, timeout=60)
        self.assertNotIsInstance(cm.exception, llm_backends.BackendQuotaError)

    def test_no_credits_snapshot_raises_quota_error(self) -> None:
        snapshot = {
            "rateLimits": {
                "rateLimitReachedType": "rate_limit_reached",
                "primary": {"usedPercent": 100},
                "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
                "spendControlReached": False,
            }
        }
        with (
            patch.object(quota_status, "_drive_codex", return_value=snapshot),
            patch.object(
                llm_backends,
                "_run_command",
                return_value=(1, "", "account quota exhausted"),
            ),
        ):
            with self.assertRaises(llm_backends.BackendQuotaError):
                llm_backends.run_codex("prompt", model=None, timeout=60)


class GroundedModeTests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        # Grounded codex/pi/copilot now wrap in OS containment; stub the probe.
        patcher = patch.object(llm_backends, "containment_available", lambda: True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_pi_grounded_command(self) -> None:
        target = Path("/tmp/sample-repo")
        cmd = llm_backends.build_isolated_command(
            "pi", "my prompt", model=None, mode="grounded", target_dir=target
        )
        self.assertIn("--tools", cmd)
        self.assertIn("read,grep,find,ls", cmd)
        self.assertNotIn("--no-tools", cmd)

    def test_copilot_grounded_command(self) -> None:
        target = Path("/tmp/sample-repo")
        cmd = llm_backends.build_isolated_command(
            "copilot", "my prompt", model=None, mode="grounded", target_dir=target
        )
        self.assertIn("--available-tools", cmd)
        self.assertIn("view,grep,glob", cmd)
        self.assertIn("--allow-tool=view", cmd)

    def test_copilot_grounded_command_adds_only_target_dir_under_home(self) -> None:
        target = Path("/home/tester/grounded-review-target")
        with patch.object(
            llm_backends.os.path, "expanduser", return_value="/home/tester"
        ):
            cmd = llm_backends.build_isolated_command(
                "copilot", "my prompt", model=None, mode="grounded", target_dir=target
            )
        add_dirs = [
            (cmd[i], cmd[i + 1])
            for i, arg in enumerate(cmd[:-1])
            if arg == "--add-dir"
        ]
        self.assertEqual(add_dirs, [("--add-dir", str(target.resolve()))])
        self.assertNotIn("--allow-all-paths", cmd)

    def test_copilot_grounded_command_does_not_add_dir_for_tmp_target(self) -> None:
        cmd = llm_backends.build_isolated_command(
            "copilot",
            "my prompt",
            model=None,
            mode="grounded",
            target_dir=Path("/tmp/sample-repo"),
        )
        self.assertNotIn("--add-dir", cmd)
        self.assertNotIn("--allow-all-paths", cmd)

    @pytest.mark.regression(
        "copilot-grounded-sandbox-runs-user-hooks",
        "AssertionError: 'SB_SHADOW_DIR=.copilot' not found in ['unshare', '-Urm', '...",
    )
    def test_copilot_grounded_containment_omits_user_hooks(self) -> None:
        """~/.copilot/hooks must not reach the contained reviewer.

        Copilot runs preToolUse hooks fail-closed. A user hook whose command
        lives outside the sandbox (RTK's matcher-less ``rtk hook copilot``,
        installed in ~/.local/bin) exits 127 there, and Copilot then denies
        every view/grep/glob call, so the grounded review cannot read the repo.
        The rest of ~/.copilot (credentials, config) must stay reachable.
        """
        cmd = llm_backends.build_isolated_command(
            "copilot",
            "my prompt",
            model=None,
            mode="grounded",
            target_dir=Path("/tmp/sample-repo"),
        )
        self.assertIn("SB_SHADOW_DIR=.copilot", cmd)
        self.assertIn("SB_SHADOW_OMIT=hooks", cmd)
        exposed = next(a for a in cmd if a.startswith("SB_EXPOSE="))
        self.assertNotIn(".copilot", exposed.removeprefix("SB_EXPOSE=").split())


class GroundedContainmentExposureTests(unittest.TestCase):
    """Grounded codex/pi/copilot wrap in OS containment; the wrapper must
    re-expose only the target, the backend's credential dir, and its install
    tree (read-only), and bind the target at its real absolute path when it
    lives under $HOME (plans cite absolute worktree paths)."""

    def setUp(self) -> None:
        super().setUp()
        patcher = patch.object(llm_backends, "containment_available", lambda: True)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Isolate CODEX_HOME: these fixtures assume the default ~/.codex home,
        # and an inherited CODEX_HOME from the developer's shell would point
        # _codex_real_home() elsewhere.
        env = patch.dict(os.environ, {"CODEX_HOME": ""})
        env.start()
        self.addCleanup(env.stop)

    def _fake_backend(
        self,
        home: Path,
        link_dir: str,
        pkg_dir: str,
        name: str,
        *,
        shebang: str = "#!/usr/bin/env node\n",
        with_package_json: bool = True,
    ) -> tuple[Path, Path, Path]:
        """Create a script ``name`` under ``home/<pkg_dir>/bin`` (with an
        optional package.json), and a PATH-entry symlink at
        ``home/<link_dir>/name`` pointing at it. Returns (link, script, pkg)."""
        pkg = home / pkg_dir
        (pkg / "bin").mkdir(parents=True)
        if with_package_json:
            (pkg / "package.json").write_text("{}\n")
        script = pkg / "bin" / name
        script.write_text(shebang)
        link = home / link_dir / name
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(script)
        return link, script, pkg

    def test_grounded_codex_wraps_and_exposes_credential_and_install_root(
        self,
    ) -> None:
        """Grounded codex re-exposes only the target, the ~/.codex/auth.json
        file (narrow, so a symlinked credential does not drag its whole parent
        dir in), and its own package directory, never the whole ~/.npm-global
        prefix, and invokes the resolved script path directly."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            link, script, pkg = self._fake_backend(
                home,
                ".npm-global/bin",
                ".npm-global/lib/node_modules/@openai/codex",
                "codex",
            )
            target = home / "projects" / "repo"
            target.mkdir(parents=True)
            (home / ".codex").mkdir(parents=True)
            (home / ".codex" / "auth.json").write_text("{}")
            with (
                patch.object(
                    llm_backends.os.path, "expanduser", return_value=str(home)
                ),
                patch.object(
                    llm_backends.shutil,
                    "which",
                    side_effect=lambda b: str(link) if b == "codex" else None,
                ),
            ):
                cmd = llm_backends.build_isolated_command(
                    "codex", "p", model=None, mode="grounded", target_dir=target
                )
        self.assertEqual(cmd[0], "unshare")
        argv = cmd
        self.assertIn("SB_EXPOSE_FILE=.codex/auth.json", argv)
        self.assertNotIn("SB_EXPOSE=.codex", argv)
        self.assertIn(f"SB_EXPOSE_RO={pkg.relative_to(home)}", argv)
        self.assertNotIn("SB_EXPOSE_RO=.npm-global", argv)
        self.assertIn("SB_BIND_TARGET_REAL=1", argv)
        self.assertIn(str(script.resolve()), argv)

    def test_backend_install_exposure_npm_package_is_narrow(self) -> None:
        """An npm-global install exposes only that package's directory, not
        ~/.npm-global or ~/.npm-global/bin wholesale."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            link, script, pkg = self._fake_backend(
                home,
                ".npm-global/bin",
                ".npm-global/lib/node_modules/@openai/codex",
                "codex",
            )
            with (
                patch.object(
                    llm_backends.os.path, "expanduser", return_value=str(home)
                ),
                patch.object(
                    llm_backends.shutil,
                    "which",
                    side_effect=lambda b: str(link) if b == "codex" else None,
                ),
            ):
                invoke, ro = llm_backends._backend_install_exposure("codex")
        assert invoke == str(script.resolve())
        assert str(pkg.relative_to(home)) in ro
        assert ".npm-global" not in ro
        assert ".npm-global/bin" not in ro

    def test_backend_install_exposure_local_bin_not_wholesale(self) -> None:
        """A backend at ~/.local/bin pointing into ~/.local/share/<pkg> must
        not expose ~/.local or ~/.local/share wholesale — only the package
        directory."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            link, script, pkg = self._fake_backend(
                home, ".local/bin", ".local/share/pkg", "foo"
            )
            with (
                patch.object(
                    llm_backends.os.path, "expanduser", return_value=str(home)
                ),
                patch.object(
                    llm_backends.shutil,
                    "which",
                    side_effect=lambda b: str(link) if b == "foo" else None,
                ),
            ):
                invoke, ro = llm_backends._backend_install_exposure("foo")
        assert str(pkg.relative_to(home)) in ro
        assert ".local" not in ro
        assert ".local/share" not in ro
        assert ".local/bin" not in ro

    def test_backend_install_exposure_includes_interpreter_under_home(self) -> None:
        """A script whose interpreter resolves under $HOME (e.g. nvm node)
        exposes only that interpreter's own directory."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            node = home / ".nvm" / "versions" / "node" / "v20" / "bin" / "node"
            node.parent.mkdir(parents=True)
            node.write_text("binary")
            link, script, pkg = self._fake_backend(
                home,
                ".local/bin",
                ".local/share/tool",
                "tool",
                shebang=f"#!{node}\n",
            )
            with (
                patch.object(
                    llm_backends.os.path, "expanduser", return_value=str(home)
                ),
                patch.object(
                    llm_backends.shutil,
                    "which",
                    side_effect=lambda b: str(link) if b == "tool" else None,
                ),
            ):
                invoke, ro = llm_backends._backend_install_exposure("tool")
        assert str(node.parent.relative_to(home)) in ro
        assert ".nvm" not in ro

    def test_backend_install_exposure_native_binary_own_dir(self) -> None:
        """A native binary (no package.json, no shebang) exposes only its own
        directory, not the containing top-level dir."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            bindir = home / ".local" / "bin"
            bindir.mkdir(parents=True)
            binfile = bindir / "mytool"
            binfile.write_bytes(b"\x7fELF")
            with (
                patch.object(
                    llm_backends.os.path, "expanduser", return_value=str(home)
                ),
                patch.object(
                    llm_backends.shutil,
                    "which",
                    side_effect=lambda b: str(binfile) if b == "mytool" else None,
                ),
            ):
                invoke, ro = llm_backends._backend_install_exposure("mytool")
        assert invoke == str(binfile)
        assert ".local/bin" in ro
        assert ".local" not in ro

    def test_backend_install_exposure_package_json_at_home_is_not_a_root(self) -> None:
        """A package.json at HOME is not an install root; keep the bin dir."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            bindir = home / ".local/bin"
            bindir.mkdir(parents=True)
            binfile = bindir / "agy"
            binfile.write_bytes(b"\x7fELF")
            (home / "package.json").write_text("{}\n")
            with (
                patch.object(
                    llm_backends.os.path, "expanduser", return_value=str(home)
                ),
                patch.object(
                    llm_backends.shutil,
                    "which",
                    side_effect=lambda b: str(binfile) if b == "agy" else None,
                ),
            ):
                invoke, ro = llm_backends._backend_install_exposure("agy")
        assert invoke == str(binfile)
        assert ro == [".local/bin"]

    def test_backend_install_exposure_empty_when_not_on_path(self) -> None:
        with patch.object(llm_backends.shutil, "which", return_value=None):
            assert llm_backends._backend_install_exposure("codex") == (None, [])

    def test_target_under_tmp_is_not_bound_at_real_path(self) -> None:
        """A /tmp target is in the hidden set; only the workspace bind exposes
        it, so the real-path bind flag must be absent (its real path is blanked)."""
        cmd = llm_backends.build_isolated_command(
            "pi", "p", model=None, mode="grounded", target_dir=Path("/tmp/repo")
        )
        self.assertIn("SB_TARGET_DIR=/tmp/repo", cmd)
        self.assertNotIn("SB_BIND_TARGET_REAL=1", cmd)

    def test_target_inside_exposed_dir_is_not_bound_at_real_path(self) -> None:
        """A target already inside a re-exposed dir is visible through that
        dir's full bind; re-binding would write into the real dir via its bind
        mount. The overlap guard must suppress the real-path bind. (codex now
        re-exposes only the auth.json *file*, so this uses pi, whose .pi dir is
        a directory exposure.)"""
        home = os.path.expanduser("~")
        cmd = llm_backends.build_isolated_command(
            "pi",
            "p",
            model=None,
            mode="grounded",
            target_dir=Path(f"{home}/.pi/scratch"),
        )
        self.assertNotIn("SB_BIND_TARGET_REAL=1", cmd)

    def test_target_under_workspace_dir_is_bound_at_real_path(self) -> None:
        """The workspace bind lives at the hidden $HOME/.so-workspace, so a
        real target named ``workspace`` (lowercase) no longer collides with it:
        its real absolute path must still be bound so plans citing it resolve."""
        home = os.path.expanduser("~")
        cmd = llm_backends.build_isolated_command(
            "pi",
            "p",
            model=None,
            mode="grounded",
            target_dir=Path(f"{home}/workspace/repo"),
        )
        self.assertIn("SB_BIND_TARGET_REAL=1", cmd)

    def test_target_under_reserved_bind_path_is_not_bound(self) -> None:
        """The reserved $HOME/.so-workspace bind path collides with a real
        target named .so-workspace: recreating its parent chain would try to
        mkdir inside the read-only bind and abort the script under set -e."""
        home = os.path.expanduser("~")
        cmd = llm_backends.build_isolated_command(
            "codex",
            "p",
            model=None,
            mode="grounded",
            target_dir=Path(f"{home}/.so-workspace/repo"),
        )
        self.assertNotIn("SB_BIND_TARGET_REAL=1", cmd)

    def test_target_is_home_does_not_crash(self) -> None:
        """A target equal to $HOME itself yields Path(".") from relative_to,
        whose .parts is empty — indexing [0] would raise IndexError before
        dispatch. The guard must treat it as "no real-path bind", not crash."""
        home = os.path.expanduser("~")
        cmd = llm_backends.build_isolated_command(
            "copilot",
            "p",
            model=None,
            mode="grounded",
            target_dir=Path(home),
        )
        self.assertNotIn("SB_BIND_TARGET_REAL=1", cmd)


class CodexShadowHomeTests(unittest.TestCase):
    """codex runs through a shadow CODEX_HOME in both modes to drop the global
    instruction files ($CODEX_HOME/AGENTS.md, AGENTS.override.md) that no codex
    flag removes; the stale sweep reclaims SIGKILLed temp dirs."""

    def setUp(self) -> None:
        super().setUp()
        patcher = patch.object(llm_backends, "containment_available", lambda: True)
        patcher.start()
        self.addCleanup(patcher.stop)
        which = patch.object(llm_backends.shutil, "which", return_value=None)
        which.start()
        self.addCleanup(which.stop)
        # Isolate CODEX_HOME: the default-home tests assume ~/.codex, and an
        # inherited CODEX_HOME would point _codex_real_home() elsewhere. Tests
        # that need a custom home patch it back over this.
        env = patch.dict(os.environ, {"CODEX_HOME": ""})
        env.start()
        self.addCleanup(env.stop)

    def test_text_only_runs_through_shim_and_drops_project_docs(self) -> None:
        cmd = llm_backends.build_isolated_command(
            "codex", "my prompt", model=None, mode="text-only"
        )
        self.assertIn(llm_backends._CODEX_HOME_SHIM, cmd)
        self.assertTrue(any(a.startswith("SO_SHIM_TMP=") for a in cmd))
        self.assertIn("-c", cmd)
        self.assertIn("project_doc_max_bytes=0", cmd)
        self.assertEqual(cmd[-1], "my prompt")

    def test_grounded_runs_through_shim_with_context_parity(self) -> None:
        cmd = llm_backends.build_isolated_command(
            "codex",
            "my prompt",
            model="o3",
            mode="grounded",
            target_dir=Path("/tmp/sample-repo"),
        )
        self.assertEqual(cmd[0], "unshare")
        self.assertIn(llm_backends._CODEX_HOME_SHIM, cmd)
        self.assertIn("--ignore-rules", cmd)
        self.assertIn("--ignore-user-config", cmd)
        self.assertIn("-c", cmd)
        self.assertIn("project_doc_max_bytes=0", cmd)
        self.assertTrue(any(a == "SO_SHIM_TMP=/tmp" for a in cmd))

    def test_grounded_custom_codex_home_is_exposed_relative(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            custom = home / "elsewhere"
            custom.mkdir()
            (custom / "auth.json").write_text("{}")
            with (
                patch.dict(os.environ, {"CODEX_HOME": str(custom)}),
                patch.object(
                    llm_backends.os.path, "expanduser", return_value=str(home)
                ),
            ):
                cmd = llm_backends.build_isolated_command(
                    "codex",
                    "p",
                    model=None,
                    mode="grounded",
                    target_dir=home / "repo",
                )
            self.assertIn("SB_EXPOSE_FILE=elsewhere/auth.json", cmd)
            self.assertIn(f"SO_AUTH_JSON={(custom / 'auth.json').resolve()}", cmd)

    def test_grounded_symlinked_auth_json_exposes_resolved_target(self) -> None:
        """A symlinked auth.json (config-managed) must resolve to its final
        target: the shadow home links the resolved file, and containment
        exposes that resolved file (not its parent dir, not the codex home) —
        exposing only the codex home leaves the second hop dangling under the
        $HOME tmpfs, while exposing the whole parent dir leaks its neighbours."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            real_file = home / "synced" / "codex" / "auth.json"
            real_file.parent.mkdir(parents=True)
            real_file.write_text("{}")
            codex_home = home / ".codex"
            codex_home.mkdir()
            (codex_home / "auth.json").symlink_to(real_file)
            with patch.object(
                llm_backends.os.path, "expanduser", return_value=str(home)
            ):
                cmd = llm_backends.build_isolated_command(
                    "codex",
                    "p",
                    model=None,
                    mode="grounded",
                    target_dir=home / "repo",
                )
            self.assertIn("SB_EXPOSE_FILE=synced/codex/auth.json", cmd)
            self.assertIn(f"SO_AUTH_JSON={real_file.resolve()}", cmd)

    def test_grounded_custom_home_symlinked_auth_exposes_real_codex_home(
        self,
    ) -> None:
        """The live-canary fixture shape: CODEX_HOME points at a dir whose
        auth.json is a symlink to ~/.codex/auth.json. The shim must link the
        resolved ~/.codex/auth.json and containment must expose that file, not
        the canary home."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            real_auth = home / ".codex" / "auth.json"
            real_auth.parent.mkdir(parents=True)
            real_auth.write_text("{}")
            canary = home / ".so-codex-canary-test"
            canary.mkdir()
            (canary / "auth.json").symlink_to(real_auth)
            with (
                patch.dict(os.environ, {"CODEX_HOME": str(canary)}),
                patch.object(
                    llm_backends.os.path, "expanduser", return_value=str(home)
                ),
            ):
                cmd = llm_backends.build_isolated_command(
                    "codex",
                    "p",
                    model=None,
                    mode="grounded",
                    target_dir=home / "repo",
                )
            self.assertIn("SB_EXPOSE_FILE=.codex/auth.json", cmd)
            self.assertIn(f"SO_AUTH_JSON={real_auth.resolve()}", cmd)

    def test_codex_auth_exposure_returns_relative_for_home_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            auth = home / "elsewhere" / "auth.json"
            auth.parent.mkdir()
            with patch.object(
                llm_backends.os.path, "expanduser", return_value=str(home)
            ):
                assert (
                    llm_backends._auth_exposure(auth, "codex")
                    == "elsewhere/auth.json"
                )

    def test_codex_auth_exposure_refuses_whitespace_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            auth = home / "Codex Home" / "auth.json"
            auth.parent.mkdir()
            with patch.object(
                llm_backends.os.path, "expanduser", return_value=str(home)
            ):
                with self.assertRaises(llm_backends.IsolationError):
                    llm_backends._auth_exposure(auth, "codex")

    def test_codex_auth_exposure_refuses_tmp_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            real = Path("/tmp") / f"so-codex-real-{time.time_ns()}" / "auth.json"
            with patch.object(
                llm_backends.os.path, "expanduser", return_value=str(home)
            ):
                with self.assertRaises(llm_backends.IsolationError):
                    llm_backends._auth_exposure(real, "codex")

    def test_codex_auth_exposure_none_outside_home_and_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            real = Path("/opt") / f"so-codex-real-{time.time_ns()}" / "auth.json"
            with patch.object(
                llm_backends.os.path, "expanduser", return_value=str(home)
            ):
                assert llm_backends._auth_exposure(real, "codex") is None

    def test_sweep_removes_only_owned_marker_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stale = root / "so-codex-home.stale"
            stale.mkdir()
            (stale / ".so-codex-shim").write_text("")
            # Fixed epoch (1970) instead of `time.time() - 100000`: the sweep
            # compares mtime against `time.time() - 24h`, so any pre-epoch-1970
            # stamp is unambiguously stale without reading the wall clock.
            os.utime(stale, (1.0, 1.0))

            fresh = root / "so-codex-home.fresh"
            fresh.mkdir()
            (fresh / ".so-codex-shim").write_text("")

            nomarker = root / "so-codex-home.nomarker"
            nomarker.mkdir()
            os.utime(nomarker, (1.0, 1.0))

            realdir = root / "real"
            realdir.mkdir()
            link = root / "so-codex-home.link"
            link.symlink_to(realdir)

            with patch.object(llm_backends.tempfile, "gettempdir", return_value=td):
                removed = llm_backends._sweep_stale_codex_homes()

            assert removed == 1
            assert not stale.exists()
            assert fresh.exists()
            assert nomarker.exists()
            assert link.is_symlink()

    def test_sweep_reports_zero_when_the_temp_root_cannot_be_listed(self) -> None:
        # An unlistable temp root yields no candidates. Reporting that as None
        # would hand callers a value they cannot count; the sweep's documented
        # return is the number removed, zero included.
        with patch.object(Path, "glob", side_effect=OSError("permission denied")):
            self.assertEqual(llm_backends._sweep_stale_codex_homes(), 0)


class RunCommandTimingOutcomeTests(unittest.TestCase):
    """`_run_command` records each attempt's outcome in `cli_common`'s timing
    log: `success`, `error`, `stall` and `timeout` are distinct labels, and
    that stall/timeout telemetry is what the stall-detection work exists to
    measure. Because the labels are read from the records the module persists,
    each test also pins the process outcome they describe."""

    def setUp(self) -> None:
        super().setUp()
        self._state = tempfile.TemporaryDirectory()
        self.addCleanup(self._state.cleanup)
        env = patch.dict(
            os.environ,
            {"AGENT_TOOLKIT_TIMING": "1", "XDG_STATE_HOME": self._state.name},
        )
        env.start()
        self.addCleanup(env.stop)

    def _attempt_outcomes(self) -> list[object]:
        log = Path(self._state.name) / "agent-toolkit/timing.jsonl"
        return [r["outcome"] for r in _read_jsonl(log) if r.get("name") == "backend_attempt"]

    @pytest.mark.allow_real_subprocess  # two real short-lived python children;
    # their exit codes are the outcomes under test.
    def test_exit_code_selects_success_or_error(self) -> None:
        rc, _out, _err = llm_backends._run_command(py("raise SystemExit(0)"), timeout=30)
        self.assertEqual(rc, 0)
        rc, _out, _err = llm_backends._run_command(py("raise SystemExit(3)"), timeout=30)
        self.assertEqual(rc, 3)
        self.assertEqual(self._attempt_outcomes(), ["success", "error"])

    def test_stall_window_completion_records_success(self) -> None:
        harness = _StallHarness(
            [{"stdout": [(0.1, b"done\n")], "exit_at": 0.2, "returncode": 0}]
        )
        with _patched_harness(harness):
            rc, out, _err = llm_backends._run_command(
                ["opencode"], 10, retries=0, stall_seconds=0.2
            )
        self.assertEqual((rc, out), (0, "done\n"))
        self.assertEqual(self._attempt_outcomes(), ["success"])

    def test_silent_process_is_recorded_as_stall(self) -> None:
        harness = _StallHarness(
            [{"stdout": [(0.1, b"step\n")], "exit_at": float("inf")}]
        )
        with _patched_harness(harness):
            with self.assertRaises(llm_backends.BackendTimeoutError) as cm:
                llm_backends._run_command(
                    ["opencode"], 10, retries=0, stall_seconds=0.2
                )
        self.assertTrue(cm.exception.stalled)
        self.assertEqual(self._attempt_outcomes(), ["stall"])

    def test_slow_process_is_recorded_as_timeout(self) -> None:
        harness = _StallHarness(
            [{"stdout": [(5.0, b"late\n")], "exit_at": float("inf")}]
        )
        with _patched_harness(harness):
            with self.assertRaises(llm_backends.BackendTimeoutError) as cm:
                llm_backends._run_command(
                    ["opencode"], 2, retries=0, stall_seconds=10
                )
        self.assertFalse(cm.exception.stalled)
        self.assertEqual(self._attempt_outcomes(), ["timeout"])


class _StallStream:
    """A fake stdout/stderr: carries a fixed fileno for the select/os.read fakes."""

    def __init__(self, harness: "_StallHarness", fd: int) -> None:
        self._harness = harness
        self._fd = fd
        self.closed = False

    def fileno(self) -> int:
        return self._fd

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._harness.closed_streams += 1
            self._harness.events.append("close")


class _FakeProc:
    """A subprocess stand-in: the Popen-ish surface `_run_command` and
    `_kill_active_process` actually touch (stdout/stderr filenos, pid, poll,
    wait, communicate).

    There is no real child here to block on, so a wait called without a
    deadline is recorded as the hang it would be on a process that never dies:
    both `wait` and `communicate` raise `AssertionError` when `timeout is None`.
    Only `None` — the completion-reap path legitimately passes a `remaining`
    budget that can be zero.
    """

    def __init__(self, harness: "_StallHarness") -> None:
        self._harness = harness
        self.pid = 12345
        self.returncode: int | None = None
        self.stdout = _StallStream(harness, harness.STDOUT_FD)
        self.stderr = _StallStream(harness, harness.STDERR_FD)
        self.reap_deadlines: list[float] = []

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if timeout is None:
            raise AssertionError("reap without a deadline would block")
        self.reap_deadlines.append(timeout)
        if self._harness._reap_hangs:
            # SIGKILL did not take: the process is still alive after the kill
            # grace window, so `poll()` keeps returning None.
            raise subprocess.TimeoutExpired(
                self._harness.active.get("cmd", "fake"), timeout
            )
        if self._harness._wait_raises:
            # Model a hung reaping attempt — but only once: in the real world
            # the caller SIGKILLs the process group after the wait timeout, and
            # a post-SIGKILL wait() always succeeds, so subsequent waits (the
            # kill + drain path's `_kill_active_process`) behave normally.
            self._harness._wait_raises = False
            raise subprocess.TimeoutExpired(
                self._harness.active.get("cmd", "fake"), timeout
            )
        self.returncode = self._harness.active.get("returncode", 0)  # type: ignore[arg-type]
        return self.returncode

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        if timeout is None:
            raise AssertionError("pipe read without a deadline would block")
        if self._harness._never_finishes:
            # The process outlives its deadline, so the read times out.
            raise subprocess.TimeoutExpired(
                self._harness.active.get("cmd", "fake"), timeout
            )
        self.returncode = self._harness.active.get("returncode", 0)  # type: ignore[arg-type]
        # A real communicate() closes both pipes when it completes.
        for stream in (self.stdout, self.stderr):
            stream.close()
        return "", ""


class _StallHarness:
    """Fake subprocess + clock + select for `_run_command`'s stall detection.

    ``attempts`` is a list of per-Popen attempt specs, consumed in order (so a
    retry starts a fresh attempt). Each spec is a dict with optional ``stdout``
    and ``stderr`` event lists (each ``(deliver_after_seconds, bytes)``, times
    relative to when that attempt starts), an ``exit_at`` time (both streams hit
    EOF then; relative to attempt start), and ``returncode``. No real
    subprocess and no real sleep: the clock only advances inside ``select()`` to
    the next scripted event or the wait deadline, and ``os.read``/``select`` are
    faked, so the stall window is observable in fast, deterministic tests.
    """

    STDOUT_FD = 3
    STDERR_FD = 4

    # A real monotonic clock advances between calls, and the stall poll loop
    # relies on that to make progress. The fake has to model it: with a clock
    # that only ever moves by the requested select() window, an accumulated
    # float residual (`stall_seconds - elapsed` left at ~5e-17) never reaches
    # zero, so "one more poll" spins forever instead of resolving. One
    # microsecond per read is a realistic tick.
    TICK = 1e-6

    def __init__(
        self,
        attempts: list[dict[str, object]],
        *,
        set_returncode_on_eof: bool = True,
        wait_raises: bool = False,
        reap_hangs: bool = False,
        never_finishes: bool = False,
    ) -> None:
        self._attempts = list(attempts)
        self._next = 0
        self.clock = 0.0
        self.active: dict[str, object] = {}
        self._current_proc: _FakeProc | None = None
        self._set_rc_on_eof = set_returncode_on_eof
        self._wait_raises = wait_raises
        self._reap_hangs = reap_hangs
        self._never_finishes = never_finishes
        self.procs: list[_FakeProc] = []
        self.events: list[str] = []
        self.killpg_calls: list[int] = []
        self.closed_streams = 0
        self._buf: dict[int, bytes] = {self.STDOUT_FD: b"", self.STDERR_FD: b""}
        self._idx: dict[int, int] = {self.STDOUT_FD: 0, self.STDERR_FD: 0}

    # ---- fakes wired into llm_backends ----
    def monotonic(self) -> float:
        self.clock += self.TICK
        return self.clock

    def popen(self, *args: object, **kwargs: object) -> _FakeProc:
        spec = dict(self._attempts[self._next])
        self._next += 1
        spec["_start"] = self.clock
        self.active = spec
        self._buf = {self.STDOUT_FD: b"", self.STDERR_FD: b""}
        self._idx = {self.STDOUT_FD: 0, self.STDERR_FD: 0}
        self._current_proc = _FakeProc(self)
        self.procs.append(self._current_proc)
        return self._current_proc

    def killpg(self, pgid: int, sig: int) -> None:
        self.events.append("killpg")
        self.killpg_calls.append(pgid)

    def _events(self, fd: int) -> list[tuple[float, bytes]]:
        key = "stdout" if fd == self.STDOUT_FD else "stderr"
        return self.active.get(key, [])  # type: ignore[return-value]

    def _eof(self, fd: int) -> bool:
        events = self._events(fd)
        base = self.active["_start"]  # type: ignore[index]
        exit_at = self.active.get("exit_at", float("inf"))  # type: ignore[arg-type]
        return self._idx[fd] >= len(events) and self.clock >= (exit_at + base)

    def select(
        self,
        rlist: list[int],
        wlist: list[int],
        xlist: list[int],
        timeout: float | None,
    ) -> tuple[list[int], list[int], list[int]]:
        now = self.clock
        next_event = float("inf")
        for fd in (self.STDOUT_FD, self.STDERR_FD):
            events = self._events(fd)
            if self._idx[fd] < len(events):
                next_event = min(
                    next_event, events[self._idx[fd]][0] + self.active["_start"]
                )
        target = min(now + (timeout or 0), next_event)
        self.clock = target
        for fd in (self.STDOUT_FD, self.STDERR_FD):
            events = self._events(fd)
            base = self.active["_start"]
            while (
                self._idx[fd] < len(events)
                and (events[self._idx[fd]][0] + base) <= target
            ):
                self._buf[fd] += events[self._idx[fd]][1]
                self._idx[fd] += 1
        ready: list[int] = []
        for fd in rlist:
            if self._buf[fd]:
                ready.append(fd)
            elif self._eof(fd):
                ready.append(fd)
        return ready, [], []

    def read(self, fd: int, n: int) -> bytes:
        if self._eof(fd) and not self._buf[fd]:
            # Both streams at EOF means the process completed; mirror Popen
            # setting returncode once the streams close — unless the test wants
            # returncode to stay None until wait() is called (Bug 1 repro).
            if (
                self._set_rc_on_eof
                and self._eof(self.STDOUT_FD)
                and self._eof(self.STDERR_FD)
                and self._current_proc is not None
                and self._current_proc.returncode is None
            ):
                self._current_proc.returncode = self.active.get(
                    "returncode", 0
                )  # type: ignore[arg-type]
            return b""
        data = self._buf[fd][:n]
        self._buf[fd] = self._buf[fd][n:]
        return data


@contextmanager
def _patched_harness(harness: _StallHarness) -> Iterator[None]:
    """Patch the subprocess/clock/select primitives `_run_command` uses."""
    with (
        patch.object(llm_backends.subprocess, "Popen", harness.popen),
        patch.object(llm_backends.select, "select", harness.select),
        patch.object(llm_backends.time, "monotonic", harness.monotonic),
        patch.object(llm_backends.os, "read", harness.read),
        patch.object(llm_backends.os, "killpg", harness.killpg),
        patch.object(llm_backends.os, "getpgid", lambda pid: pid),
    ):
        yield


class StallDetectionTests(unittest.TestCase):
    """`_run_command`'s output-stall detection, with faked process/clock/select.

    The earlier retry tests (test_60/test_61) sleep for real; these exercise the
    stall path without real subprocesses or sleeps, per the backlog plan's
    "must not sleep for real (patch the clock/select)" requirement.
    """

    def test_stall_raises_with_stalled_flag_and_no_retry(self) -> None:
        # A process that emits one line then goes silent: a silent gateway
        # stall. With retries=0 it raises immediately, flagged stalled=True, and
        # was killed at the stall window (~0.2s), not the 10s overall cap.
        harness = _StallHarness(
            [{"stdout": [(0.1, b"step_start\n")], "exit_at": float("inf")}]
        )
        with _patched_harness(harness):
            with self.assertRaises(llm_backends.BackendTimeoutError) as cm:
                llm_backends._run_command(
                    ["opencode"], 10, retries=0, stall_seconds=0.2
                )
        self.assertTrue(cm.exception.stalled)
        self.assertIn("stalled after 0.2s", str(cm.exception))
        self.assertIsNone(llm_backends._active_process)
        # No retry: only the single attempt was ever spawned.
        self.assertEqual(harness._next, 1)

    def test_slow_but_progressing_is_not_killed(self) -> None:
        # A slow-but-progressing run: bytes keep arriving inside each stall
        # window. It must complete normally, never be killed as a stall, and
        # never be retried.
        harness = _StallHarness(
            [
                {
                    "stdout": [(0.1, b"a\n"), (0.2, b"b\n"), (0.3, b"c\n")],
                    "exit_at": 0.4,
                    "returncode": 0,
                }
            ]
        )
        with _patched_harness(harness):
            rc, out, err = llm_backends._run_command(
                ["opencode"], 10, retries=1, stall_seconds=0.2
            )
        self.assertEqual(rc, 0)
        self.assertEqual(out, "a\nb\nc\n")
        self.assertEqual(harness._next, 1)

    def test_full_timeout_is_not_a_stall_and_does_not_retry(self) -> None:
        # One event far beyond the overall timeout, but within the much larger
        # stall window: this is a (very slow) timeout, not a stall. It must NOT
        # retry and must report stalled=False.
        harness = _StallHarness(
            [{"stdout": [(5.0, b"late\n")], "exit_at": float("inf")}]
        )
        with _patched_harness(harness):
            with self.assertRaises(llm_backends.BackendTimeoutError) as cm:
                llm_backends._run_command(
                    ["opencode"], 2, retries=1, stall_seconds=10
                )
        self.assertFalse(cm.exception.stalled)
        self.assertIn("timed out after 2s", str(cm.exception))
        self.assertEqual(harness._next, 1)

    def test_complete_reaps_process_before_returning_returncode(self) -> None:
        # Both pipes hit EOF, but a real process can close its pipes a moment
        # before it exits, leaving returncode None. `_run_command` must reap
        # the process (wait()) and return its real exit code — not a None that
        # every caller would misread as error. The fake's returncode stays
        # None until wait() is called, so a passing test proves wait() ran.
        harness = _StallHarness(
            [{"stdout": [(0.1, b"out\n")], "exit_at": 0.2, "returncode": 7}],
            set_returncode_on_eof=False,
        )
        with _patched_harness(harness):
            rc, out, err = llm_backends._run_command(
                ["opencode"], 10, retries=1, stall_seconds=0.2
            )
        self.assertEqual(rc, 7)
        self.assertEqual(out, "out\n")

    def test_complete_wait_timeout_falls_to_kill_and_drain(self) -> None:
        # EOF on both pipes but the process never actually exits within the
        # remaining overall budget: the completion read was a red herring, so
        # the run must go down the kill + drain timeout path — raising a
        # non-stalled BackendTimeoutError — rather than returning a None
        # returncode.
        harness = _StallHarness(
            [{"stdout": [(0.1, b"out\n")], "exit_at": 0.2, "returncode": 7}],
            set_returncode_on_eof=False,
            wait_raises=True,
        )
        with _patched_harness(harness):
            with self.assertRaises(llm_backends.BackendTimeoutError) as cm:
                llm_backends._run_command(
                    ["opencode"], 2, retries=0, stall_seconds=0.2
                )
        self.assertFalse(cm.exception.stalled)
        self.assertIn("timed out after 2s", str(cm.exception))
        self.assertIn("(attempt 1 timed out)", str(cm.exception))

    def test_stall_then_timeout_suffix_names_both_attempts(self) -> None:
        # Attempt 1 stalls and retries; attempt 2 runs out the overall
        # timeout. A full timeout does not retry, so the plain-timeout suffix
        # "(all N attempts timed out)" would be wrong here — the message must
        # name each attempt's actual outcome.
        harness = _StallHarness(
            [
                {"stdout": [(0.1, b"step_start\n")], "exit_at": float("inf")},
                # Attempt 2 keeps bytes arriving every 0.15s (inside each 0.2s
                # stall window) until the 2s overall cap expires: a slow run,
                # not a stall.
                {
                    "stdout": [(0.1 + 0.15 * k, b"x") for k in range(13)],
                    "exit_at": float("inf"),
                },
            ]
        )
        with _patched_harness(harness):
            with self.assertRaises(llm_backends.BackendTimeoutError) as cm:
                llm_backends._run_command(
                    ["opencode"], 2, retries=1, stall_seconds=0.2
                )
        self.assertFalse(cm.exception.stalled)
        self.assertIn(
            "timed out after 2s — killed (attempt 1 stalled; attempt 2 timed out)",
            str(cm.exception),
        )
        self.assertEqual(harness._next, 2)

    def test_stall_then_stall_suffix_names_both_attempts(self) -> None:
        # Both attempts stall (the gateway is down, not slow). With retries=1
        # the second stall is terminal: the suffix must read "(attempt 1
        # stalled; attempt 2 stalled)", not a blanket "all N attempts timed
        # out".
        harness = _StallHarness(
            [
                {"stdout": [(0.1, b"step_start\n")], "exit_at": float("inf")},
                {"stdout": [(0.1, b"step_start\n")], "exit_at": float("inf")},
            ]
        )
        with _patched_harness(harness):
            with self.assertRaises(llm_backends.BackendTimeoutError) as cm:
                llm_backends._run_command(
                    ["opencode"], 2, retries=1, stall_seconds=0.2
                )
        self.assertTrue(cm.exception.stalled)
        self.assertIn(
            "stalled after 0.2s with no output — killed (attempt 1 stalled;"
            " attempt 2 stalled)",
            str(cm.exception),
        )
        self.assertEqual(harness._next, 2)


class WaitBoundTests(unittest.TestCase):
    """Every wait after a kill is bounded, and the retry loop is capped.

    Fakes drive everything: no real child, no sleeping. `_FakeProc` records the
    deadline each reap is given and refuses a wait with none, so a bound that
    goes missing is observable without ever blocking a test run.
    """

    def test_stall_kills_the_process_group_before_closing_its_pipes(self) -> None:
        # The kill has to come first: the routes that skip it (an inverted
        # `proc is None` or `proc.poll() is not None` guard) leave the group
        # alive and hand back pipes nothing will ever release. The handles must
        # also be closed, so attempts cannot leak descriptors.
        harness = _StallHarness(
            [{"stdout": [(0.1, b"step_start\n")], "exit_at": float("inf")}]
        )
        with _patched_harness(harness):
            with self.assertRaises(llm_backends.BackendTimeoutError):
                llm_backends._run_command(
                    ["opencode"], 10, retries=0, stall_seconds=0.2
                )
        self.assertEqual(harness.killpg_calls, [12345])
        self.assertEqual(harness.events, ["killpg", "close", "close"])
        self.assertIsNone(llm_backends._active_process)

    def test_timeout_path_kills_and_closes_too(self) -> None:
        # The `stall_seconds is None` path has its own kill; it must close the
        # handles there as well, and the close must not replace the timeout it
        # is reporting.
        harness = _StallHarness([{}], never_finishes=True)
        with _patched_harness(harness):
            with self.assertRaises(llm_backends.BackendTimeoutError) as cm:
                llm_backends._run_command(["agy"], 5, retries=0)
        self.assertFalse(cm.exception.stalled)
        self.assertEqual(harness.killpg_calls, [12345])
        self.assertEqual(harness.events, ["killpg", "close", "close"])

    @pytest.mark.regression(
        "unbounded-reap-after-stall-kill",
        "AssertionError: reap without a deadline would block",
    )
    def test_reap_after_a_surviving_kill_still_raises(self) -> None:
        # SIGKILL delivered but the process is still alive: the reap must give
        # up at its deadline and the call must still report the stall, instead
        # of waiting for a process that may never die.
        harness = _StallHarness(
            [{"stdout": [(0.1, b"step_start\n")], "exit_at": float("inf")}],
            reap_hangs=True,
        )
        with _patched_harness(harness):
            with self.assertRaises(llm_backends.BackendTimeoutError) as cm:
                llm_backends._run_command(
                    ["opencode"], 10, retries=0, stall_seconds=0.2
                )
        self.assertTrue(cm.exception.stalled)
        self.assertEqual(len(harness.procs[0].reap_deadlines), 1)
        # A process that outlived its kill still gets its handles closed, so a
        # retry cannot accumulate descriptors.
        self.assertEqual(harness.events, ["killpg", "close", "close"])
        self.assertIsNone(llm_backends._active_process)

    def test_retry_budget_is_retries_plus_one_attempts(self) -> None:
        # Driven by the always-timing-out fake: the spawn count, not only the
        # message, pins the budget at retries + 1 attempts.
        harness = _StallHarness([{}, {}, {}], never_finishes=True)
        with _patched_harness(harness):
            with self.assertRaises(llm_backends.BackendTimeoutError) as cm:
                llm_backends._run_command(["agy"], 5, retries=2)
        self.assertEqual(len(harness.procs), 3)
        self.assertFalse(cm.exception.stalled)

    def test_stall_retry_budget_is_the_hard_cap(self) -> None:
        # Every attempt stalls: the run must stop at retries + 1 attempts, not
        # keep spawning while the gateway stays silent.
        stall = {"stdout": [(0.1, b"step_start\n")], "exit_at": float("inf")}
        harness = _StallHarness([stall, stall, stall, stall])
        with _patched_harness(harness):
            with self.assertRaises(llm_backends.BackendTimeoutError) as cm:
                llm_backends._run_command(
                    ["opencode"], 10, retries=3, stall_seconds=0.2
                )
        self.assertEqual(len(harness.procs), 4)
        self.assertTrue(cm.exception.stalled)


class StallRetryTelemetryTests(_LogPathRedirected):
    """A stall-triggered retry records fallback_reason="stall" in the telemetry."""

    def test_stall_retry_records_fallback_reason_stall(self) -> None:
        # Attempt 0 stalls (silent after one line); attempt 1 recovers with
        # output. The single backend-call record for the whole run must carry
        # fallback_reason="stall" and a success outcome.
        harness = _StallHarness(
            [
                {"stdout": [(0.1, b"step_start\n")], "exit_at": float("inf")},
                {"stdout": [(0.1, b"done\n")], "exit_at": 0.2, "returncode": 0},
            ]
        )
        with (
            _patched_harness(harness),
            patch.object(llm_backends, "_backend_call_log_path", lambda: self.log_path),
        ):
            with llm_backends._track_backend_call("opencode", "m", "p", mode="text-only", timeout_seconds=30):
                rc, out, err = llm_backends._run_command(
                    ["opencode"], 10, retries=1, stall_seconds=0.2
                )
        self.assertEqual(rc, 0)
        self.assertEqual(out, "done\n")
        records = _read_jsonl(self.log_path)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["outcome"], "success")
        self.assertEqual(records[0]["fallback_reason"], "stall")


def _write_image(tmpdir: Path, name: str, size: int = 20) -> Path:
    """Write a small regular file with an image suffix."""
    path = tmpdir / name
    path.write_bytes(b"0" * size)
    return path


class ImageCapabilityTableTests(unittest.TestCase):
    def test_capable_backends_in_priority_order(self) -> None:
        self.assertEqual(
            llm_backends.image_capable_backends(),
            ["codex", "pi", "opencode", "copilot"],
        )

    def test_agy_has_no_image_input(self) -> None:
        self.assertIsNone(llm_backends.BACKEND_IMAGE_INPUT["agy"])

    def test_image_argv_flag_kind(self) -> None:
        self.assertEqual(
            llm_backends.image_argv("codex", ["a.png", "b.png"]),
            ["-i", "a.png", "-i", "b.png"],
        )
        self.assertEqual(
            llm_backends.image_argv("copilot", ["a.png"]),
            ["--attachment", "a.png"],
        )
        self.assertEqual(
            llm_backends.image_argv("opencode", ["a.png"]),
            ["--file", "a.png"],
        )

    def test_image_argv_at_file_kind(self) -> None:
        self.assertEqual(
            llm_backends.image_argv("pi", ["a.png", "b.png"]),
            ["@a.png", "@b.png"],
        )

    def test_image_argv_agy_raises(self) -> None:
        with self.assertRaises(llm_backends.IsolationError):
            llm_backends.image_argv("agy", ["a.png"])


class ValidateImagesTests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.addCleanup(self._tmpdir.cleanup)

    def test_valid_png_passes(self) -> None:
        p = _write_image(self.tmp, "a.png")
        llm_backends.validate_images([str(p)])

    def test_nonexistent_path_rejected(self) -> None:
        with self.assertRaises(llm_backends.ImageValidationError):
            llm_backends.validate_images([str(self.tmp / "missing.png")])

    def test_directory_rejected(self) -> None:
        d = self.tmp / "adir.png"
        d.mkdir()
        with self.assertRaises(llm_backends.ImageValidationError):
            llm_backends.validate_images([str(d)])

    def test_unsupported_suffix_rejected(self) -> None:
        p = _write_image(self.tmp, "a.txt")
        with self.assertRaises(llm_backends.ImageValidationError):
            llm_backends.validate_images([str(p)])

    def test_suffixless_file_reports_missing_format(self) -> None:
        # The rejection must name the offending file and say the format is
        # absent, rather than reporting an empty suffix as the format.
        p = _write_image(self.tmp, "image")
        with self.assertRaises(llm_backends.ImageValidationError) as cm:
            llm_backends.validate_images([str(p)])
        self.assertIn(str(p), str(cm.exception))
        self.assertIn("'(none)'", str(cm.exception))

    def test_count_limit(self) -> None:
        paths = [
            str(_write_image(self.tmp, f"a{i}.png"))
            for i in range(llm_backends.MAX_IMAGE_COUNT + 1)
        ]
        with self.assertRaises(llm_backends.ImageValidationError):
            llm_backends.validate_images(paths)

    def test_per_image_size_limit(self) -> None:
        p = _write_image(self.tmp, "big.png", size=200)
        with patch.object(llm_backends, "MAX_IMAGE_BYTES", 8):
            with self.assertRaises(llm_backends.ImageValidationError):
                llm_backends.validate_images([str(p)])


class StageImagesTests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.addCleanup(self._tmpdir.cleanup)

    def test_stages_indexed_under_home_and_cleans_up(self) -> None:
        src = _write_image(self.tmp, "sprite draft.png")
        staged = llm_backends.stage_images([str(src)])
        try:
            self.assertEqual(len(staged.paths), 1)
            self.assertEqual(staged.paths[0].name, "0.png")
            self.assertTrue(staged.paths[0].is_file())
            self.assertEqual(staged.staging_dir.parent, Path.home())
            self.assertEqual(staged.expose_rel, staged.staging_dir.name)
        finally:
            staged.cleanup()
        self.assertFalse(staged.staging_dir.exists())

    def test_cleanup_tolerates_an_already_removed_staging_dir(self) -> None:
        # The runner owns the cleanup call and may repeat it; a second cleanup
        # must be a no-op, not a FileNotFoundError on the caller's path.
        staging = self.tmp / "so-images-already-gone"
        staging.mkdir()
        staged = llm_backends.StagedImages(paths=[], staging_dir=staging)
        staged.cleanup()
        self.assertFalse(staging.exists())
        staged.cleanup()

    def test_failed_copy_surfaces_the_copy_error_not_the_cleanup_error(
        self,
    ) -> None:
        # Staging a batch fails halfway: the partial staging dir is cleaned up,
        # and the caller must see the *copy* failure. A cleanup failure during
        # that best-effort removal must not replace it.
        sentinel = FileNotFoundError("source vanished")
        cleanup_calls: list[str] = []

        def failing_rmdir(path: str | int, *args: object, **kwargs: object) -> None:
            cleanup_calls.append(str(path))
            raise OSError("cleanup refused")

        with (
            patch.object(llm_backends.shutil, "copy2", side_effect=sentinel),
            patch.object(llm_backends.shutil.os, "rmdir", side_effect=failing_rmdir),
        ):
            with self.assertRaises(FileNotFoundError) as cm:
                llm_backends.stage_images([str(self.tmp / "sprite.png")])
        self.assertIs(cm.exception, sentinel)
        self.assertTrue(cleanup_calls)


class ImageArgvBuildTests(_ContainmentStubbed):
    def test_codex_text_only_image_before_prompt(self) -> None:
        cmd = llm_backends.build_isolated_command(
            "codex", "rubric", images=["a.png", "b.png"]
        )
        self.assertIn("-i", cmd)
        self.assertEqual(cmd[cmd.index("-i") : cmd.index("-i") + 2], ["-i", "a.png"])
        self.assertEqual(cmd[-1], "rubric")

    def test_pi_at_file_before_prompt(self) -> None:
        cmd = llm_backends.build_isolated_command("pi", "rubric", images=["a.png"])
        self.assertIn("@a.png", cmd)
        self.assertLess(cmd.index("@a.png"), cmd.index("rubric"))

    def test_copilot_attachment_after_prompt(self) -> None:
        cmd = llm_backends.build_isolated_command(
            "copilot", "rubric", images=["a.png"]
        )
        self.assertIn("--attachment", cmd)
        self.assertLess(cmd.index("rubric"), cmd.index("--attachment"))

    def test_opencode_file_flag_after_prompt_and_readonly_expose(self) -> None:
        cmd = llm_backends.build_isolated_command(
            "opencode", "rubric", images=["/home/u/img.png"], expose_ro_extra=["so-images-x"]
        )
        self.assertIn("--file", cmd)
        # --file is an array option that would greedily consume a following
        # prompt, so it must trail the prompt, not precede it.
        self.assertLess(cmd.index("rubric"), cmd.index("--file"))
        self.assertEqual(cmd[cmd.index("--file") + 1], "/home/u/img.png")
        self.assertIn("SB_EXPOSE_RO=so-images-x", " ".join(cmd))

    def test_agy_images_raises(self) -> None:
        with self.assertRaises(llm_backends.IsolationError):
            llm_backends.build_isolated_command("agy", "rubric", images=["a.png"])

    def test_grounded_images_rejected(self) -> None:
        with self.assertRaises(llm_backends.IsolationError):
            llm_backends.build_isolated_command(
                "codex", "rubric", mode="grounded", images=["a.png"]
            )



class BackendErrorDetailTests(unittest.TestCase):
    """A backend failure message keeps the *tail* of a verbose backend's output.

    Regression, 2026-11-19: an outdated codex CLI wrote progress chatter to
    stderr and its real error last; the reported message held only the
    chatter, so the cause was invisible and a session shelled out to the
    backend directly to find it.
    """

    PREAMBLE = "".join(f"[codex] reading project doc chunk {i}\n" for i in range(40))
    FATAL = (
        "error: unexpected argument '--no-session' found; "
        "this Codex CLI build is 0.162.1, upgrade to >=0.170\n"
    )
    # Trailing chatter after the fatal line: the fatal token must then be
    # reachable only with the default budget, so restoring a small head/tail
    # limit (`limit=200`) fails this test instead of passing by luck.
    TRAILER = "[codex] flushing\n" * 40

    @pytest.mark.regression(
        "agy-recorded-quota-line-classifies",
        "TypeError: _backend_failure() got an unexpected keyword argument 'backend'",
    )
    def test_agy_recorded_quota_line_raises_distinct_error(self) -> None:
        corpus = json.loads(
            (Path(__file__).parent / "fixtures" / "agy_error_corpus.json").read_text(
                encoding="utf-8"
            )
        )
        exc = llm_backends._backend_failure(
            "exited 1",
            stderr="progress\n" + corpus["quota"]["line"],
            backend="agy",
        )
        self.assertIsInstance(exc, llm_backends.BackendQuotaError)
        self.assertIsInstance(exc, llm_backends.BackendError)
        self.assertNotIn("Resets in", str(exc))

    @pytest.mark.regression(
        "agy-malformed-line-fails-loudly",
        "TypeError: _backend_failure() got an unexpected keyword argument 'backend'",
    )
    def test_agy_malformed_line_remains_plain_backend_error(self) -> None:
        corpus = json.loads(
            (Path(__file__).parent / "fixtures" / "agy_error_corpus.json").read_text(
                encoding="utf-8"
            )
        )
        exc = llm_backends._backend_failure(
            "exited 1",
            stderr=corpus["malformed"]["line"],
            backend="agy",
        )
        self.assertIs(type(exc), llm_backends.BackendError)

    def test_agy_not_found_fixture_is_plain_with_cause_visible(self) -> None:
        corpus = json.loads(
            (Path(__file__).parent / "fixtures" / "agy_error_corpus.json").read_text(
                encoding="utf-8"
            )
        )
        exc = llm_backends._backend_failure(
            "exited 1",
            stderr=corpus["not_found"]["line"],
            backend="agy",
        )
        self.assertIs(type(exc), llm_backends.BackendError)
        self.assertIn("NOT_FOUND", str(exc))

    @pytest.mark.regression(
        "agy-terminal-error-after-cleanup",
        "AssertionError: 'BackendQuotaError' != 'BackendError'",
    )
    def test_agy_only_terminal_prefixed_line_is_structured(self) -> None:
        corpus = json.loads(
            (Path(__file__).parent / "fixtures" / "agy_error_corpus.json").read_text(
                encoding="utf-8"
            )
        )
        exc = llm_backends._backend_failure(
            "exited 1",
            stderr=corpus["quota"]["line"] + "\ncleanup complete",
            backend="agy",
        )
        self.assertIs(type(exc), llm_backends.BackendError)

    @pytest.mark.regression(
        "agy-quota-in-stdout-only",
        "AssertionError: 'BackendQuotaError' != 'BackendError'",
    )
    def test_agy_quota_payload_is_not_read_from_stdout(self) -> None:
        corpus = json.loads(
            (Path(__file__).parent / "fixtures" / "agy_error_corpus.json").read_text(
                encoding="utf-8"
            )
        )
        exc = llm_backends._backend_failure(
            "exited 1",
            stderr="",
            stdout=corpus["quota"]["line"],
            backend="agy",
        )
        self.assertIs(type(exc), llm_backends.BackendError)

    @pytest.mark.regression(
        "agy-incomplete-quota-shape",
        "AssertionError: 'BackendQuotaError' != 'BackendError'",
    )
    def test_agy_incomplete_quota_shape_is_plain_error(self) -> None:
        exc = llm_backends._backend_failure(
            "exited 1",
            stderr='AGY_ERROR: {"status":"RESOURCE_EXHAUSTED","error_code":429,"code_kind":"http"}',
            backend="agy",
        )
        self.assertIs(type(exc), llm_backends.BackendError)

    @pytest.mark.regression(
        "grpc-quota-message-correct",
        "AssertionError: 'HTTP 429' not found",
    )
    def test_grpc_quota_payload_keeps_grpc_cause(self) -> None:
        exc = llm_backends._backend_failure(
            "exited 1",
            stderr=(
                'AGY_ERROR: {"status":"RESOURCE_EXHAUSTED","error_code":429,'
                '"code_kind":"grpc","retryable":true}'
            ),
            backend="agy",
        )
        self.assertIsInstance(exc, llm_backends.BackendQuotaError)
        self.assertIn("gRPC", str(exc))

    @pytest.mark.regression(
        "agy-permission-before-structured-error",
        "AssertionError: 'BackendError' != 'BackendToolPermissionDeniedError'",
    )
    def test_permission_denial_precedes_terminal_structured_error(self) -> None:
        exc = llm_backends._backend_failure(
            "exited 0",
            stderr=(
                "no output produced - a tool required the command permission; "
                "re-run with --dangerously-skip-permissions\n"
                'AGY_ERROR: {"status":"NOT_FOUND","error_code":404,'
                '"code_kind":"http","retryable":false}'
            ),
            backend="agy",
        )
        self.assertIsInstance(exc, llm_backends.BackendToolPermissionDeniedError)

    @pytest.mark.regression(
        "agy-large-json-integer-loud-failure",
        "ValueError: Exceeds the limit",
    )
    def test_agy_large_json_integer_fails_as_plain_error(self) -> None:
        exc = llm_backends._backend_failure(
            "exited 1",
            stderr='AGY_ERROR: {"error_code":' + ("9" * 5000) + "}",
            backend="agy",
        )
        self.assertIs(type(exc), llm_backends.BackendError)

    @pytest.mark.regression(
        "quota-cooldown-log-history",
        "AttributeError: module 'llm_backends' has no attribute "
        "'_quota_cooldown_remaining_seconds'",
    )
    def test_quota_cooldown_history_uses_latest_failure_and_expiry(self) -> None:
        now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "backend_calls.jsonl"
            rows = [
                {
                    "ts": "2026-12-15T11:50:00+00:00",
                    "backend": "agy",
                    "outcome": "error",
                    "error_kind": "quota",
                },
                {
                    "ts": "2026-12-15T11:55:00+00:00",
                    "backend": "agy",
                    "outcome": "error",
                    "error_kind": "quota",
                },
            ]
            with path.open("w", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(json.dumps(row) + "\n")
            remaining = llm_backends._quota_cooldown_remaining_seconds(
                "agy", now=now, path=path
            )
        self.assertEqual(remaining, 25 * 60)

    @pytest.mark.regression(
        "quota-cooldown-exact-24h-boundary",
        "AssertionError: 1500 != 600",
    )
    def test_quota_cooldown_excludes_exact_24h_boundary_row(self) -> None:
        now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "backend_calls.jsonl"
            rows = [
                {
                    "ts": "2026-12-14T12:00:00+00:00",
                    "backend": "agy",
                    "outcome": "error",
                    "error_kind": "quota",
                },
                {
                    "ts": "2026-12-15T11:55:00+00:00",
                    "backend": "agy",
                    "outcome": "error",
                    "error_kind": "quota",
                },
            ]
            with path.open("w", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(json.dumps(row) + "\n")
            remaining = llm_backends._quota_cooldown_remaining_seconds(
                "agy", now=now, path=path
            )
        self.assertEqual(remaining, 10 * 60)

    @pytest.mark.regression(
        "quota-cooldown-subsecond-floor",
        "AssertionError: 899 != 900",
    )
    def test_quota_cooldown_rounds_partial_second_up(self) -> None:
        now = datetime(2026, 12, 15, 11, 55, 14, 500000, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "backend_calls.jsonl"
            row = {
                "ts": "2026-12-15T11:55:14.000000+00:00",
                "backend": "agy",
                "outcome": "error",
                "error_kind": "quota",
            }
            path.write_text(json.dumps(row) + "\n", encoding="utf-8")
            remaining = llm_backends._quota_cooldown_remaining_seconds(
                "agy", now=now, path=path
            )
        self.assertEqual(remaining, 15 * 60)

    @pytest.mark.regression(
        "quota-cooldown-real-reset-override",
        "AttributeError: module 'llm_backends' does not have the attribute "
        "'_real_reset_remaining_seconds'",
    )
    def test_quota_cooldown_real_reset_extends_but_never_shortens(self) -> None:
        now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "backend_calls.jsonl"
            path.write_text(
                json.dumps(
                    {
                        "ts": "2026-12-15T11:55:00+00:00",
                        "backend": "codex",
                        "outcome": "error",
                        "error_kind": "quota",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            with patch.object(
                llm_backends, "_real_reset_remaining_seconds", return_value=3600
            ):
                remaining = llm_backends._quota_cooldown_remaining_seconds(
                    "codex", now=now, path=path
                )
            self.assertEqual(remaining, 3600)  # real reset extends the guess
            with patch.object(
                llm_backends, "_real_reset_remaining_seconds", return_value=100
            ):
                remaining = llm_backends._quota_cooldown_remaining_seconds(
                    "codex", now=now, path=path
                )
            self.assertEqual(remaining, 10 * 60)  # shorter reset never shortens
            with patch.object(
                llm_backends, "_real_reset_remaining_seconds", return_value=None
            ):
                remaining = llm_backends._quota_cooldown_remaining_seconds(
                    "codex", now=now, path=path
                )
            self.assertEqual(remaining, 10 * 60)  # no source: exact prior guess

    @pytest.mark.regression(
        "quota-cooldown-real-reset-non-codex",
        "AttributeError: module 'llm_backends' does not have the attribute "
        "'_real_reset_remaining_seconds'",
    )
    def test_real_reset_remaining_seconds_non_codex_is_none(self) -> None:
        now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
        self.assertIsNone(llm_backends._real_reset_remaining_seconds("agy", now))
        self.assertIsNone(llm_backends._real_reset_remaining_seconds("pi", now))

    def test_real_reset_remaining_seconds_never_raises_on_consult_failure(self) -> None:
        import quota_status

        now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
        with patch.object(
            quota_status,
            "soonest_reset_remaining_seconds",
            side_effect=RuntimeError("consult blew up"),
        ):
            self.assertIsNone(
                llm_backends._real_reset_remaining_seconds("codex", now)
            )

    @pytest.mark.regression(
        "backend-error-message-keeps-output-tail",
        "AssertionError: '0.162.1' not found in 'no text output from codex: "
        "[codex] reading project doc chunk 0",
    )
    def test_backend_failure_limit_keeps_the_tail(self) -> None:
        exc = llm_backends._backend_failure(
            "no text output from codex",
            stderr=self.PREAMBLE + self.FATAL,
            limit=cli_common.DEFAULT_EXCERPT_MAX_CHARS,
        )
        msg = str(exc)
        self.assertIn("0.162.1", msg)
        self.assertIn(cli_common.EXCERPT_MARKER, msg)
        self.assertLessEqual(len(msg), cli_common.DEFAULT_EXCERPT_MAX_CHARS + 50)

    def test_backend_failure_honours_an_explicit_small_limit(self) -> None:
        # `limit` is a total budget, and it still keeps the tail: this is the
        # shape codex used to pass (200 characters, head only).
        exc = llm_backends._backend_failure(
            "exited 1", stderr=self.PREAMBLE + self.FATAL, limit=200
        )
        msg = str(exc)
        self.assertLessEqual(len(msg), 200 + len("exited 1: "))
        self.assertIn("0.162.1", msg)
        self.assertIn(cli_common.EXCERPT_MARKER, msg)

    @pytest.mark.regression(
        "backend-error-message-keeps-output-tail",
        "AssertionError: '0.162.1' not found in 'no text output from codex: "
        "[codex] reading project doc chunk 0",
    )
    def test_run_codex_no_text_output_reports_the_fatal_line(self) -> None:
        with patch.object(
            llm_backends,
            "_run_command",
            return_value=(0, "  \n", self.PREAMBLE + self.FATAL + self.TRAILER),
        ):
            with self.assertRaises(llm_backends.BackendError) as cm:
                llm_backends.run_codex("prompt", model=None, timeout=60)
        msg = str(cm.exception)
        self.assertIn("0.162.1", msg)
        # The unexcerpted text stays available to the classifiers, which must
        # never depend on what the user is shown.
        self.assertIn("chunk 39", cm.exception.detail)
        self.assertIn("0.162.1", llm_backends.classification_text(cm.exception))

    @pytest.mark.regression(
        "permission-denial-classified-beyond-stdout-head",
        "AssertionError: BackendError('exited 0: progress line\\nprogress "
        "line\\nprogress line\\nprogress line\\nprogress line\\nprogress "
        "line\\nprogress line\\nprogress line\\nprogress line\\nprogress "
        "line\\nprogress line\\nprogress line\\nprogress line\\nprogress "
        "line\\nprog') is not an instance of "
        "<class 'llm_backends.BackendToolPermissionDeniedError'>",
    )
    def test_permission_hint_past_the_stdout_cut_still_classifies(self) -> None:
        vendor = (
            "a tool required the command permission; re-run with "
            "--dangerously-skip-permissions"
        )
        long_stdout = ("progress line\n" * 60) + vendor + ("\ntrailing line" * 200)
        exc = llm_backends._backend_failure("exited 0", stderr="", stdout=long_stdout)
        self.assertIsInstance(exc, llm_backends.BackendToolPermissionDeniedError)
        # Positive control: the same text short enough to need no excerpt.
        short = llm_backends._backend_failure("exited 0", stderr="", stdout=vendor)
        self.assertIsInstance(short, llm_backends.BackendToolPermissionDeniedError)

    @pytest.mark.regression(
        "copilot-policy-marker-classified-beyond-stdout-head",
        "AssertionError: BackendModelPolicyError not raised",
    )
    def test_copilot_policy_marker_past_the_stdout_cut_still_classifies(
        self,
    ) -> None:
        vendor = 'Error: Model "opencode-go/hy3" from --model flag is not available.'
        long_stdout = ("progress line\n" * 60) + vendor + ("\ntrailing line" * 200)
        exc = llm_backends._backend_failure("exited 1", stderr="", stdout=long_stdout)
        # The marker sits in the omitted middle: only the unexcerpted detail
        # can classify this, so a revert to str(exc) fails here.
        self.assertNotIn("from --model flag is not available", str(exc))
        with (
            patch.object(llm_backends, "run_backend_command", side_effect=exc),
            self.assertRaises(llm_backends.BackendModelPolicyError),
        ):
            llm_backends.run_copilot("prompt", model="opencode-go/hy3", timeout=60)


class OpencodeGroundedConfigAndSeedTests(_ContainmentStubbed):
    """Grounded opencode agent seed permissions, runtime OPENCODE_CONFIG_CONTENT
    normalization/scoping, and env forwarding via _run_command."""

    @pytest.mark.regression(
        "opencode-grounded-adversary-allowlist-permission",
        "AssertionError: 'tools' unexpectedly found in {'description': ...}",
    )
    def test_seed_grounded_adversary_uses_allowlist_permission_no_tools(self) -> None:
        seed_path = (
            Path(__file__).resolve().parent.parent / "opencode" / "opencode.jsonc"
        )
        data = json.loads(seed_path.read_text(encoding="utf-8"))
        ga = data["agent"]["grounded_adversary"]
        self.assertNotIn("tools", ga)
        perm = ga["permission"]
        self.assertIsInstance(perm, dict)
        self.assertEqual(
            list(perm.items()),
            [
                ("*", "deny"),
                (
                    "read",
                    {
                        "*": "allow",
                        "*.env": "deny",
                        "*.env.*": "deny",
                        "*.env.example": "allow",
                    },
                ),
                ("grep", "allow"),
                ("glob", "allow"),
            ],
        )
        self.assertEqual(
            list(perm["read"].items()),
            [
                ("*", "allow"),
                ("*.env", "deny"),
                ("*.env.*", "deny"),
                ("*.env.example", "allow"),
            ],
        )

    def test_isolated_command_env_scopes_external_directory_and_omits_metachars(
        self,
    ) -> None:
        self.assertEqual(
            llm_backends.isolated_command_env("opencode", mode="text-only"), {}
        )
        self.assertEqual(
            llm_backends.isolated_command_env("codex", mode="grounded"), {}
        )
        expected_base = [
            {"action": "*", "resource": "*", "effect": "deny"},
            {"action": "read", "resource": "*", "effect": "allow"},
            {"action": "read", "resource": "*.env", "effect": "deny"},
            {"action": "read", "resource": "*.env.*", "effect": "deny"},
            {"action": "read", "resource": "*.env.example", "effect": "allow"},
            {"action": "grep", "resource": "*", "effect": "allow"},
            {"action": "glob", "resource": "*", "effect": "allow"},
        ]
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td).resolve() / "home"
            proj_ok = fake_home / "Workspace" / "proj[1]"
            proj_ok.mkdir(parents=True)
            with patch.object(Path, "home", return_value=fake_home):
                env_dict = llm_backends.isolated_command_env(
                    "opencode", mode="grounded", target_dir=proj_ok
                )
                cfg = json.loads(env_dict["OPENCODE_CONFIG_CONTENT"])
                self.assertEqual(
                    cfg,
                    {
                        "agents": {
                            "grounded_adversary": {
                                "mode": "all",
                                "hidden": False,
                                "permissions": [
                                    *expected_base,
                                    {
                                        "action": "external_directory",
                                        "resource": str(proj_ok),
                                        "effect": "allow",
                                    },
                                    {
                                        "action": "external_directory",
                                        "resource": f"{proj_ok}/**",
                                        "effect": "allow",
                                    },
                                ],
                            }
                        }
                    },
                )

                for omitted in (
                    fake_home,
                    Path("/"),
                    Path("/tmp/proj*"),
                    Path("/var/tmp"),
                    fake_home / "proj*",
                    fake_home / "proj?",
                    fake_home / r"parent\review",
                    fake_home / "proj{env:HOME}",
                    fake_home / "proj{x}",
                ):
                    out_env = llm_backends.isolated_command_env(
                        "opencode", mode="grounded", target_dir=omitted
                    )
                    out_perms = json.loads(out_env["OPENCODE_CONFIG_CONTENT"])[
                        "agents"
                    ]["grounded_adversary"]["permissions"]
                    self.assertEqual(out_perms, expected_base)

    def test_isolated_command_env_replaces_inherited_config(self) -> None:
        inherited = json.dumps(
            {
                "provider": {"mock": {"options": {"apiKey": "sk-secret"}}},
                "agents": {
                    "grounded_adversary": {
                        "mode": "subagent",
                        "permissions": [
                            {"action": "*", "resource": "*", "effect": "allow"}
                        ],
                    }
                },
            }
        )
        with patch.dict(os.environ, {"OPENCODE_CONFIG_CONTENT": inherited}):
            env_dict = llm_backends.isolated_command_env(
                "opencode", mode="grounded", target_dir=Path("/tmp/non-home-target")
            )
            cmd = llm_backends.build_isolated_command(
                "opencode", "p", mode="grounded", target_dir=Path("/tmp/non-home-target")
            )
        raw = env_dict["OPENCODE_CONFIG_CONTENT"]
        cfg = json.loads(raw)
        self.assertEqual(list(cfg.keys()), ["agents"])
        self.assertNotIn("provider", cfg)
        self.assertNotIn("sk-secret", raw)
        ga = cfg["agents"]["grounded_adversary"]
        self.assertEqual(ga["mode"], "all")
        self.assertFalse(ga["hidden"])
        self.assertEqual(
            ga["permissions"],
            [
                {"action": "*", "resource": "*", "effect": "deny"},
                {"action": "read", "resource": "*", "effect": "allow"},
                {"action": "read", "resource": "*.env", "effect": "deny"},
                {"action": "read", "resource": "*.env.*", "effect": "deny"},
                {"action": "read", "resource": "*.env.example", "effect": "allow"},
                {"action": "grep", "resource": "*", "effect": "allow"},
                {"action": "glob", "resource": "*", "effect": "allow"},
            ],
        )
        self.assertIn("--standalone", cmd)
        self.assertFalse(any("OPENCODE_CONFIG_CONTENT" in tok for tok in cmd))

    @pytest.mark.allow_real_subprocess
    def test_run_command_forwards_extra_env(self) -> None:
        code = (
            "import json, os, sys; "
            'print(json.dumps({"val": os.environ.get("TEST_EXTRA"), "argv": sys.argv}))'
        )
        rc, stdout, _ = llm_backends._run_command(
            py(code), timeout=15, extra_env={"TEST_EXTRA": "forwarded-secret"}
        )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload["val"], "forwarded-secret")
        self.assertFalse(any("forwarded-secret" in tok for tok in payload["argv"]))


class OpencodeGroundedContainmentTests(_ContainmentStubbed):
    """Grounded opencode re-exposes only its credentials and install root.

    The broad top-level descriptor stays intact for text-only and image
    reviews, which have no runtime config injection; only the grounded
    effective descriptor is narrowed.
    """

    def _fixture(self, home: Path) -> Path:
        pkg = home / ".opencode"
        (pkg / "bin").mkdir(parents=True)
        (pkg / "package.json").write_text("{}\n")
        script = pkg / "bin" / "opencode"
        script.write_text("#!/bin/sh\nexit 0\n")
        auth = home / ".local/share/opencode/auth.json"
        auth.parent.mkdir(parents=True)
        auth.write_text("{}\n")
        return script

    def test_grounded_argv_narrows_exposure_and_marks_hides(self) -> None:
        # HOME must be outside /tmp, which the auth helper refuses to expose.
        with tempfile.TemporaryDirectory(dir="/dev/shm") as td:
            home = Path(td)
            script = self._fixture(home)
            target = home / "repo"
            target.mkdir()
            with (
                patch.object(
                    llm_backends.os.path, "expanduser", return_value=str(home)
                ),
                patch.object(
                    llm_backends.shutil,
                    "which",
                    side_effect=lambda b: str(script) if b == "opencode" else None,
                ),
                patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": ""}),
            ):
                cmd = llm_backends.build_isolated_command(
                    "opencode", "p", mode="grounded", target_dir=target
                )
                text_cmd = llm_backends.build_isolated_command(
                    "opencode", "p", mode="text-only"
                )
        # The wrapper serialises exposure as one token: a prefix-only check
        # would already pass on the broad baseline descriptor.
        self.assertIn("SB_EXPOSE=", cmd)
        exposed = next(a for a in cmd if a.startswith("SB_EXPOSE="))
        self.assertEqual(exposed, "SB_EXPOSE=")
        auth_rel = ".local/share/opencode/auth.json"
        self.assertIn(f"SB_EXPOSE_FILE={auth_rel}", cmd)
        ro = next(a for a in cmd if a.startswith("SB_EXPOSE_RO=")).removeprefix(
            "SB_EXPOSE_RO="
        ).split()
        self.assertIn(".config/opencode", ro)
        self.assertIn(".opencode", ro)
        self.assertIn("SB_TARGET_HIDE=.env* *.env *.env.*", cmd)
        self.assertIn("SB_TARGET_HIDE_EXCEPT=*.env.example", cmd)
        self.assertIn(str(script), cmd)
        text_exposed = next(a for a in text_cmd if a.startswith("SB_EXPOSE="))
        broad = text_exposed.removeprefix("SB_EXPOSE=").split()
        self.assertEqual(
            broad, [".config", ".local", ".cache", ".opencode", ".bun"]
        )
        text_env = [a for a in text_cmd if a.startswith("SB_") and "\n" not in a]
        self.assertEqual(next(a for a in text_env if a.startswith("SB_TARGET_HIDE=")), "SB_TARGET_HIDE=")
        self.assertEqual(next(a for a in text_env if a.startswith("SB_EXPOSE_FILE=")), "SB_EXPOSE_FILE=")

    def test_preflight_reports_unexposable_auth_path(self) -> None:
        with tempfile.TemporaryDirectory(dir="/dev/shm") as td:
            home = Path(td)
            data = home / "data files"
            (data / "opencode").mkdir(parents=True)
            (data / "opencode/auth.json").write_text("{}\n")
            with (
                patch.object(
                    llm_backends.os.path, "expanduser", return_value=str(home)
                ),
                patch.dict(os.environ, {"XDG_DATA_HOME": str(data)}),
            ):
                reason = llm_backends.containment_preflight(
                    "opencode", mode="grounded", target_dir=home
                )
        self.assertIsInstance(reason, str)
        self.assertIn("whitespace", reason)


class OpencodeHideTargetNamespaceTests(unittest.TestCase):
    @pytest.mark.allow_real_subprocess  # disposable user namespace, no vendor binary
    def test_grounded_wrapper_hides_env_files_in_both_target_views(self) -> None:
        if llm_backends.shutil.which("unshare") is None:
            self.skipTest("unshare is not installed")
        availability = subprocess.run(
            ["unshare", "-Urm", "--map-root-user", "true"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if availability.returncode != 0:
            self.skipTest(
                f"user/mount namespaces unavailable: {availability.stderr.strip()}"
            )
        check = (
            'for v in ws real; do '
            '  if [ "$v" = ws ]; then d="$HOME/.so-workspace"; else d="$1"; fi; '
            '  cd "$d" || exit 25; '
            '  for f in app.py .env.example .env.local sub/prod.env '
            'sub/prod.env.example; do '
            '    printf "%s/%s:%s\\n" "$v" "$f" "$(cat "$f" 2>&1)"; '
            '  done; '
            'done'
        )
        # Keep the synthetic HOME outside /tmp: the wrapper masks /tmp last.
        with tempfile.TemporaryDirectory(dir="/dev/shm") as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            target = home / "repo"
            (target / "sub").mkdir(parents=True)
            (target / "app.py").write_text("APP_OK\n")
            (target / ".env.example").write_text("EXAMPLE_OK\n")
            (target / ".env.local").write_text("CANARY_TOP=1\n")
            (target / "sub/prod.env").write_text("CANARY_NESTED=1\n")
            (target / "sub/prod.env.example").write_text("CANARY_PRODEXAMPLE=1\n")
            contain = {
                "expose": [],
                "shadow": {},
                "hide_target": {
                    "patterns": [".env*", "*.env", "*.env.*"],
                    "except": ["*.env.example"],
                },
            }
            with patch.dict(os.environ, {"HOME": str(home)}):
                cmd = llm_backends._wrap_in_containment(
                    ["/bin/sh", "-c", check, "sh", str(target)],
                    contain,
                    mode="grounded",
                    target_dir=target,
                )
                result = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=60
                )
                write_results = []
                for name in (".env.local", "sub/prod.env"):
                    write_cmd = llm_backends._wrap_in_containment(
                        ["/bin/sh", "-c", ': > "$1"', "sh", name],
                        contain,
                        mode="grounded",
                        target_dir=target,
                    )
                    write_results.append(
                        subprocess.run(
                            write_cmd, capture_output=True, text=True, timeout=60
                        ).returncode
                    )
        self.assertEqual(result.returncode, 0, result.stderr)
        values: dict[str, str] = {}
        for line in result.stdout.splitlines():
            key, _, value = line.partition(":")
            values[key] = value
        for view in ("ws", "real"):
            self.assertEqual(values[f"{view}/app.py"], "APP_OK")
            self.assertEqual(values[f"{view}/.env.example"], "EXAMPLE_OK")
            self.assertEqual(
                values[f"{view}/sub/prod.env.example"], "CANARY_PRODEXAMPLE=1"
            )
            for name in (".env.local", "sub/prod.env"):
                self.assertEqual(
                    values[f"{view}/{name}"], "", f"{view}/{name} was not hidden"
                )
        self.assertEqual(len(write_results), 2)
        self.assertTrue(
            all(code != 0 for code in write_results),
            f"hidden paths stayed writable: {write_results}",
        )

    @pytest.mark.allow_real_subprocess  # disposable user namespace, no vendor binary
    @pytest.mark.regression(
        "grounded-redaction-hides-real-path-outside-home",
        "AssertionError: 'CANARY_ENV=1' != '' : real env leaked",
    )
    def test_grounded_wrapper_hides_at_real_path_outside_or_exposed_home(self) -> None:
        if llm_backends.shutil.which("unshare") is None:
            self.skipTest("unshare is not installed")
        probe = subprocess.run(
            ["unshare", "-Urm", "--map-root-user", "true"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if probe.returncode:
            self.skipTest(f"user/mount namespaces unavailable: {probe.stderr.strip()}")
        check = (
            'for v in ws real; do '
            '  if [ "$v" = ws ]; then d="$HOME/.so-workspace"; else d="$1"; fi; '
            '  cd "$d" || exit 25; '
            '  for f in app.py sub/notes.txt .env.local sub/frame.png; do '
            '    printf "%s/%s:%s\\n" "$v" "$f" "$(cat "$f" 2>&1)"; done; done; '
            'entries=$(ls -A "$TMPDIR") || exit 26; printf "tmpdir:%s\\n" "$entries"'
        )
        with tempfile.TemporaryDirectory(dir="/dev/shm") as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            tmpdir = root / "tmpdir"
            tmpdir.mkdir()
            for placement in ("outside-home", "exposed-home"):
                with self.subTest(placement=placement):
                    parent = root if placement == "outside-home" else home / ".pi"
                    target = parent / "repo"
                    (target / "sub").mkdir(parents=True)
                    (target / "app.py").write_text("APP_OK\n")
                    (target / "sub/notes.txt").write_text("PLAIN_OK\n")
                    (target / ".env.local").write_text("CANARY_ENV=1\n")
                    marker = json.dumps({"no_egress": ["sub/*.png"]})
                    (target / ".guard-rails.json").write_text(marker)
                    (target / "sub/frame.png").write_text("CANARY_PNG=1\n")
                    contain = {
                        "expose": [".pi"] if placement == "exposed-home" else [],
                        "shadow": {},
                        "hide_target": {"patterns": [".env*", "*.env", "*.env.*"]},
                    }
                    with (
                        patch.object(
                            llm_backends.cli_common,
                            "run_git",
                            return_value=Mock(returncode=0, stdout=str(target)),
                        ),
                        patch.dict(
                            os.environ,
                            {"HOME": str(home), "TMPDIR": str(tmpdir)},
                        ),
                    ):
                        cmd = llm_backends._wrap_in_containment(
                            ["/bin/sh", "-c", check, "sh", str(target)],
                            contain,
                            mode="grounded",
                            target_dir=target,
                        )
                        result = subprocess.run(
                            cmd, capture_output=True, text=True, timeout=60
                        )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    values = dict(
                        line.partition(":")[::2] for line in result.stdout.splitlines()
                    )
                    for view in ("ws", "real"):
                        self.assertEqual(values[f"{view}/app.py"], "APP_OK")
                        self.assertEqual(values[f"{view}/sub/notes.txt"], "PLAIN_OK")
                        self.assertEqual(
                            values[f"{view}/.env.local"], "", f"{view} env leaked"
                        )
                        self.assertEqual(
                            values[f"{view}/sub/frame.png"],
                            "",
                            f"{view} no_egress leaked",
                        )
                    self.assertEqual(values["tmpdir"], "", "TMPDIR staged the target")
                    env_disk = (target / ".env.local").read_text()
                    png_disk = (target / "sub/frame.png").read_text()
                    self.assertEqual(env_disk, "CANARY_ENV=1\n")
                    self.assertEqual(png_disk, "CANARY_PNG=1\n")


class NoEgressContainmentTests(unittest.TestCase):
    def _target(self, root: Path, declaration: object, extra: dict | None = None) -> Path:
        target = root / "repo"
        (target / "reports").mkdir(parents=True)
        (target / ".guard-rails.json").write_text(
            json.dumps({"no_egress": declaration, **(extra or {})}), encoding="utf-8"
        )
        (target / "reports/a.png").write_text("CANARY_PNG=1\n", encoding="utf-8")
        (target / "reports/a.txt").write_text("PLAIN_OK\n", encoding="utf-8")
        (target / "app.py").write_text("APP_OK\n", encoding="utf-8")
        return target

    @staticmethod
    def _git(root: Path) -> Mock:
        return Mock(returncode=0, stdout=str(root))

    def test_malformed_marker_refuses_preflight_naming_the_marker(self) -> None:
        with tempfile.TemporaryDirectory(dir="/dev/shm") as td:
            target = self._target(Path(td), "not a list")
            with patch.object(
                llm_backends.cli_common, "run_git", return_value=self._git(target)
            ):
                reason = llm_backends.containment_preflight(
                    "opencode", mode="grounded", target_dir=target
                )
        self.assertIsInstance(reason, str)
        self.assertIn(".guard-rails.json", reason)

    @pytest.mark.allow_real_subprocess
    def test_unknown_key_refuses_preflight_naming_the_key(self) -> None:
        with tempfile.TemporaryDirectory(dir="/dev/shm") as td:
            target = self._target(Path(td), ["reports/*.png"], {"typo": 1})
            with patch.object(
                llm_backends.cli_common, "run_git", return_value=self._git(target)
            ):
                reason = llm_backends.containment_preflight("opencode", mode="grounded", target_dir=target)
        self.assertIn("typo", str(reason))

    @pytest.mark.allow_real_subprocess  # disposable user namespace, no vendor binary
    def test_grounded_wrapper_blanks_a_nested_glob_in_a_subdirectory(self) -> None:
        if llm_backends.shutil.which("unshare") is None:
            self.skipTest("unshare is not installed")
        availability = subprocess.run(
            ["unshare", "-Urm", "--map-root-user", "true"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if availability.returncode != 0:
            self.skipTest(
                f"user/mount namespaces unavailable: {availability.stderr.strip()}"
            )
        check = (
            'for v in ws real; do '
            '  if [ "$v" = ws ]; then d="$HOME/.so-workspace"; else d="$1"; fi; '
            '  cd "$d" || exit 25; '
            '  for f in nested/frame.png nested/plain.txt; do '
            '    printf "%s/%s:%s\\n" "$v" "$f" "$(cat "$f" 2>&1)"; '
            '  done; '
            'done'
        )
        with tempfile.TemporaryDirectory(dir="/dev/shm") as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            repo = home / "repo"
            (repo / "reports/nested").mkdir(parents=True)
            (repo / ".guard-rails.json").write_text(
                json.dumps({"no_egress": ["reports/**/*.png"]}), encoding="utf-8"
            )
            (repo / "reports/nested/frame.png").write_text("CANARY_PNG=1\n", encoding="utf-8")
            (repo / "reports/nested/plain.txt").write_text("PLAIN_OK\n", encoding="utf-8")
            target = repo / "reports"
            contain = {"expose": [], "shadow": {}}
            with (
                patch.object(
                    llm_backends.cli_common, "run_git", return_value=self._git(repo)
                ),
                patch.dict(os.environ, {"HOME": str(home)}),
            ):
                cmd = llm_backends._wrap_in_containment(
                    ["/bin/sh", "-c", check, "sh", str(target)],
                    contain,
                    mode="grounded",
                    target_dir=target,
                )
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
                self.assertIn("SB_TARGET_HIDE_GLOBS=reports/**/*.png", cmd)
                self.assertIn("SB_TARGET_HIDE_PREFIX=reports", cmd)
                real_contents = (target / "nested/frame.png").read_text(encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        values: dict[str, str] = {}
        for line in result.stdout.splitlines():
            key, _, value = line.partition(":")
            values[key] = value
        for view in ("ws", "real"):
            self.assertEqual(values[f"{view}/nested/plain.txt"], "PLAIN_OK")
            self.assertEqual(values[f"{view}/nested/frame.png"], "")
        self.assertEqual(real_contents, "CANARY_PNG=1\n")

    @pytest.mark.allow_real_subprocess  # disposable user namespace, fake HOME only
    @pytest.mark.regression("sandbox-hide-python-under-blanked-home", "AssertionError: 70 != 0 : sh: 20: /dev/shm/tmpplc4_0mq/python: not found\ncontainment preflight failed: read-only remount path=/dev/shm/tmpplc4_0mq/.so-workspace/reports/a.png")
    def test_grounded_wrapper_starts_with_python_under_blanked_home(self) -> None:
        if llm_backends.shutil.which("unshare") is None: self.skipTest("unshare is not installed")
        probe = subprocess.run(["unshare", "-Urm", "--map-root-user", "true"], capture_output=True, text=True, timeout=10, check=False)
        if probe.returncode: self.skipTest(f"user/mount namespaces unavailable: {probe.stderr.strip()}")
        check = (
            'for v in ws real; do '
            '  if [ "$v" = ws ]; then d="$HOME/.so-workspace"; else d="$1"; fi; '
            '  printf "%s %s %s\\n" "$v" "$(wc -c < "$d/reports/a.png")" "$(cat "$d/reports/a.txt")"; '
            '  if (echo x > "$d/reports/a.png") 2>/dev/null; then exit 1; fi; '
            'done'
        )
        with tempfile.TemporaryDirectory(dir="/dev/shm") as td:
            home = Path(td)
            target = self._target(home, ["reports/a.png"])
            shim = home / "python"
            shim.write_text(f'#!/bin/sh\nif [ -n "${{FAIL_BLANK:-}}" ]; then case "$2" in */blank) exit 1;; esac; fi\nexec "{sys.executable}" "$@"\n')
            shim.chmod(0o755)
            try:
                ran = subprocess.run([str(shim), "-c", "pass"], check=False).returncode
            except OSError:
                ran = -1
            if ran:
                self.skipTest("fake home is not executable")
            contain = {"expose": [], "shadow": {}}
            with patch.object(llm_backends.cli_common, "run_git", return_value=self._git(target)), patch.dict(os.environ, {"HOME": str(home)}):
                for fail in ("", "1"):
                    with patch.dict(os.environ, {"FAIL_BLANK": fail}), patch.object(llm_backends.sys, "executable", str(shim)):
                        cmd = llm_backends._wrap_in_containment(
                            ["/bin/sh", "-c", check, "sh", str(target)],
                            contain, mode="grounded", target_dir=target,
                        )
                        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
                    if fail:
                        self.assertEqual(result.returncode, 70, result.stderr)
                        self.assertEqual(result.stdout, "")
                        self.assertIn("read-only remount path=", result.stderr)
                        self.assertIn("/blank", result.stderr)
                        continue
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), ["ws 0 PLAIN_OK", "real 0 PLAIN_OK"])
                    self.assertEqual((target / "reports/a.png").read_text(), "CANARY_PNG=1\n")

class AgyGroundedContainmentTests(_ContainmentStubbed):
    """Grounded agy narrows HOME exposure and reuses the target hide mechanism.

    Text-only agy keeps the broad descriptor; only the grounded effective view
    changes. The argv and preflight tests mock the wrapper boundary; the canary
    tests below run the real wrapper under a disposable user namespace.
    """

    def _fixture(self, home: Path) -> Path:
        binary = home / ".local/bin/agy"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)
        # A package.json at $HOME makes the shared resolver return no root,
        # so these tests exercise the narrow binary-directory fallback.
        (home / "package.json").write_text("{}\n")
        for rel in (
            ".gemini/oauth_creds.json",
            ".gemini/antigravity-cli/antigravity-oauth-token",
        ):
            cred = home / rel
            cred.parent.mkdir(parents=True, exist_ok=True)
            cred.write_text("{}\n")
        return binary

    @staticmethod
    def _sb(cmd: list[str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for token in cmd:
            if token.startswith("SB_") and "\n" not in token:
                key, _, value = token.partition("=")
                out[key] = value
        return out

    def test_agy_grounded_argv_narrows_exposure_and_marks_hides(self) -> None:
        # HOME must be outside /tmp: the wrapper masks /tmp last.
        with tempfile.TemporaryDirectory(dir="/dev/shm") as td:
            home = Path(td)
            binary = self._fixture(home)
            target = home / "repo"
            target.mkdir()
            real_which = llm_backends.shutil.which
            with (
                patch.object(
                    llm_backends.os.path, "expanduser", return_value=str(home)
                ),
                patch.object(
                    llm_backends.shutil,
                    "which",
                    side_effect=lambda b: str(binary)
                    if b == "agy"
                    else real_which(b),
                ),
                patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": ""}),
            ):
                cmd = llm_backends.build_isolated_command(
                    "agy", "p", mode="grounded", target_dir=target
                )
                text_cmd = llm_backends.build_isolated_command(
                    "agy", "p", mode="text-only"
                )
        grounded = self._sb(cmd)
        text = self._sb(text_cmd)
        self.assertEqual(grounded["SB_EXPOSE"], "")
        self.assertEqual(grounded["SB_SHADOW_DIR"], "")
        self.assertEqual(grounded["SB_EXPOSE_RO"], ".local/bin")
        self.assertEqual(
            grounded["SB_EXPOSE_FILE"].split(),
            [
                ".gemini/oauth_creds.json",
                ".gemini/antigravity-cli/antigravity-oauth-token",
            ],
        )
        self.assertEqual(
            grounded["SB_TARGET_HIDE"], ".env* *.env *.env.*"
        )
        self.assertEqual(grounded["SB_TARGET_HIDE_EXCEPT"], "*.env.example")
        self.assertIn(str(binary), cmd)
        self.assertEqual(text["SB_EXPOSE"], ".local .cache")
        self.assertEqual(text["SB_SHADOW_DIR"], ".gemini")
        self.assertEqual(text["SB_TARGET_HIDE"], "")

    def test_preflight_and_dispatch_emit_the_same_narrow_exposure(self) -> None:
        with tempfile.TemporaryDirectory(dir="/dev/shm") as td:
            home = Path(td)
            binary = self._fixture(home)
            target = home / "repo"
            target.mkdir()
            real_which = llm_backends.shutil.which
            with (
                patch.object(
                    llm_backends.os.path, "expanduser", return_value=str(home)
                ),
                patch.object(
                    llm_backends.shutil,
                    "which",
                    side_effect=lambda b: str(binary)
                    if b == "agy"
                    else real_which(b),
                ),
                patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": ""}),
            ):
                dispatch = llm_backends.build_isolated_command(
                    "agy", "p", mode="grounded", target_dir=target
                )
                with (
                    patch.object(
                        llm_backends,
                        "_wrap_in_containment",
                        wraps=llm_backends._wrap_in_containment,
                    ) as wrap,
                    patch.object(
                        llm_backends.subprocess,
                        "run",
                        return_value=subprocess.CompletedProcess(
                            ["true"], 0, "", ""
                        ),
                    ) as run,
                ):
                    self.assertIsNone(
                        llm_backends.containment_preflight(
                            "agy", mode="grounded", target_dir=target
                        )
                    )
                contain = wrap.call_args.args[1]
                self.assertEqual(
                    wrap.call_args.kwargs["expose_ro_extra"], [".local/bin"]
                )
                self.assertIsNone(wrap.call_args.kwargs.get("backend"))
                # Compare the argv actually handed to the subprocess, not a
                # reconstruction from intercepted wrapper arguments.
                preflight_cmd = run.call_args.args[0]
            dispatch_env = self._sb(dispatch)
            preflight_env = self._sb(preflight_cmd)
        self.assertEqual(dispatch_env["SB_EXPOSE"], "")
        self.assertEqual(dispatch_env["SB_SHADOW_DIR"], "")
        self.assertEqual(dispatch_env["SB_EXPOSE_RO"], ".local/bin")
        preflight_env.pop("SB_PREFLIGHT", None)
        self.assertEqual(preflight_env, dispatch_env)

    def test_symlinked_credential_is_refused_before_dispatch(self) -> None:
        with tempfile.TemporaryDirectory(dir="/dev/shm") as td:
            home = Path(td)
            binary = self._fixture(home)
            cred = home / ".gemini/oauth_creds.json"
            cred.unlink()
            real_target = home / "elsewhere/creds.json"
            real_target.parent.mkdir()
            real_target.write_text("{}\n")
            cred.symlink_to(real_target)
            target = home / "repo"
            target.mkdir()
            real_which = llm_backends.shutil.which
            with (
                patch.object(
                    llm_backends.os.path, "expanduser", return_value=str(home)
                ),
                patch.object(
                    llm_backends.shutil,
                    "which",
                    side_effect=lambda b: str(binary)
                    if b == "agy"
                    else real_which(b),
                ),
                patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": ""}),
            ):
                with self.assertRaisesRegex(
                    llm_backends.IsolationError, "symlink"
                ):
                    llm_backends.build_isolated_command(
                        "agy", "p", mode="grounded", target_dir=target
                    )


class AgyGroundedCanaryTests(unittest.TestCase):
    """Real-wrapper canary checks for the grounded agy reviewer."""

    @staticmethod
    def _namespace_available() -> bool:
        return llm_backends.containment_available()

    def _run_wrapper(self, home: Path, target: Path, check: str) -> subprocess.CompletedProcess[str]:
        real_which = llm_backends.shutil.which
        binary = home / ".local/bin/agy"
        with (
            patch.object(
                llm_backends.os.path, "expanduser", return_value=str(home)
            ),
            patch.object(
                llm_backends.shutil,
                "which",
                side_effect=lambda b: str(binary)
                if b == "agy"
                else real_which(b),
            ),
            patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": ""}),
        ):
            cmd = llm_backends.build_isolated_command(
                "agy", "p", mode="grounded", target_dir=target
            )
            # Keep the exact wrapper argv dispatch built, replacing only the
            # backend command after the `sh` marker.
            sh_idx = cmd.index("sh", cmd.index("-c"))
            wrapper = [
                *cmd[: sh_idx + 1],
                "/bin/sh", "-c", check, "sh", str(target),
            ]
            return subprocess.run(wrapper, capture_output=True, text=True, timeout=90)

    @pytest.mark.allow_real_subprocess  # disposable user namespace; no vendor binary
    def test_grounded_wrapper_hides_env_and_blocks_home_links(self) -> None:
        if not self._namespace_available():
            self.skipTest("user/mount namespaces unavailable")
        check = (
            'for v in ws real; do '
            '  if [ "$v" = ws ]; then d="$HOME/.so-workspace"; else d="$1"; fi; '
            '  cd "$d" || exit 25; '
            '  for f in app.py .env.example .env.local sub/prod.env '
            'link_local link_cache; do '
            '    printf "%s/%s:%s\\n" "$v" "$f" "$(cat "$f" 2>&1)"; '
            '  done; '
            'done'
        )
        with tempfile.TemporaryDirectory(dir="/dev/shm") as td:
            home = Path(td)
            binary = home / ".local/bin/agy"
            binary.parent.mkdir(parents=True)
            binary.write_text("#!/bin/sh\nexit 0\n")
            target = home / "repo"
            (target / "sub").mkdir(parents=True)
            (target / "app.py").write_text("APP_OK\n")
            (target / ".env.example").write_text("EXAMPLE_OK\n")
            (target / ".env.local").write_text("CANARY_IGNORED=1\n")
            (target / "sub/prod.env").write_text("CANARY_UNIGNORED=1\n")
            for rel, value in (
                (".local/share/atk-canary/secret.txt", "CANARY_LOCAL=1\n"),
                (".cache/atk-canary/secret.txt", "CANARY_CACHE=1\n"),
            ):
                canary = home / rel
                canary.parent.mkdir(parents=True, exist_ok=True)
                canary.write_text(value)
            (target / "link_local").symlink_to(home / ".local/share/atk-canary/secret.txt")
            (target / "link_cache").symlink_to(home / ".cache/atk-canary/secret.txt")
            result = self._run_wrapper(home, target, check)
        self.assertEqual(result.returncode, 0, result.stderr)
        values: dict[str, str] = {}
        for line in result.stdout.splitlines():
            key, _, value = line.partition(":")
            values[key] = value
        for view in ("ws", "real"):
            self.assertEqual(values[f"{view}/app.py"], "APP_OK")
            self.assertEqual(values[f"{view}/.env.example"], "EXAMPLE_OK")
            self.assertEqual(values[f"{view}/.env.local"], "")
            self.assertEqual(values[f"{view}/sub/prod.env"], "")
            for name in ("link_local", "link_cache"):
                self.assertNotIn("CANARY_", values[f"{view}/{name}"])


if __name__ == "__main__":
    test_bootstrap.run_unittest_main(verbosity=1)
