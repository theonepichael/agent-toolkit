#!/usr/bin/env python3
"""Tests proving direct python3 test_X.py entrypoints are sandboxed."""

import ast
import os
import re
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

    # 2. Heavy real entrypoint: test_work_tracker.py, one store-touching
    #    test selected through unittest's argv passthrough -- proves the same
    #    bootstrap/sandbox path without re-running the whole file serially.
    target2 = REPO_ROOT / "test" / "test_work_tracker.py"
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


def test_codex_home_is_in_the_guarded_set():
    """No test may write the real ~/.codex, which now holds seeded rules."""
    assert test_bootstrap.REAL_HOME / ".codex" in test_bootstrap.GUARDED_HOME_SUBDIRS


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
# The contract's file set is discovered, never listed: every test/test_*.py
# module whose `__main__` block routes through the shared unittest bootstrap
# (test_bootstrap.run_unittest_main) is a direct-run entrypoint, and therefore
# owes the dependency-free import. A hand-kept list was the previous shape, and
# it drifted the moment a bootstrap-using file was added without it.
#
# KNOWN_EXCEPTIONS: contract files that genuinely require pytest at import time
# (a real pytest API beyond markers). They are expected to FAIL the no-pytest
# import. If one starts importing cleanly, its exception has disappeared and the
# test fails -- so the exception list cannot go silently stale.
KNOWN_EXCEPTIONS = {
    "test_settings_seed.py": (
        "uses pytest's monkeypatch fixture (monkeypatch.setattr) and names "
        "pytest.MonkeyPatch as a parameter annotation -- real pytest APIs the "
        "markers-only shim does not cover; the annotation is evaluated at "
        "definition time before 3.14 and deferred (PEP 649) from 3.14"
    ),
}


