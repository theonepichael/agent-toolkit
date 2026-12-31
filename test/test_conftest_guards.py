#!/usr/bin/env python3
"""Regression tests for the repo-root conftest.py autouse guard fixtures."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import conftest
import test_bootstrap

_REAL_HOME = conftest._REAL_HOME


def test_home_is_sandboxed_by_default():
    assert Path.home() != _REAL_HOME
    assert os.environ["HOME"] != str(_REAL_HOME)


@pytest.mark.allow_production_paths
def test_home_restored_under_marker():
    assert Path.home() == _REAL_HOME


def test_real_subprocess_blocked_without_marker():
    with pytest.raises(RuntimeError, match="allow_real_subprocess"):
        subprocess.run(["true"], check=False)


@pytest.mark.allow_real_subprocess
def test_real_subprocess_allowed_with_marker():
    result = subprocess.run(["true"], check=False)
    assert result.returncode == 0


@pytest.mark.regression(
    "sandbox-guard-blocks-real-home-write",
    "Failed: DID NOT RAISE RuntimeError",
)
def test_real_home_write_blocked_without_marker(tmp_path):
    target = _REAL_HOME / ".claude" / f"conftest-guard-probe-{os.getpid()}.txt"
    with pytest.raises(RuntimeError, match="allow_production_paths"):
        target.write_text("should never land on disk")
    assert not target.exists()


@pytest.mark.allow_production_paths
def test_real_home_write_allowed_with_marker(tmp_path):
    target = _REAL_HOME / ".claude" / f"conftest-guard-probe-{os.getpid()}.txt"
    # ~/.claude may not exist yet on a fresh machine/CI runner -- mkdir is
    # guarded by the same allow_production_paths marker this test already
    # carries, so it's a safe no-op when the directory is already there.
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        target.write_text("cleaned up immediately below")
        assert target.exists()
    finally:
        target.unlink(missing_ok=True)


def test_real_config_write_blocked_without_marker(tmp_path):
    target = _REAL_HOME / ".config" / f"conftest-guard-probe-{os.getpid()}.txt"
    with pytest.raises(RuntimeError, match="allow_production_paths"):
        target.write_text("should never land on disk")
    assert not target.exists()


def test_builtins_open_write_blocked_without_marker(tmp_path):
    target = _REAL_HOME / ".claude" / f"conftest-guard-probe-{os.getpid()}.txt"
    with pytest.raises(RuntimeError, match="allow_production_paths"):
        with open(str(target), "w") as f:
            f.write("should fail")


def test_os_open_write_blocked_without_marker(tmp_path):
    target = _REAL_HOME / ".claude" / f"conftest-guard-probe-{os.getpid()}.txt"
    with pytest.raises(RuntimeError, match="allow_production_paths"):
        os.open(str(target), os.O_WRONLY | os.O_CREAT)


def test_agent_toolkit_home_is_cleared_by_sandbox():
    assert "AGENT_TOOLKIT_HOME" not in os.environ


@pytest.mark.allow_real_subprocess
@pytest.mark.regression(
    "sandbox-scrubs-inherited-state-paths",
    "AssertionError: '/somewhere/real 1' != 'None None'",
)
def test_sandbox_scrubs_inherited_state_paths(tmp_path):
    """The sandbox must drop inherited state paths, not just HOME.

    An inherited XDG_STATE_HOME or AGENT_TOOLKIT_TIMING would let a render's
    bounded timing.jsonl read (and any state write) land on the developer's
    real ~/.local/state, and an inherited HERDR_ENV hides a test that only
    passes inside a herdr pane. Spawned with all set, because the ambient
    environment may legitimately carry none -- an in-process "is absent"
    assertion would then pass against the unfixed code too.
    """
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import os, sys\n"
        "import test_bootstrap\n"
        "print(os.environ.get('XDG_STATE_HOME'), os.environ.get('AGENT_TOOLKIT_TIMING'),"
        " os.environ.get('HERDR_ENV'))\n"
    )
    env = dict(
        os.environ,
        XDG_STATE_HOME="/somewhere/real",
        AGENT_TOOLKIT_TIMING="1",
        HERDR_ENV="1",
        PYTHONPATH=str(Path(__file__).resolve().parent.parent / "agent-scripts"),
    )
    result = subprocess.run(
        [sys.executable, str(probe)],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert result.stdout.strip() == "None None None"


@pytest.mark.allow_real_subprocess  # runs a probe that only prints its own env
def test_sandbox_scrubs_inherited_work_tracker_env(tmp_path):
    """Tracker settings exported by the calling shell must not reach a test.

    Agents export WORK_TRACKER_AGENT=1, which hides output the tracker tests
    assert on. The recap kill-switch is the exception: bootstrap documents an
    explicit value as the caller's opt-out.
    """
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import os\n"
        "import test_bootstrap\n"
        "test_bootstrap.bootstrap()\n"
        "print({k: v for k, v in os.environ.items()"
        " if k.startswith('WORK_TRACKER_')})\n"
    )
    env = dict(
        os.environ,
        WORK_TRACKER_AGENT="1",
        WORK_TRACKER_RECAP_TIMEOUT_SECONDS="1",
        WORK_TRACKER_RECAP_DISABLE="0",
        PYTHONPATH=str(Path(__file__).resolve().parent.parent / "agent-scripts"),
    )
    result = subprocess.run(
        [sys.executable, str(probe)],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert result.stdout.strip() == "{'WORK_TRACKER_RECAP_DISABLE': '0'}"


@pytest.mark.allow_real_subprocess  # runs a probe that only prints its own env
@pytest.mark.regression(
    "sandbox-scrubs-worker-marker-env",
    "AssertionError: assert 'worker-senti...ot-sentinel\\n' == 'None None\\n'",
)
def test_sandbox_scrubs_worker_marker_env(tmp_path):
    """A worker tab's marker vars must not reach the shared test sandbox."""
    env = dict(
        os.environ,
        AGENT_TOOLKIT_WORKER="worker-sentinel",
        AGENT_TOOLKIT_WORKER_ROOT="/worker-root-sentinel",
        HOME=str(tmp_path / "home"),
        PYTHONPATH=str(Path(__file__).resolve().parent.parent / "agent-scripts"),
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os; import test_bootstrap; "
            "print(os.environ.get('AGENT_TOOLKIT_WORKER'),"
            " os.environ.get('AGENT_TOOLKIT_WORKER_ROOT'))",
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        check=True,
    )
    assert result.stdout == "None None\n"


