"""Pytest wiring for the shared test sandbox in ``agent-scripts/test_bootstrap.py``.

The safety machinery (sandboxed ``HOME``, the guarded mutation-API patches,
the activation flags) lives in ``test_bootstrap`` so direct
``python3 test_X.py`` runs share it. This module only wires pytest to it:
bootstrap at import (before any test module computes ``Path.home()``-rooted
constants), then per-test guard activation honoring the
``allow_real_subprocess`` / ``allow_production_paths`` markers.
"""

import contextlib
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent
if str(_REPO_ROOT / "agent-scripts") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "agent-scripts"))

import test_bootstrap  # noqa: E402 — HOME must be redirected before other imports

test_bootstrap.bootstrap()

# Kept for test/test_conftest_guards.py, which imports `conftest._REAL_HOME`.
_REAL_HOME = test_bootstrap.REAL_HOME

import pytest  # noqa: E402


def _real_codex_home() -> Path:
    """The user's real codex home, independent of any in-test override."""
    ambient = os.environ.get("CODEX_HOME")
    if ambient:
        return Path(ambient).expanduser().resolve()
    return (test_bootstrap.REAL_HOME / ".codex").resolve()


def assert_codex_config_unchanged(before: bytes | None, after: bytes | None) -> None:
    """Fail when a live run changed the user's real codex config bytes."""
    assert before == after, (
        "a live Codex run changed the user's real ~/.codex/config.toml"
    )


@contextlib.contextmanager
def codex_sandbox(tmp_path: Path) -> Iterator[dict[str, str]]:
    """Yield a child env whose CODEX_HOME is a shadow dir under ``tmp_path``.

    Only the real ``auth.json`` is linked into the shadow home: a copy would
    strand a rotated refresh token. The real config is read for the before
    and after comparison but never edited, copied or pruned.
    """
    real_home = _real_codex_home()
    real_config = real_home / "config.toml"
    before = real_config.read_bytes() if real_config.exists() else None
    home = tmp_path / "codex-home"
    home.mkdir(mode=0o700)
    real_auth = real_home / "auth.json"
    if real_auth.exists():
        (home / "auth.json").symlink_to(real_auth.resolve())
    env = dict(os.environ)
    env["CODEX_HOME"] = str(home)
    try:
        yield env
    finally:
        after = real_config.read_bytes() if real_config.exists() else None
        assert_codex_config_unchanged(before, after)


@pytest.fixture
def sandbox_codex_home(tmp_path: Path) -> Iterator[dict[str, str]]:
    """The per-test codex env, for tests that launch a real codex process."""
    with codex_sandbox(tmp_path) as env:
        yield env


@pytest.fixture(autouse=True)
def reset_sandbox_home() -> Iterator[None]:
    """Empty the shared sandbox HOME after every test's other fixtures finish."""
    yield
    test_bootstrap.clear_sandbox_home()


@pytest.fixture(autouse=True)
def guard_real_subprocess(
    request: pytest.FixtureRequest, reset_sandbox_home: None
) -> None:
    allowed = request.node.get_closest_marker("allow_real_subprocess") is not None
    with test_bootstrap.guards(subprocess=not allowed):
        yield


@pytest.fixture
def git_finds_no_repo(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git lookups through ``cli_common.run_git`` report no repository.

    This repository commits a .guard-rails.json, so building a grounded review
    from it asks git for the repository root. Tests that do not run real git
    get this answer instead of the subprocess guard; one that needs another
    answer patches ``run_git`` itself.
    """
    if request.node.get_closest_marker("allow_real_subprocess") is None:
        no_repo = subprocess.CompletedProcess([], 128, "", "")
        monkeypatch.setattr("cli_common.run_git", lambda *_a, **_k: no_repo)


@pytest.fixture(autouse=True)
def guard_production_paths(
    request: pytest.FixtureRequest,
    reset_sandbox_home: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed = request.node.get_closest_marker("allow_production_paths") is not None
    if allowed:
        monkeypatch.setenv("HOME", str(test_bootstrap.REAL_HOME))
    with test_bootstrap.guards(paths=not allowed):
        yield