def _import_without_pytest(path: Path) -> "subprocess.CompletedProcess[str]":
    """Probe one module's import in an interpreter that cannot see pytest.

    ``-I`` (isolated) also drops ``PYTHONPATH``, the active venv's
    site-packages and the ``''`` cwd entry, so an installed pytest can never
    make the probe read as compliant. ``path.parent`` goes first so a planted
    file in ``tmp_path`` can still reach ``pytest_shim`` from ``test/``.
    """
    sys_path = [str(path.parent)]
    for entry in (REPO_ROOT / "test", REPO_ROOT / "agent-scripts"):
        if str(entry) not in sys_path:
            sys_path.append(str(entry))
    code = (
        "import sys; "
        f"sys.path[:0] = {sys_path!r}; "
        f"import {path.stem}; "
        "print('import-ok')"
    )
    return subprocess.run(
        [sys.executable, "-I", "-S", "-c", code],
        capture_output=True,
        text=True,
        check=False,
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
    entrypoints shipped. The dependency-free import check is discovered the
    same way; neither check ever covered the other's concern.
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


def _routes_through_unittest_main(block: ast.If) -> bool:
    """Whether the block's single statement calls the shared unittest bootstrap.

    The one predicate behind both direct-run checks: the dependency-free import
    contract and the launcher-sandbox contract must agree on what a bootstrap
    entrypoint is, so neither keeps its own copy of the dotted call chain.
    """
    call = _outermost_call(block)
    return call is not None and _attr_chain(call.func) == (
        "test_bootstrap.run_unittest_main"
    )


def _routes_through_bootstrap(block: ast.If) -> bool:
    """Whether the block's single statement calls a sandboxed entrypoint."""
    if _routes_through_unittest_main(block):
        return True
    call = _outermost_call(block)
    if call is None:
        return False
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


def _unittest_main_entrypoints(root: Path = REPO_ROOT / "test") -> list[Path]:
    """Every test module whose ``__main__`` block runs the shared bootstrap.

    Discovered by the same glob the launcher check uses, never a hand-kept
    list: the dependency-free import contract used to be policed by one, which
    is how three files that use the bootstrap drifted out of it. ``root`` is a
    parameter so the planted-offender test drives this same discovery path.
    """
    paths: list[Path] = []
    for path, node in _direct_entrypoints(root):
        if _routes_through_unittest_main(node) and path not in paths:
            paths.append(path)
    return paths


# ECMA-48 CSI sequences: parameter bytes, intermediate bytes, final byte.
# CPython 3.13+ colourises an uncaught traceback when ``FORCE_COLOR`` is set,
# and ``-I`` does not stop it (it clears ``PYTHON*`` env handling, and
# ``FORCE_COLOR`` is not a ``PYTHON*`` name), so the child's text can arrive as
# ``ESC[1;35mModuleNotFoundErrorESC[0m: ESC[35mNo module named 'pytest'ESC[0m``.
# Read it plain: the colour is decoration, the exception is the assertion.
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _plain(text: str) -> str:
    """``text`` with ANSI escape sequences removed."""
    return _ANSI_ESCAPE_RE.sub("", text)


def _check_known_exceptions(names: set[str]) -> None:
    """KNOWN_EXCEPTIONS must still fail to import without pytest, and must still
    be discovered: a key naming a file discovery cannot find is as stale as the
    hand-kept list this check replaced."""
    for filename, reason in KNOWN_EXCEPTIONS.items():
        assert filename in names, (
            f"{filename} is listed as a KNOWN_EXCEPTION ({reason}) but is not a "
            f"discovered direct-run entrypoint"
        )
        proc = _import_without_pytest(REPO_ROOT / "test" / filename)
        assert proc.returncode != 0, (
            f"{filename} imported cleanly without pytest, but is listed as a "
            f"KNOWN_EXCEPTION ({reason}). The exception has disappeared -- "
            f"either remove it from KNOWN_EXCEPTIONS or stop converting it."
        )
        # The exception must fail because pytest itself is missing, not with
        # some other error that happens to carry that text earlier in its
        # traceback (a caught ModuleNotFoundError re-raised as something else,
        # for instance). The terminal exception is the one that counts.
        stderr_lines = _plain(proc.stderr).strip().splitlines()
        terminal = stderr_lines[-1] if stderr_lines else ""
        assert terminal.startswith("ModuleNotFoundError: "), (
            f"{filename} failed to import without pytest, but not on a missing "
            f"pytest import:\n{proc.stderr}"
        )
        assert terminal.endswith("No module named 'pytest'"), (
            f"{filename} failed on a different missing module:\n{proc.stderr}"
        )


@pytest.mark.allow_real_subprocess
@pytest.mark.regression(
    "unittest-no-hard-pytest-import",
    "test_gen_hooks.py: line 17, in <module>\n"
    "    import pytest\n"
    "ModuleNotFoundError: No module named 'pytest'\n"
    "test_no_dotfiles_references.py: line 37, in <module>\n"
    "    import pytest\n"
    "ModuleNotFoundError: No module named 'pytest'\n"
    "test_no_hardcoded_home_path.py: line 23, in <module>\n"
    "    import pytest\n"
    "ModuleNotFoundError: No module named 'pytest'",
)
def test_every_direct_run_file_imports_without_pytest() -> None:
    # Every discovered direct-run entrypoint must import on a machine without
    # pytest installed. Pre-fix, files using a bare `import pytest` crashed
    # `python3 -S <file>` with:
    #   ModuleNotFoundError: No module named 'pytest'
    # They resolve `pytest` through test/pytest_shim, which hands back a
    # marker-only shim when pytest is absent.
    files = _unittest_main_entrypoints()
    # Discovery control: an empty or collapsed discovery pass is not
    # compliance. Same floor the neighbouring entrypoint checks use.
    assert len(files) >= 45, f"discovery found {len(files)}"
    names = {path.name for path in files}
    assert {
        "test_gen_hooks.py",
        "test_no_dotfiles_references.py",
        "test_no_hardcoded_home_path.py",
    } <= names, names

    failures: list[str] = []
    for path in files:
        if path.name in KNOWN_EXCEPTIONS:
            continue
        proc = _import_without_pytest(path)
        if proc.returncode != 0 or "import-ok" not in proc.stdout:
            failures.append(f"{path.name}:\n{proc.stderr}")
    assert not failures, "\n".join(failures)

    _check_known_exceptions(names)


@pytest.mark.regression(
    "direct-run-ansi-decorated-terminal-exception",
    "test_settings_seed.py failed to import without pytest, but not on a missing "
    "pytest import:\n"
    "\x1b[1;35mModuleNotFoundError\x1b[0m: \x1b[35mNo module named 'pytest'\x1b[0m",
)
def test_known_exception_terminal_line_ignores_ansi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A colour-forcing environment decorates the traceback the check reads.

    CPython 3.13+ colourises uncaught-traceback rendering from ``FORCE_COLOR``,
    and ``-I`` does not stop it (it clears ``PYTHON*`` env handling;
    ``FORCE_COLOR`` is not a ``PYTHON*`` name), so the child stderr arrives as
    ``ESC[1;35mModuleNotFoundErrorESC[0m: ESC[35mNo module named 'pytest'ESC[0m``.
    Comparing that with ``startswith("ModuleNotFoundError: ")`` refused a
    perfectly valid exception.

    The stderr here is synthetic, not a real ``FORCE_COLOR=1`` subprocess: only
    3.13+ colourises, and CI runs a 3.12 job, where a subprocess-driven test
    would pass pre-fix and prove nothing. It carries a trailing escape-only
    line on purpose: the strip has to happen before the line split, or that
    line becomes the terminal one and strips to nothing.
    """
    module = sys.modules[__name__]
    # Drive the real entry list: a hardcoded one would break the moment an entry
    # is added, and go vacuously green if the dict were emptied.
    assert KNOWN_EXCEPTIONS, "no known exceptions to check"
    names = set(KNOWN_EXCEPTIONS)

    def pytest_missing(_path: Path) -> "subprocess.CompletedProcess[str]":
        return subprocess.CompletedProcess(
            [],
            1,
            "",
            "\x1b[1;35mModuleNotFoundError\x1b[0m: "
            "\x1b[35mNo module named 'pytest'\x1b[0m\n"
            "\x1b[0m\n",
        )

    monkeypatch.setattr(module, "_import_without_pytest", pytest_missing)
    _check_known_exceptions(names)

    # Control: the same decoration around a *different* terminal exception is
    # still refused. The colour is stripped, the check is not.
    def other_error(_path: Path) -> "subprocess.CompletedProcess[str]":
        return subprocess.CompletedProcess(
            [], 1, "", "\x1b[1;31mSyntaxError\x1b[0m: invalid syntax\x1b[0m\n"
        )

    monkeypatch.setattr(module, "_import_without_pytest", other_error)
    with pytest.raises(AssertionError, match="not on a missing pytest import"):
        _check_known_exceptions(names)


@pytest.mark.allow_real_subprocess
@pytest.mark.regression(
    "unittest-no-hard-pytest-import-discovery",
    "assert discovered == {'test_planted_offender.py', 'test_planted_clean.py'}",
)
def test_planted_direct_run_files_are_probed_for_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discovery finds bootstrap entrypoints only, and the probe flags one."""
    (tmp_path / "test_planted_offender.py").write_text(
        "import pytest\n\n"
        "if __name__ == '__main__':\n"
        "    test_bootstrap.run_unittest_main()\n",
        encoding="utf-8",
    )
    (tmp_path / "test_planted_clean.py").write_text(
        "from pytest_shim import pytest\n\n\n"
        "@pytest.mark.allow_real_subprocess\n"
        "def test_ok() -> None:\n"
        "    assert True\n\n\n"
        "if __name__ == '__main__':\n"
        "    test_bootstrap.run_unittest_main()\n",
        encoding="utf-8",
    )
    (tmp_path / "test_planted_pytest_tier.py").write_text(
        "import sys\nimport pytest\n\n\n"
        "if __name__ == '__main__':\n"
        "    sys.exit(pytest.main([__file__]))\n",
        encoding="utf-8",
    )
    (tmp_path / "test_planted_exit_wrapped.py").write_text(
        "import sys\nimport test_bootstrap\nfrom pytest_shim import pytest\n\n\n"
        "if __name__ == '__main__':\n"
        "    sys.exit(test_bootstrap.run_unittest_main())\n",
        encoding="utf-8",
    )
    (tmp_path / "test_planted_duplicate_guard.py").write_text(
        "import test_bootstrap\nfrom pytest_shim import pytest\n\n\n"
        "if __name__ == '__main__':\n"
        "    test_bootstrap.run_unittest_main()\n\n\n"
        "if __name__ == '__main__':\n"
        "    test_bootstrap.run_unittest_main()\n",
        encoding="utf-8",
    )

    discovered = [path.name for path in _unittest_main_entrypoints(tmp_path)]
    assert set(discovered) == {
        "test_planted_offender.py",
        "test_planted_clean.py",
        "test_planted_exit_wrapped.py",
        "test_planted_duplicate_guard.py",
    }, f"discovered {sorted(discovered)}"
    # One file, one probe: a second __main__ guard must not double it up, and a
    # sys.exit-wrapped bootstrap call must still be discovered.
    assert discovered.count("test_planted_duplicate_guard.py") == 1

    offender = _import_without_pytest(tmp_path / "test_planted_offender.py")
    assert offender.returncode != 0
    assert "No module named 'pytest'" in _plain(offender.stderr)

    clean = _import_without_pytest(tmp_path / "test_planted_clean.py")
    assert clean.returncode == 0, clean.stderr
    assert "import-ok" in clean.stdout

    # Isolation control: a PYTHONPATH that supplies a pytest module must not
    # reach the probe, so the offender still fails. Reverting the probe to a
    # non-isolated interpreter makes this assertion fail, while the two above
    # would still pass on a machine with no pytest reachable at all.
    fake_site = tmp_path / "fake_site"
    fake_site.mkdir()
    (fake_site / "pytest.py").write_text(
        "def main(*args: object, **kwargs: object) -> int:\n    return 0\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(fake_site))
    isolated = _import_without_pytest(tmp_path / "test_planted_offender.py")
    assert isolated.returncode != 0
    assert "No module named 'pytest'" in _plain(isolated.stderr)


@pytest.mark.regression(
    "unittest-direct-entrypoint-sandboxed",
    "test_adversarial_review_panel.py:1760 ('unsandboxed-entrypoint',)\n"
    "test_work_tracker_validate.py:120 ('unsandboxed-entrypoint',)\n"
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
        "test_work_tracker.py",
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
        "assert 'GIT_CONFIG_GLOBAL' not in os.environ\n"
        "print('scrub-ok')\n"
    )
    env = os.environ.copy()
    env["GIT_CONFIG_COUNT"] = "1"
    env["GIT_CONFIG_KEY_0"] = "safe.bareRepository"
    env["GIT_CONFIG_VALUE_0"] = "explicit"
    env["GIT_CONFIG_PARAMETERS"] = "'core.hooksPath='"
    # A foreman worker tab points this at a config that includes the real
    # ~/.gitconfig, whose hooks path then runs in every sandbox test repo.
    env["GIT_CONFIG_GLOBAL"] = str(tmp_path / "worker-gitconfig")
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
    "assert os.environ.get('WORK_TRACKER_RECAP_DISABLE') == '1'",
)
def test_direct_run_sets_recap_disable_by_default(tmp_path):
    # The recap kill-switch must be set process-wide by test_bootstrap's
    # bootstrap() so a test that spawns the real work_tracker CLI without using
    # cli_env() still inherits it. The existing /proc regression test goes
    # through cli_env(), which sets the switch itself, so it cannot catch a
    # removal of the bootstrap() default -- this test can.
    driver = tmp_path / "driver_recap_disable.py"
    driver.write_text(
        "import os, subprocess, sys\n"
        f"sys.path.insert(0, {str(REPO_ROOT / 'agent-scripts')!r})\n"
        "import test_bootstrap\n"
        "assert os.environ.get('WORK_TRACKER_RECAP_DISABLE') == '1'\n"
        "grandchild = subprocess.run(\n"
        "    [sys.executable, '-c', "
        "\"import os; assert os.environ.get('WORK_TRACKER_RECAP_DISABLE') == '1'\"],\n"
        "    env=os.environ.copy(), capture_output=True, text=True,\n"
        ")\n"
        "assert grandchild.returncode == 0, grandchild.stderr\n"
        "print('recap-disable-ok')\n"
    )
    env = os.environ.copy()
    env.pop("WORK_TRACKER_RECAP_DISABLE", None)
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
        "assert os.environ.get('WORK_TRACKER_RECAP_DISABLE') == '0'\n"
        "print('optout-preserved')\n"
    )
    env = os.environ.copy()
    env["WORK_TRACKER_RECAP_DISABLE"] = "0"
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