def test_tmp_path_writes_allowed_without_marker(tmp_path):
    target = tmp_path / "normal_test_file.txt"
    target.write_text("allowed")
    assert target.read_text() == "allowed"


# rename-transition: remove after the clean-break renames
@pytest.mark.allow_real_subprocess
def test_sandbox_scrubs_retired_env_names(tmp_path):
    """The sandbox must drop env vars a clean-break rename retired.

    A machine still exporting a retired name before its rollout would
    otherwise reach the code under test through the rename fallback, so a
    test meaning "nothing configured" would run with the developer's real
    model pool. Spawned with the names set, for the same reason as the
    state-path test above: the ambient environment may carry none of them.
    """
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import os\n"
        "import test_bootstrap\n"
        "print(sorted(k for k in os.environ if k.startswith('SECOND_OPINION_')))\n"
        "print(os.environ.get('ADVERSARIAL_REVIEW_PI_MODEL_POOL'))\n"
    )
    env = dict(
        os.environ,
        SECOND_OPINION_PI_MODEL_POOL="real-pool",
        SECOND_OPINION_TIMEOUT_SECONDS="300",
        ADVERSARIAL_REVIEW_PI_MODEL_POOL="kept",
        PYTHONPATH=str(Path(__file__).resolve().parent.parent / "agent-scripts"),
    )
    result = subprocess.run(
        [sys.executable, str(probe)],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert result.stdout.splitlines() == ["[]", "kept"]


def test_codex_config_guard_accepts_an_unchanged_config() -> None:
    conftest.assert_codex_config_unchanged(b"# same\n", b"# same\n")


@pytest.mark.regression(
    "live-codex-trust-entry-in-real-config",
    "AssertionError: a live Codex run changed the user's real ~/.codex/config.toml",
)
def test_codex_config_guard_detects_a_planted_write() -> None:
    before = b"# real codex config\n"
    after = before + b'[projects."/tmp/pytest"]\ntrust_level = "trusted"\n'
    with pytest.raises(AssertionError, match=r"real ~/.codex/config\.toml"):
        conftest.assert_codex_config_unchanged(before, after)


@pytest.mark.allow_real_subprocess  # runs a fake codex script, never a real binary
@pytest.mark.regression(
    "live-codex-launch-uses-shadow-home",
    "AssertionError: a live Codex run changed the user's real ~/.codex/config.toml",
)
def test_codex_sandbox_redirects_a_launch_and_guards_real_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A codex launch under the sandbox writes only to its shadow home.

    The fake binary mimics codex's trust-entry write: it appends to
    ``$CODEX_HOME/config.toml``, or to ``$HOME/.codex/config.toml`` when
    ``CODEX_HOME`` is absent -- the pre-fix path. Both homes here are under
    ``tmp_path``, so the red run cannot touch the real user's config.
    """
    fake_home = tmp_path / "real-home"
    (fake_home / ".codex").mkdir(parents=True)
    real_config = fake_home / ".codex" / "config.toml"
    real_config.write_bytes(b"# real codex config\n")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(test_bootstrap, "REAL_HOME", fake_home)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "codex"
    fake.write_text(
        "#!/bin/sh\n"
        'home="${CODEX_HOME:-$HOME/.codex}"\n'
        'printf \'[projects."/tmp/pytest-fake"]\\ntrust_level = "trusted"\\n\' >> "$home/config.toml"\n'
    )
    fake.chmod(0o700)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    shadow = tmp_path / "codex-home"
    with conftest.codex_sandbox(tmp_path) as env:
        child_env = dict(env, HOME=str(fake_home))
        subprocess.run(
            ["codex"], env=child_env, capture_output=True, text=True, check=True
        )

    # Positive control: the fake really wrote a trust entry into the shadow
    # home. Checked after teardown so the red run fails on the real-config
    # guard, not on a missing positive control.
    assert 'trust_level = "trusted"' in (shadow / "config.toml").read_text()
    assert real_config.read_bytes() == b"# real codex config\n"


def test_codex_sandbox_honours_ambient_codex_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A custom CODEX_HOME supplies both the guarded config and the auth link."""
    custom = tmp_path / "custom-codex-home"
    custom.mkdir()
    (custom / "config.toml").write_text("# custom config\n")
    auth = custom / "auth.json"
    auth.write_text("{}")
    monkeypatch.setenv("CODEX_HOME", str(custom))

    with conftest.codex_sandbox(tmp_path) as env:
        shadow = Path(env["CODEX_HOME"])
        assert shadow.parent == tmp_path
        assert (shadow / "auth.json").is_symlink()
        assert (shadow / "auth.json").resolve() == auth.resolve()
    assert (custom / "config.toml").read_text() == "# custom config\n"


@pytest.mark.allow_real_subprocess  # pytest probe with disposable fake homes
@pytest.mark.regression("sandbox-home-emptied-between-tests", "AssertionError: assert not True")
def test_sandbox_home_emptied_between_tests(tmp_path: Path) -> None:
    """Next test sees an empty sandbox; allow_production_paths HOME is spared."""
    root = Path(__file__).resolve().parent.parent
    fake_real = tmp_path / "real-home"
    (fake_real / ".claude").mkdir(parents=True)
    (tmp_path / "conftest.py").symlink_to(root / "conftest.py")
    probe = tmp_path / "test_probe.py"
    probe.write_text(
        "import os, pytest, test_bootstrap\n"
        "HOME = test_bootstrap.REAL_HOME\n"
        "@pytest.mark.allow_production_paths\n"
        "def test_leave_file():\n"
        "    (test_bootstrap._SANDBOX_HOME / 'leak.txt').write_text('leak')\n"
        "    (test_bootstrap._SANDBOX_HOME / 'link').symlink_to(HOME / '.claude')\n"
        "    assert os.environ['HOME'] == str(HOME); (HOME / '.claude' / 'survivor.txt').write_text('real')\n"
        "def test_next_test():\n"
        "    assert not (test_bootstrap._SANDBOX_HOME / 'leak.txt').exists()\n"
        "    assert (HOME / '.claude' / 'survivor.txt').read_text() == 'real'\n"
        "@pytest.mark.allow_production_paths\n"
        "def test_direct_clear(monkeypatch, tmp_path):\n"
        "    recorded = tmp_path / 'recorded'; (recorded / 'sub').mkdir(parents=True)\n"
        "    (recorded / 'sub' / 'leak.txt').write_text('leak'); (recorded / 'link').symlink_to(HOME / '.claude')\n"
        "    monkeypatch.setattr(test_bootstrap, '_SANDBOX_HOME', recorded)\n"
        "    with test_bootstrap.guards(paths=True):\n"
        "        test_bootstrap.clear_sandbox_home()\n"
        "        try: (HOME / '.claude' / 'blocked.txt').write_text('x'); raise AssertionError('guard off')\n"
        "        except RuntimeError: pass\n"
        "    assert list(recorded.iterdir()) == [] and (HOME / '.claude' / 'survivor.txt').read_text() == 'real'\n"
    )
    env = dict(os.environ, HOME=str(fake_real))
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-n", "0", "-q", str(probe)],
        cwd=tmp_path, env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
