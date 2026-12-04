#!/usr/bin/env python3
"""Tests proving direct python3 test_X.py entrypoints are sandboxed."""

import ast
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

import pytest

import test_bootstrap

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.allow_real_subprocess
def test_direct_run_redirects_home(tmp_path):
    driver = tmp_path / "driver_home.py"
    driver.write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(REPO_ROOT / 'agent-scripts')!r})\n"
        "import test_bootstrap\n"
        "assert Path.home() != test_bootstrap.REAL_HOME\n"
        "assert os.environ['HOME'] != str(test_bootstrap.REAL_HOME)\n"
    )
    env = os.environ.copy()
    env["HOME"] = str(test_bootstrap.REAL_HOME)
    result = subprocess.run(
        [sys.executable, str(driver)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"stdout: {result.stdout}, stderr: {result.stderr}"


@pytest.mark.allow_real_subprocess
def test_direct_run_path_guard_blocks_real_home_write(tmp_path):
    driver = tmp_path / "driver_write.py"
    probe_target = (
        test_bootstrap.REAL_HOME / ".claude" / f"sandbox-probe-{os.getpid()}.txt"
    )
    driver.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(REPO_ROOT / 'agent-scripts')!r})\n"
        "import test_bootstrap\n"
        "test_bootstrap.activate(subprocess=False, paths=True)\n"
        f"open({str(probe_target)!r}, 'w').close()\n"
    )
    env = os.environ.copy()
    env["HOME"] = str(test_bootstrap.REAL_HOME)
    result = subprocess.run(
        [sys.executable, str(driver)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "allow_production_paths" in result.stderr
    assert not probe_target.exists()


@pytest.mark.allow_real_subprocess
def test_direct_run_sample_entrypoints():
    # 1. Pytest-free entrypoint: test_analyze_sessions.py
    target1 = REPO_ROOT / "test" / "test_analyze_sessions.py"
    result1 = subprocess.run(
        [sys.executable, str(target1)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result1.returncode == 0, f"target1 failed: {result1.stderr}"

    # 2. Heavy real entrypoint: test_dev_status.py, one store-touching
    #    test selected through unittest's argv passthrough -- proves the same
    #    bootstrap/sandbox path without re-running the whole file serially.
    target2 = REPO_ROOT / "test" / "test_dev_status.py"
    result2 = subprocess.run(
        [
            sys.executable,
            str(target2),
            "BacklogTestCase.test_backlog_lock_reentrant_same_thread_does_not_deadlock",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result2.returncode == 0, f"target2 failed: {result2.stderr}"
    assert "Ran 1 test" in result2.stderr, (
        f"selection did not run exactly one test: {result2.stderr}"
    )


NEW_GUARDED_APIS = [
    "pathlib.Path.touch",
    "pathlib.Path.chmod",
    "pathlib.Path.symlink_to",
    "pathlib.Path.hardlink_to",
    "os.link",
    "os.symlink",
    "os.chmod",
    "os.utime",
    "os.truncate",
    "shutil.move",
    "shutil.copy",
    "shutil.copyfile",
    "shutil.copytree",
]


@pytest.mark.regression(
    "sandbox-guards-new-mutation-apis",
    "Failed: DID NOT RAISE RuntimeError",
)
@pytest.mark.parametrize("api_name", NEW_GUARDED_APIS)
def test_newly_covered_mutation_apis_raise_guard_error(tmp_path, api_name):
    fake_home = tmp_path / "fake_home"
    fake_claude = fake_home / ".claude"
    fake_claude.mkdir(parents=True)

    orig_subdirs = list(test_bootstrap.GUARDED_HOME_SUBDIRS)
    test_bootstrap.GUARDED_HOME_SUBDIRS[:] = [fake_claude]
    try:
        with test_bootstrap.guards(paths=True):
            spec = test_bootstrap.GUARDED_MUTATION_APIS[api_name]
            with pytest.raises(RuntimeError, match="allow_production_paths"):
                spec.probe(fake_home)
    finally:
        test_bootstrap.GUARDED_HOME_SUBDIRS[:] = orig_subdirs


def test_guarded_mutation_apis_probe_delegation_when_inactive(tmp_path):
    fake_home = tmp_path / "fake_home"
    fake_claude = fake_home / ".claude"
    fake_claude.mkdir(parents=True)

    # Setup files/directories so probes don't crash when underlying function is called
    (fake_claude / "probe.txt").write_text("probe")
    (fake_claude / "a.txt").write_text("a")
    (fake_claude / "empty").mkdir()
    (fake_claude / "tree").mkdir()

    orig_subdirs = list(test_bootstrap.GUARDED_HOME_SUBDIRS)
    test_bootstrap.GUARDED_HOME_SUBDIRS[:] = [fake_claude]
    try:
        with test_bootstrap.guards(paths=False):
            for name, spec in test_bootstrap.GUARDED_MUTATION_APIS.items():
                # Clean up between probes
                (fake_claude / "probe.txt").touch()
                (fake_claude / "a.txt").touch()
                (fake_claude / "link").unlink(missing_ok=True)
                (fake_claude / "link.txt").unlink(missing_ok=True)
                (fake_claude / "b.txt").unlink(missing_ok=True)
                shutil.rmtree(fake_claude / "tree2", ignore_errors=True)
                if not (fake_claude / "empty").exists():
                    (fake_claude / "empty").mkdir()
                if not (fake_claude / "tree").exists():
                    (fake_claude / "tree").mkdir()

                try:
                    spec.probe(fake_home)
                except RuntimeError as e:
                    if "allow_production_paths" in str(e):
                        pytest.fail(
                            f"API {name} raised guard RuntimeError under paths=False"
                        )
                except Exception:
                    # Non-guard exceptions (e.g. underlying OS errors if unsupported) are fine
                    pass
    finally:
        test_bootstrap.GUARDED_HOME_SUBDIRS[:] = orig_subdirs


def test_toolkit_home_is_in_the_guarded_set():
    assert (
        test_bootstrap.REAL_HOME / ".agent-toolkit"
        in test_bootstrap.GUARDED_HOME_SUBDIRS
    )


@pytest.mark.regression(
    "sandbox-guard-blocks-toolkit-home-write",
    "Failed: DID NOT RAISE RuntimeError",
)
def test_toolkit_home_write_blocked_by_resolution():
    # A fake guarded root, never the real one, so a red run cannot touch
    # real state. The fake root's name carries no marker-substring, and the
    # probe path avoids any marker-shaped component, so the block can only
    # come from resolution landing inside the guarded root itself.
    root = Path(tempfile.mkdtemp(prefix="guard-probe-"))
    fake_toolkit = root / ".agent-toolkit"
    fake_toolkit.mkdir()
    target = fake_toolkit / "probe.txt"
    assert not any(m in str(target) for m in (".claude", ".config", ".local/state")), (
        target
    )

    orig_subdirs = list(test_bootstrap.GUARDED_HOME_SUBDIRS)
    test_bootstrap.GUARDED_HOME_SUBDIRS[:] = [fake_toolkit.resolve()]
    try:
        with test_bootstrap.guards(paths=True):
            with pytest.raises(RuntimeError, match="allow_production_paths"):
                target.write_text("should never land on disk")
        assert not target.exists()
    finally:
        test_bootstrap.GUARDED_HOME_SUBDIRS[:] = orig_subdirs
        shutil.rmtree(root, ignore_errors=True)


# --- Path-resolution gap probes (fake guarded roots, never the real one) ---
# Every fake guarded root below is rooted at a name with no marker substring
# (".claude", ".config", ".local/state"), and every probe path avoids
# marker-shaped components: a denial can only come from the guard resolving
# the argument into the guarded root, not from a raw-string marker.


def _swap_guarded_root(guarded: Path) -> list[Path]:
    orig = list(test_bootstrap.GUARDED_HOME_SUBDIRS)
    test_bootstrap.GUARDED_HOME_SUBDIRS[:] = [guarded.resolve()]
    return orig


@pytest.mark.regression(
    "sandbox-guard-blocks-relative-into-guarded-root",
    "Failed: DID NOT RAISE RuntimeError",
)
@pytest.mark.parametrize("encode", [lambda s: s, os.fsencode], ids=["str", "bytes"])
def test_relative_path_into_guarded_root_denied(
    tmp_path, monkeypatch, encode: Callable[[str], object]
):
    guarded = tmp_path / "guarded"
    guarded.mkdir()
    monkeypatch.chdir(guarded)

    orig = _swap_guarded_root(guarded)
    try:
        with test_bootstrap.guards(paths=True):
            with pytest.raises(RuntimeError, match="allow_production_paths"):
                open(encode("probe.txt"), "w")
        assert not (guarded / "probe.txt").exists()
    finally:
        test_bootstrap.GUARDED_HOME_SUBDIRS[:] = orig


@pytest.mark.regression(
    "sandbox-guard-blocks-dotdot-into-guarded-root",
    "Failed: DID NOT RAISE RuntimeError",
)
def test_dotdot_relative_path_into_guarded_root_denied(tmp_path, monkeypatch):
    guarded = tmp_path / "guarded"
    (guarded / "sub").mkdir(parents=True)
    monkeypatch.chdir(guarded / "sub")

    orig = _swap_guarded_root(guarded)
    try:
        with test_bootstrap.guards(paths=True):
            with pytest.raises(RuntimeError, match="allow_production_paths"):
                open("a/../probe.txt", "w")
        assert not (guarded / "probe.txt").exists()
    finally:
        test_bootstrap.GUARDED_HOME_SUBDIRS[:] = orig


@pytest.mark.regression(
    "sandbox-guard-blocks-symlink-alias-into-guarded-root",
    "Failed: DID NOT RAISE RuntimeError",
)
def test_symlink_alias_into_guarded_root_denied(tmp_path):
    guarded = tmp_path / "guarded"
    guarded.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(guarded)

    orig = _swap_guarded_root(guarded)
    try:
        with test_bootstrap.guards(paths=True):
            with pytest.raises(RuntimeError, match="allow_production_paths"):
                open(str(alias / "probe.txt"), "w")
        assert not (guarded / "probe.txt").exists()
    finally:
        test_bootstrap.GUARDED_HOME_SUBDIRS[:] = orig


_FD_LINK_BASE = (
    "/proc/self/fd"
    if os.path.isdir("/proc/self/fd")
    else ("/dev/fd" if os.path.isdir("/dev/fd") else None)
)


@pytest.mark.skipif(
    _FD_LINK_BASE is None, reason="no platform fd link to resolve a dir_fd through"
)
@pytest.mark.regression(
    "sandbox-guard-blocks-dir-fd-into-guarded-root",
    "Failed: DID NOT RAISE RuntimeError",
)
def test_dir_fd_write_into_guarded_root_denied(tmp_path):
    guarded = tmp_path / "guarded"
    guarded.mkdir()
    fd = os.open(guarded, os.O_RDONLY)
    try:
        orig = _swap_guarded_root(guarded)
        try:
            with test_bootstrap.guards(paths=True):
                with pytest.raises(RuntimeError, match="allow_production_paths"):
                    os.open("probe.txt", os.O_WRONLY | os.O_CREAT, dir_fd=fd)
            assert not (guarded / "probe.txt").exists()
        finally:
            test_bootstrap.GUARDED_HOME_SUBDIRS[:] = orig
    finally:
        os.close(fd)


def _keyword_probe(guarded: Path, qualname: str) -> None:
    """Invoke one generic-wrapper API with its path args by keyword.

    Source files the underlying call needs are pre-created inside the fake
    guarded root so a red run exercises the real call (and lands in tmp,
    never real state).
    """
    (guarded / "probe.txt").write_text("probe")
    (guarded / "a.txt").write_text("a")
    (guarded / "empty").mkdir()
    (guarded / "tree").mkdir()
    probes = {
        "os.remove": lambda: os.remove(path=str(guarded / "probe.txt")),
        "os.unlink": lambda: os.unlink(path=str(guarded / "probe.txt")),
        "os.rmdir": lambda: os.rmdir(path=str(guarded / "empty")),
        "os.mkdir": lambda: os.mkdir(path=str(guarded / "sub")),
        "os.makedirs": lambda: os.makedirs(name=str(guarded / "deep")),
        "os.rename": lambda: os.rename(
            src=str(guarded / "a.txt"), dst=str(guarded / "b.txt")
        ),
        "os.replace": lambda: os.replace(
            src=str(guarded / "a.txt"), dst=str(guarded / "b2.txt")
        ),
        "os.link": lambda: os.link(
            src=str(guarded / "probe.txt"), dst=str(guarded / "link.txt")
        ),
        "os.symlink": lambda: os.symlink(
            src=str(guarded / "probe.txt"), dst=str(guarded / "sym.txt")
        ),
        "os.chmod": lambda: os.chmod(path=str(guarded / "probe.txt"), mode=0o600),
        "os.utime": lambda: os.utime(path=str(guarded / "probe.txt")),
        "os.truncate": lambda: os.truncate(path=str(guarded / "probe.txt"), length=0),
        "shutil.rmtree": lambda: shutil.rmtree(path=str(guarded / "tree")),
        "shutil.move": lambda: shutil.move(
            src=str(guarded / "a.txt"), dst=str(guarded / "mv.txt")
        ),
        "shutil.copy": lambda: shutil.copy(
            src=str(guarded / "a.txt"), dst=str(guarded / "cp.txt")
        ),
        "shutil.copyfile": lambda: shutil.copyfile(
            src=str(guarded / "a.txt"), dst=str(guarded / "cf.txt")
        ),
        "shutil.copytree": lambda: shutil.copytree(
            src=str(guarded / "tree"), dst=str(guarded / "tree2")
        ),
    }
    probes[qualname]()


_KEYWORD_APIS = tuple(
    name
    for name in test_bootstrap.GUARDED_MUTATION_APIS
    if name
    in {
        "os.remove",
        "os.unlink",
        "os.rmdir",
        "os.mkdir",
        "os.makedirs",
        "os.rename",
        "os.replace",
        "os.link",
        "os.symlink",
        "os.chmod",
        "os.utime",
        "os.truncate",
        "shutil.rmtree",
        "shutil.move",
        "shutil.copy",
        "shutil.copyfile",
        "shutil.copytree",
    }
)


@pytest.mark.regression(
    "sandbox-guard-blocks-keyword-path-args",
    "Failed: DID NOT RAISE RuntimeError",
)
@pytest.mark.parametrize("api_name", _KEYWORD_APIS)
def test_keyword_path_args_denied(tmp_path, api_name):
    guarded = tmp_path / "guarded"
    guarded.mkdir()

    orig = _swap_guarded_root(guarded)
    try:
        with test_bootstrap.guards(paths=True):
            with pytest.raises(RuntimeError, match="allow_production_paths"):
                _keyword_probe(guarded, api_name)
    finally:
        test_bootstrap.GUARDED_HOME_SUBDIRS[:] = orig


@pytest.mark.regression(
    "sandbox-guard-blocks-keyword-target-args",
    "Failed: DID NOT RAISE RuntimeError",
)
@pytest.mark.parametrize(
    "api_name",
    [
        "pathlib.Path.rename",
        "pathlib.Path.replace",
        "pathlib.Path.symlink_to",
        "pathlib.Path.hardlink_to",
    ],
)
def test_path_keyword_target_args_denied(tmp_path, api_name):
    guarded = tmp_path / "guarded"
    guarded.mkdir()
    (guarded / "probe.txt").write_text("probe")
    self_path = tmp_path / "outside.txt"
    self_path.write_text("self")
    spec = test_bootstrap.GUARDED_MUTATION_APIS[api_name]
    target = guarded / "target.txt"

    orig = _swap_guarded_root(guarded)
    try:
        with test_bootstrap.guards(paths=True):
            with pytest.raises(RuntimeError, match="allow_production_paths"):
                getattr(self_path, spec.qualname.split(".")[-1])(target=target)
    finally:
        test_bootstrap.GUARDED_HOME_SUBDIRS[:] = orig


# Former agent-scripts unittest-style suites (moved in commit 5cdf77c). They
# must stay runnable on a machine that has never run `uv sync` -- no pytest in
# site-packages. Each resolves `pytest` through `test/pytest_shim` (a marker-only
# shim) instead of a bare `import pytest`, or does not import pytest at all.
# This is the dependency-free contract documented in test/AGENTS.md.
#
# CONTRACT_TEST_FILES: every former agent-scripts test file that MUST import
# (and thus run directly) without pytest installed. If any of these later gains
# a hard top-level `import pytest`, this test fails.
#
# KNOWN_EXCEPTIONS: contract files that genuinely require pytest at import time
# (a real pytest API beyond markers). They are expected to FAIL the no-pytest
# import. If one starts importing cleanly, its exception has disappeared and the
# test fails -- so the exception list cannot go silently stale.
CONTRACT_TEST_FILES = [
    "test_analyze_sessions.py",
    "test_backlog_claim_lookup.py",
    "test_bundle_drift_check.py",
    "test_cli_common.py",
    "test_dev_status.py",
    "test_dev_status_mutation.py",
    "test_dev_status_read.py",
    "test_gen_interfaces.py",
    "test_gen_adversarial_review.py",
    "test_gen_shell_completion.py",
    "test_gen_skills.py",
    "test_grill.py",
    "test_guard_rails.py",
    "test_guard_rails_report.py",
    "test_harness_discovery_check.py",
    "test_harness_feature_coverage.py",
    "test_harness_spec.py",
    "test_herdr_queue_runner.py",
    "test_hooks_config.py",
    "test_link_drift_check.py",
    "test_link_inspect.py",
    "test_llm_backends.py",
    "test_notify.py",
    "test_outlook_calendar.py",
    "test_outlook_email.py",
    "test_guidance_audit.py",
    "test_adversarial_review.py",
    "test_sessionstart_checks.py",
    "test_settings_seed_drift_check.py",
    "test_slug_check.py",
    "test_standup.py",
    "test_statusline.py",
    "test_sweep_dead_claims.py",
    "test_timing.py",
    "test_to_tickets_runner.py",
    "test_decision_registry.py",
]

KNOWN_EXCEPTIONS = {
    "test_settings_seed.py": (
        "uses pytest.MonkeyPatch as a function-parameter type annotation, "
        "evaluated at import time"
    ),
}


def _import_without_pytest(filename: str) -> "subprocess.CompletedProcess[str]":
    modname = filename[:-3]
    code = (
        "import sys; "
        f"sys.path.insert(0, {str(REPO_ROOT / 'agent-scripts')!r}); "
        f"sys.path.insert(0, {str(REPO_ROOT / 'test')!r}); "
        f"import {modname}; "
        "print('import-ok')"
    )
    return subprocess.run(
        [sys.executable, "-S", "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.allow_real_subprocess
@pytest.mark.regression(
    "unittest-no-hard-pytest-import",
    "ModuleNotFoundError: No module named 'pytest'",
)
def test_contract_files_import_without_pytest():
    # Every former agent-scripts unittest-style test file in CONTRACT_TEST_FILES
    # must import on a machine without pytest installed. Pre-fix, the ones that
    # used `import pytest` crashed `python3 -S <file>` with:
    #   ModuleNotFoundError: No module named 'pytest'
    # They now resolve `pytest` through test/pytest_shim, which hands back a
    # marker-only shim when pytest is absent.
    for filename in CONTRACT_TEST_FILES:
        proc = _import_without_pytest(filename)
        assert proc.returncode == 0, (
            f"{filename} failed to import without pytest:\n{proc.stderr}"
        )
        assert "import-ok" in proc.stdout

    # Known exceptions must still fail to import without pytest, so the
    # exception set stays honest: if one starts importing cleanly, the reason
    # has gone away (or was never real) and the list is stale.
    for filename, reason in KNOWN_EXCEPTIONS.items():
        proc = _import_without_pytest(filename)
        assert proc.returncode != 0, (
            f"{filename} imported cleanly without pytest, but is listed as a "
            f"KNOWN_EXCEPTION ({reason}). The exception has disappeared -- "
            f"either remove it from KNOWN_EXCEPTIONS or stop converting it."
        )


def _attr_chain(node: ast.AST) -> str | None:
    """Dotted name for a Name/Attribute chain, e.g. 'test_bootstrap.run_unittest_main'.

    None when the chain's root is not a plain name: ``get_launcher().x.y`` is
    not ``x.y``, and treating it as such would let an arbitrary receiver
    impersonate the bootstrap call.
    """
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _attr_chain(node.value)
        if base is None:
            return None
        return f"{base}.{node.attr}"
    return None


def _is_main_guard(test: ast.expr) -> bool:
    if not isinstance(test, ast.Compare) or len(test.ops) != 1:
        return False
    if not isinstance(test.ops[0], ast.Eq):
        return False
    sides = [test.left, *test.comparators]
    names = {side.id for side in sides if isinstance(side, ast.Name)}
    values = {side.value for side in sides if isinstance(side, ast.Constant)}
    return names == {"__name__"} and values == {"__main__"}


def _direct_entrypoints(root: Path = REPO_ROOT / "test") -> list[tuple[Path, ast.If]]:
    """Every test module with a top-level ``if __name__ == "__main__":`` block.

    Discovered by glob, never a hand-kept list: the launcher shape used to be
    policed only by a remembered one, which is how three unsandboxed
    entrypoints shipped. ``CONTRACT_TEST_FILES`` still drives its own,
    unrelated dependency-free import check; it never covered launchers.
    ``root`` is a parameter so the planted-offender test drives this same
    discovery path.
    """
    entrypoints: list[tuple[Path, ast.If]] = []
    for path in sorted(root.glob("test_*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in tree.body:
            if isinstance(node, ast.If) and _is_main_guard(node.test):
                entrypoints.append((path, node))
    return entrypoints


def _outermost_call(block: ast.If) -> ast.Call | None:
    """The block's single statement's outermost call, unwrapping ``sys.exit(..)``."""
    if len(block.body) != 1:
        return None
    statement = block.body[0]
    if not isinstance(statement, ast.Expr) or not isinstance(statement.value, ast.Call):
        return None
    call = statement.value
    if _attr_chain(call.func) == "sys.exit" and call.args:
        inner = call.args[0]
        return inner if isinstance(inner, ast.Call) else None
    return call


def _is_pytest_main(call: ast.Call) -> bool:
    func = call.func
    if not isinstance(func, ast.Attribute) or func.attr != "main":
        return False
    target = func.value
    if _attr_chain(target) == "pytest":
        return True
    return (
        isinstance(target, ast.Call)
        and _attr_chain(target.func) == "__import__"
        and bool(target.args)
        and isinstance(target.args[0], ast.Constant)
        and target.args[0].value == "pytest"
    )


# The only pytest argv this check accepts: the file itself plus value-free
# verbosity/selection flags. Everything else fails closed, because pytest's
# flag surface is open-ended and several options (--noconftest,
# --confcutdir, -p no:conftest, -o addopts=--noconftest) stop conftest.py
# loading — which is what redirects HOME for a pytest-style module.
_SAFE_PYTEST_FLAGS = frozenset({"-v", "-q", "-x", "-s", "--verbose", "--quiet"})


def _pytest_argv_keeps_the_sandbox(call: ast.Call) -> bool:
    """A pytest.main launcher must collect ``__file__`` with conftest intact."""
    if len(call.args) != 1 or call.keywords:
        # Extra positional args or keywords (plugins=, **extra) are not part
        # of any launcher this tree has, and could disable conftest loading.
        return False
    if not isinstance(call.args[0], ast.List):
        return False
    elements = call.args[0].elts
    if not any(
        isinstance(element, ast.Name) and element.id == "__file__"
        for element in elements
    ):
        return False
    for element in elements:
        if isinstance(element, ast.Constant) and element.value in _SAFE_PYTEST_FLAGS:
            continue
        if isinstance(element, ast.Name) and element.id == "__file__":
            continue
        return False
    return True


def _routes_through_bootstrap(block: ast.If) -> bool:
    """Whether the block's single statement calls a sandboxed entrypoint."""
    call = _outermost_call(block)
    if call is None:
        return False
    if _attr_chain(call.func) == "test_bootstrap.run_unittest_main":
        return True
    return _is_pytest_main(call) and _pytest_argv_keeps_the_sandbox(call)


def _main_block_problems(path: Path, node: ast.If) -> tuple[str, ...]:
    """Every way one ``__main__`` block breaks the direct-run contract."""
    problems: list[str] = []
    tree = ast.parse(path.read_text(encoding="utf-8"))
    last = tree.body[-1]
    if (last.lineno, last.col_offset) != (node.lineno, node.col_offset):
        problems.append("not-last-statement")
    if not _routes_through_bootstrap(node):
        problems.append("unsandboxed-entrypoint")
    return tuple(problems)


@pytest.mark.regression(
    "unittest-direct-entrypoint-sandboxed",
    "test_adversarial_review_panel.py:1760 ('unsandboxed-entrypoint',)\n"
    "test_dev_status_validate.py:120 ('unsandboxed-entrypoint',)\n"
    "test_herdr_watch_answer.py:2795 ('unsandboxed-entrypoint',)\n"
    "test_llm_backends.py:3423 ('unsandboxed-entrypoint',)",
)
def test_every_direct_main_block_routes_through_the_bootstrap() -> None:
    entrypoints = _direct_entrypoints()
    # Discovery control: an empty discovery pass is not compliance.
    assert len(entrypoints) >= 45, f"discovery found {len(entrypoints)}"
    names = {path.name for path, _ in entrypoints}
    assert {
        "test_adversarial_review.py",
        "test_dev_status.py",
        "test_slug_check_hook.py",
    } <= names
    offenders = []
    for path, node in entrypoints:
        problems = _main_block_problems(path, node)
        if "unsandboxed-entrypoint" in problems:
            offenders.append(f"{path.name}:{node.lineno} {problems}")
    assert not offenders, "\n".join(offenders)


@pytest.mark.regression(
    "unittest-main-block-mid-file",
    "test_adversarial_review.py:4038",
)
def test_every_direct_main_block_is_the_last_statement() -> None:
    entrypoints = _direct_entrypoints()
    assert len(entrypoints) >= 45, f"discovery found {len(entrypoints)}"
    assert "test_adversarial_review.py" in {path.name for path, _ in entrypoints}
    offenders = []
    for path, node in entrypoints:
        problems = _main_block_problems(path, node)
        if "not-last-statement" in problems:
            offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, "\n".join(offenders)


def test_planted_main_blocks_report_their_reason_codes(tmp_path: Path) -> None:
    sources = {
        "test_bare_main.py": "import unittest\n\n\nif __name__ == '__main__':\n    unittest.main()\n",
        "test_bootstrapped.py": (
            "import sys\nfrom pathlib import Path\n\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parent))\n"
            "import test_bootstrap\n\n\n"
            "if __name__ == '__main__':\n"
            "    test_bootstrap.run_unittest_main()\n"
        ),
        "test_pytest_launcher.py": (
            "import sys\nimport test_bootstrap\nimport pytest\n\n\n"
            "if __name__ == '__main__':\n"
            "    sys.exit(pytest.main([__file__, '-v']))\n"
        ),
        "test_dunder_import_launcher.py": (
            "import sys\nimport test_bootstrap\n\n\n"
            "if __name__ == '__main__':\n"
            "    sys.exit(__import__('pytest').main([__file__]))\n"
        ),
        "test_noconftest_launcher.py": (
            "import sys\nimport test_bootstrap\nimport pytest\n\n\n"
            "if __name__ == '__main__':\n"
            "    sys.exit(pytest.main(['--noconftest', __file__]))\n"
        ),
        "test_override_ini_launcher.py": (
            "import sys\nimport test_bootstrap\nimport pytest\n\n\n"
            "if __name__ == '__main__':\n"
            "    sys.exit(pytest.main([__file__, '-o', 'addopts=--noconftest']))\n"
        ),
        "test_main_block_before_eof.py": (
            "import unittest\nimport test_bootstrap\n\n\n"
            "if __name__ == '__main__':\n"
            "    test_bootstrap.run_unittest_main()\n\n\n"
            "class Later(unittest.TestCase):\n    def test_ok(self) -> None:\n        pass\n"
        ),
        "test_mid_file.py": (
            "import unittest\nimport test_bootstrap\n\n\n"
            "if __name__ == '__main__':\n    unittest.main()\n\n\n"
            "class Later(unittest.TestCase):\n    def test_ok(self) -> None:\n        pass\n"
        ),
        "test_starred_argv.py": (
            "import sys\nimport test_bootstrap\nimport pytest\n\n\n"
            "if __name__ == '__main__':\n"
            "    sys.exit(pytest.main([__file__, *['--noconftest']]))\n"
        ),
        "test_foreign_receiver.py": (
            "import sys\nimport test_bootstrap\n\n\n"
            "def get_launcher() -> object:\n    return object()\n\n\n"
            "if __name__ == '__main__':\n"
            "    get_launcher().test_bootstrap.run_unittest_main()\n"
        ),
    }
    for name, source in sources.items():
        (tmp_path / name).write_text(source, encoding="utf-8")

    entrypoints = _direct_entrypoints(tmp_path)
    discovered = {
        path.name: _main_block_problems(path, node) for path, node in entrypoints
    }
    assert discovered == {
        "test_bare_main.py": ("unsandboxed-entrypoint",),
        "test_bootstrapped.py": (),
        "test_pytest_launcher.py": (),
        "test_dunder_import_launcher.py": (),
        "test_noconftest_launcher.py": ("unsandboxed-entrypoint",),
        "test_override_ini_launcher.py": ("unsandboxed-entrypoint",),
        "test_main_block_before_eof.py": ("not-last-statement",),
        "test_starred_argv.py": ("unsandboxed-entrypoint",),
        "test_foreign_receiver.py": ("unsandboxed-entrypoint",),
        "test_mid_file.py": ("not-last-statement", "unsandboxed-entrypoint"),
    }


@pytest.mark.allow_real_subprocess
def test_direct_run_scrubs_git_config_env(tmp_path):
    driver = tmp_path / "driver_git_config.py"
    driver.write_text(
        "import os, sys\n"
        f"sys.path.insert(0, {str(REPO_ROOT / 'agent-scripts')!r})\n"
        "import test_bootstrap\n"
        "assert 'GIT_CONFIG_COUNT' not in os.environ\n"
        "assert 'GIT_CONFIG_KEY_0' not in os.environ\n"
        "assert 'GIT_CONFIG_VALUE_0' not in os.environ\n"
        "assert 'GIT_CONFIG_PARAMETERS' not in os.environ\n"
        "print('scrub-ok')\n"
    )
    env = os.environ.copy()
    env["GIT_CONFIG_COUNT"] = "1"
    env["GIT_CONFIG_KEY_0"] = "safe.bareRepository"
    env["GIT_CONFIG_VALUE_0"] = "explicit"
    env["GIT_CONFIG_PARAMETERS"] = "'core.hooksPath='"
    result = subprocess.run(
        [sys.executable, str(driver)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"stdout: {result.stdout}, stderr: {result.stderr}"
    assert "scrub-ok" in result.stdout


@pytest.mark.allow_real_subprocess
@pytest.mark.regression(
    "recap-disable-not-set-process-wide",
    "assert os.environ.get('DEVSTATUS_RECAP_DISABLE') == '1'",
)
def test_direct_run_sets_recap_disable_by_default(tmp_path):
    # The recap kill-switch must be set process-wide by test_bootstrap's
    # bootstrap() so a test that spawns the real dev_status CLI without using
    # cli_env() still inherits it. The existing /proc regression test goes
    # through cli_env(), which sets the switch itself, so it cannot catch a
    # removal of the bootstrap() default -- this test can.
    driver = tmp_path / "driver_recap_disable.py"
    driver.write_text(
        "import os, subprocess, sys\n"
        f"sys.path.insert(0, {str(REPO_ROOT / 'agent-scripts')!r})\n"
        "import test_bootstrap\n"
        "assert os.environ.get('DEVSTATUS_RECAP_DISABLE') == '1'\n"
        "grandchild = subprocess.run(\n"
        "    [sys.executable, '-c', "
        "\"import os; assert os.environ.get('DEVSTATUS_RECAP_DISABLE') == '1'\"],\n"
        "    env=os.environ.copy(), capture_output=True, text=True,\n"
        ")\n"
        "assert grandchild.returncode == 0, grandchild.stderr\n"
        "print('recap-disable-ok')\n"
    )
    env = os.environ.copy()
    env.pop("DEVSTATUS_RECAP_DISABLE", None)
    result = subprocess.run(
        [sys.executable, str(driver)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"stdout: {result.stdout}, stderr: {result.stderr}"
    assert "recap-disable-ok" in result.stdout


@pytest.mark.allow_real_subprocess
def test_direct_run_preserves_recap_disable_optout(tmp_path):
    # bootstrap() must use setdefault, not an unconditional assignment, so a
    # caller that pre-sets an opt-out value ("" or "0") before import keeps
    # live recap regen instead of being clobbered back to "1".
    driver = tmp_path / "driver_recap_optout.py"
    driver.write_text(
        "import os, sys\n"
        f"sys.path.insert(0, {str(REPO_ROOT / 'agent-scripts')!r})\n"
        "import test_bootstrap\n"
        "assert os.environ.get('DEVSTATUS_RECAP_DISABLE') == '0'\n"
        "print('optout-preserved')\n"
    )
    env = os.environ.copy()
    env["DEVSTATUS_RECAP_DISABLE"] = "0"
    result = subprocess.run(
        [sys.executable, str(driver)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"stdout: {result.stdout}, stderr: {result.stderr}"
    assert "optout-preserved" in result.stdout


@pytest.mark.allow_real_subprocess
def test_copilot_git_config_env_does_not_break_suite():
    env = os.environ.copy()
    env["GIT_CONFIG_COUNT"] = "3"
    env["GIT_CONFIG_KEY_0"] = "safe.bareRepository"
    env["GIT_CONFIG_VALUE_0"] = "explicit"
    env["GIT_CONFIG_KEY_1"] = "credential.interactive"
    env["GIT_CONFIG_VALUE_1"] = "never"
    env["GIT_CONFIG_KEY_2"] = "core.fsmonitor"
    env["GIT_CONFIG_VALUE_2"] = ""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "addopts=",
            "test/test_guard_rails_topology.py::test_bare_repo_is_detected_and_allowed",
            "test/test_worktree_provenance.py::TestInspectItemWorktrees::test_submodule_path_is_skipped",
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"stdout: {result.stdout}, stderr: {result.stderr}"
