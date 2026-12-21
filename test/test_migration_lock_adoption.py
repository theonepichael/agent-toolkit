#!/usr/bin/env python3
"""The migration lock is adopted by every store lock and writer, outermost."""

import os
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
AGENT_SCRIPTS = str(REPO / "agent-scripts")
sys.path.insert(0, AGENT_SCRIPTS)

import agent_toolkit_paths  # noqa: E402
import work_tracker_storage  # noqa: E402
import migration_lock  # noqa: E402


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    migration_lock._reset_for_tests()
    yield tmp_path
    migration_lock._reset_for_tests()


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    """A sandbox HOME; every toolkit data path resolves under it per use."""
    root = tmp_path / "home"
    root.mkdir()
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.delenv("AGENT_TOOLKIT_HOME", raising=False)
    return root


def assert_migration_outermost_and_held() -> None:
    """Called from inside a store lock: migration scope open, flock held, store noted."""
    assert migration_lock._depth() >= 1
    assert migration_lock._state.mode == "shared"
    assert migration_lock._state.fd != -1
    assert migration_lock._store_locks() >= 1


def assert_all_released() -> None:
    assert migration_lock._state.holders == 0
    assert migration_lock._state.fd == -1
    assert migration_lock._store_locks() == 0
    assert migration_lock._depth() == 0


def test_backlog_lock_takes_the_migration_scope_first(tmp_path):
    d = tmp_path / "backlog"
    (d).mkdir()
    (d / "_machine_id").write_text("0ee2ec8d")
    with work_tracker_storage.backlog_lock(d, d / ".backlog.lock"):
        assert_migration_outermost_and_held()
        # a nested store lock and nested scope are legitimate
        with work_tracker_storage.backlog_lock(d, d / ".backlog.lock"):
            assert_migration_outermost_and_held()
    assert_all_released()
    assert work_tracker_storage._backlog_lock_count == 0


def test_out_of_scope_lock_takes_the_migration_scope_first(tmp_path):
    d = tmp_path / "oos"
    with work_tracker_storage.out_of_scope_lock(d, d / ".lock"):
        assert_migration_outermost_and_held()
    assert_all_released()


def test_cross_store_nesting_is_not_an_ordering_error(tmp_path):
    d = tmp_path / "backlog"
    d.mkdir()
    (d / "_machine_id").write_text("0ee2ec8d")
    with work_tracker_storage.backlog_lock(d, d / ".backlog.lock"):
        with work_tracker_storage.out_of_scope_lock(tmp_path / "oos", tmp_path / "oos.lock"):
            assert migration_lock._store_locks() == 2
    assert_all_released()


def test_grill_session_locks_take_the_migration_scope_first(tmp_path):
    import grill

    with grill.session_lock("demo-session", data_dir=tmp_path / "grill"):
        assert_migration_outermost_and_held()
    assert_all_released()


def test_recap_regen_lock_takes_the_migration_scope_first(home):
    import work_tracker_impl

    with work_tracker_impl._regen_lock(blocking=True) as acquired:
        assert acquired
        assert_migration_outermost_and_held()
    assert_all_released()


def test_machine_id_creation_takes_the_scope_but_a_read_does_not(tmp_path, monkeypatch):
    seen: list[str] = []
    real = migration_lock.shared

    def spy(site):
        seen.append(site)
        return real(site)

    monkeypatch.setattr(migration_lock, "shared", spy)
    d = tmp_path / "backlog"
    created = work_tracker_storage.machine_id(d / "_machine_id", d)
    assert seen == ["machine-id"]
    seen.clear()
    assert work_tracker_storage.machine_id(d / "_machine_id", d) == created
    assert seen == []


# ── partial-acquisition failures leave everything usable ─────────────────────


def test_backlog_lock_is_usable_after_the_migration_scope_is_refused(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    (d / "_machine_id").write_text("0ee2ec8d")

    def refuse(site):
        raise migration_lock.MigrationLockBusy(
            "refused for test",
            state=migration_lock.failure_contract.SharedState.MIGRATION_LOCK,
        )

    with monkeypatch.context() as m:
        m.setattr(migration_lock, "shared", refuse)
        with pytest.raises(migration_lock.MigrationLockBusy):
            with work_tracker_storage.backlog_lock(d, d / ".backlog.lock"):
                pytest.fail("must not run")
    assert work_tracker_storage._backlog_lock_count == 0
    assert work_tracker_storage._backlog_lock_fd == -1
    with work_tracker_storage.backlog_lock(d, d / ".backlog.lock"):
        pass
    assert_all_released()


def test_backlog_lock_is_usable_after_the_store_flock_fails(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    (d / "_machine_id").write_text("0ee2ec8d")
    real_flock = work_tracker_storage.fcntl.flock
    calls = {"n": 0}

    def failing_flock(fd, op):
        # fail only the store's exclusive flock, not the migration lock's
        if op == work_tracker_storage.fcntl.LOCK_EX and calls["n"] == 0:
            calls["n"] += 1
            raise OSError("flock failed for test")
        return real_flock(fd, op)

    with monkeypatch.context() as m:
        m.setattr(work_tracker_storage.fcntl, "flock", failing_flock)
        with pytest.raises(OSError):
            with work_tracker_storage.backlog_lock(d, d / ".backlog.lock"):
                pytest.fail("must not run")
    assert_all_released()
    assert work_tracker_storage._backlog_lock_count == 0
    with work_tracker_storage.backlog_lock(d, d / ".backlog.lock"):
        assert_migration_outermost_and_held()


def test_out_of_scope_lock_is_usable_after_the_migration_scope_is_refused(tmp_path, monkeypatch):
    def refuse(site):
        raise migration_lock.MigrationLockBusy(
            "refused for test",
            state=migration_lock.failure_contract.SharedState.MIGRATION_LOCK,
        )

    with monkeypatch.context() as m:
        m.setattr(migration_lock, "shared", refuse)
        with pytest.raises(migration_lock.MigrationLockBusy):
            with work_tracker_storage.out_of_scope_lock(tmp_path / "oos", tmp_path / "oos.lock"):
                pass
    assert work_tracker_storage._out_of_scope_lock_count == 0
    with work_tracker_storage.out_of_scope_lock(tmp_path / "oos", tmp_path / "oos.lock"):
        assert_migration_outermost_and_held()
    assert_all_released()


# ── cross-process: the lock is really held during a write ────────────────────

PROBE = textwrap.dedent(
    """
    import fcntl, os, sys
    fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("busy")
    else:
        print("free")
    """
)


@pytest.mark.allow_real_subprocess  # probes the lock from a second process
def test_a_backlog_write_holds_the_shared_lock_against_an_exclusive_probe(tmp_path):
    probe = tmp_path / "probe.py"
    probe.write_text(PROBE)
    lock = str(migration_lock.lock_path())

    def ask() -> str:
        return subprocess.run(
            [sys.executable, str(probe), lock], capture_output=True, text=True, timeout=30
        ).stdout.strip()

    d = tmp_path / "backlog"
    d.mkdir()
    (d / "_machine_id").write_text("0ee2ec8d")
    with work_tracker_storage.backlog_lock(d, d / ".backlog.lock"):
        assert ask() == "busy"
    assert ask() == "free"


@pytest.mark.allow_real_subprocess  # probes the lock from a second process
def test_a_rename_transform_holds_the_exclusive_lock_against_a_probe(tmp_path):
    """rename_transition.run_transforms rewrites stores inside exclusive()."""
    # rename-transition: remove after the clean-break renames
    import json

    import rename_transition

    probe = tmp_path / "probe.py"
    probe.write_text(PROBE)
    lock = str(migration_lock.lock_path())
    seen: list[str] = []

    def ask() -> str:
        return subprocess.run(
            [sys.executable, str(probe), lock], capture_output=True, text=True, timeout=30
        ).stdout.strip()

    class Adapter:
        name = "probe"
        current_version = 2
        supported_versions = frozenset({1})

        def discover(self, home):
            return [home / "store.json"]

        def version_of(self, data):
            obj = json.loads(data)
            return 1 if isinstance(obj, list) else obj["v"]

        def load(self, data):
            return json.loads(data)

        def dump(self, obj, version):
            return json.dumps({"v": version, "items": obj}).encode()

    def during(items):
        seen.append(ask())
        return items

    (tmp_path / "store.json").write_text("[1]")
    rename_transition.run_transforms(
        tmp_path,
        dry_run=False,
        adapters=(Adapter(),),
        transforms=(rename_transition.Transform("probe", 1, 2, during, "probe"),),
        moves=(),
    )
    assert seen == ["busy"]
    assert ask() == "free"
    assert_all_released()


@pytest.mark.allow_real_subprocess  # probes the lock from a second process
def test_a_store_move_holds_the_exclusive_lock_against_a_probe(tmp_path, monkeypatch):
    """rename_transition.run_transforms renames store directories inside exclusive()."""
    # rename-transition: remove after the clean-break renames
    import agent_toolkit_paths
    import rename_transition

    probe = tmp_path / "probe.py"
    probe.write_text(PROBE)
    lock = str(migration_lock.lock_path())
    seen: list[str] = []
    root = tmp_path / "toolkit"
    (root / "data" / "grill" / "old_dir").mkdir(parents=True)
    monkeypatch.setenv("AGENT_TOOLKIT_HOME", str(root))
    agent_toolkit_paths.DEFAULT_RESOLVER.invalidate()
    real_rename = rename_transition.os.rename

    def probing_rename(src, dst):
        seen.append(
            subprocess.run(
                [sys.executable, str(probe), lock], capture_output=True, text=True, timeout=30
            ).stdout.strip()
        )
        real_rename(src, dst)

    monkeypatch.setattr(rename_transition.os, "rename", probing_rename)
    rename_transition.run_transforms(
        tmp_path,
        dry_run=False,
        adapters=(),
        transforms=(),
        moves=(rename_transition.StoreMove("m", "decisions", "old_dir", "new_dir"),),
    )
    agent_toolkit_paths.DEFAULT_RESOLVER.invalidate()
    assert seen == ["busy"]
    assert_all_released()


HOLD = textwrap.dedent(
    """
    import sys, time
    sys.path.insert(0, {scripts!r})
    import migration_lock
    from pathlib import Path
    with migration_lock.exclusive("migrator"):
        Path(sys.argv[1]).write_text("held")
        time.sleep(30)
    """
)


@pytest.mark.allow_real_subprocess  # an exclusive holder in a child process
def test_nested_store_writes_under_a_would_block_scope_proceed(tmp_path, monkeypatch):
    monkeypatch.setattr(migration_lock, "ENFORCE", False)
    script = tmp_path / "hold.py"
    script.write_text(HOLD.format(scripts=AGENT_SCRIPTS))
    ready = tmp_path / "ready"
    proc = subprocess.Popen(
        [sys.executable, str(script), str(ready)],
        env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
    )
    try:
        deadline = time.monotonic() + 10
        while not ready.exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        d = tmp_path / "backlog"
        d.mkdir()
        (d / "_machine_id").write_text("0ee2ec8d")
        with work_tracker_storage.backlog_lock(d, d / ".backlog.lock"):
            with work_tracker_storage.out_of_scope_lock(tmp_path / "oos", tmp_path / "oos.lock"):
                assert migration_lock._state.mode == "shared-unlocked"
    finally:
        proc.kill()
        proc.wait()
    assert_all_released()


# ── enforce paths (the shipped mode since stage 0b) ──────────────────────────


@pytest.fixture()
def exclusive_holder(tmp_path):
    script = tmp_path / "hold_ex.py"
    script.write_text(HOLD.format(scripts=AGENT_SCRIPTS))
    ready = tmp_path / "ready_ex"
    proc = subprocess.Popen(
        [sys.executable, str(script), str(ready)],
        env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
    )
    deadline = time.monotonic() + 10
    while not ready.exists():
        assert time.monotonic() < deadline and proc.poll() is None
        time.sleep(0.01)
    yield proc
    proc.kill()
    proc.wait()


def observations_file() -> Path:
    return migration_lock.observations_path()


def outcomes() -> list[tuple[str, str]]:
    import json

    p = observations_file()
    if not p.exists():
        return []
    return [(r["site"], r["outcome"]) for r in map(json.loads, p.read_text().splitlines())]


def assert_lock_footer(err: str, script: str, state: str) -> None:
    """The refusal's stderr ends with exactly one failure-contract footer."""
    lines = err.splitlines()
    assert lines[-2].startswith(f"[{script}] next: ")
    assert lines[-1] == f"[{script}] reason={state}"
    assert err.count("reason=") == 1
    assert err.count("next:") == 1
    assert "fallback=" not in err


@pytest.mark.allow_real_subprocess  # exclusive holder child
def test_enforce_dev_status_mutation_exits_75(exclusive_holder, monkeypatch, capsys):
    import work_tracker_impl

    monkeypatch.setattr(sys, "argv", ["work_tracker.py", "add", '{"id": "blocked-item", "summary": "x"}'])
    with pytest.raises(SystemExit) as ctx:
        work_tracker_impl.main()
    assert ctx.value.code == 75
    err = capsys.readouterr().err
    assert str(migration_lock.lock_path()) in err
    assert "Traceback" not in err
    assert err.splitlines()[0].startswith("[add] ")
    assert_lock_footer(err, "work_tracker", "migration-lock")


@pytest.mark.allow_real_subprocess  # runs the forwarder's real CLI process
def test_enforce_forwarder_dev_status_exits_75(exclusive_holder):
    proc = subprocess.run(
        [
            sys.executable,
            str(Path(AGENT_SCRIPTS) / "dev_status.py"),
            "add",
            '{"id": "blocked-item", "summary": "x"}',
        ],
        capture_output=True,
        text=True,
        check=False,
        env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
    )
    assert proc.returncode == 75
    assert str(migration_lock.lock_path()) in proc.stderr
    assert "Traceback" not in proc.stderr
    # The forwarder's own line still comes first: this ran through the alias,
    # not only through work_tracker.py.
    assert "is now work_tracker.py" in proc.stderr
    assert "reason=migration-lock" in proc.stderr


@pytest.mark.allow_real_subprocess  # exclusive holder child
def test_enforce_worker_approval_write_and_consume_refuse(exclusive_holder, home):
    import worker_policy

    with pytest.raises(migration_lock.MigrationLockBusy):
        worker_policy.write_approval(
            "atk-toy", "commit", "/w/root", worktree="/w/wt"
        )
    with pytest.raises(migration_lock.MigrationLockBusy):
        worker_policy.consume_approval("atk-toy", "commit", "/w/root")
    assert_all_released()


@pytest.mark.allow_real_subprocess  # exclusive holder child
def test_enforce_grill_write_exits_75(exclusive_holder, monkeypatch, capsys):
    import grill

    monkeypatch.setattr(sys, "argv", ["grill.py", "new", '{"topic": "blocked"}'])
    with pytest.raises(SystemExit) as ctx:
        grill.main()
    assert ctx.value.code == 75
    err = capsys.readouterr().err
    assert err.splitlines()[0].startswith("[grill] ")
    assert_lock_footer(err, "grill", "migration-lock")


@pytest.mark.allow_real_subprocess  # exclusive holder child
def test_enforce_grill_read_proceeds_when_the_data_dir_exists(
    exclusive_holder, monkeypatch, home, capsys
):
    # Every grill invocation ensures its data dir first; once the dir exists
    # that is not a write, so a read must not be refused during a migration.
    import grill

    agent_toolkit_paths.path_for("decisions").mkdir(parents=True)
    monkeypatch.setattr(sys, "argv", ["grill.py", "list"])
    grill.main()
    assert capsys.readouterr().err == ""
    assert outcomes() == []


@pytest.mark.allow_real_subprocess  # exclusive holder child
def test_enforce_adversarial_review_existing_data_dir_takes_no_scope(
    exclusive_holder, home
):
    import adversarial_review

    agent_toolkit_paths.path_for("decisions").mkdir(parents=True)
    adversarial_review.ensure_data_dir()
    assert outcomes() == []


@pytest.mark.allow_real_subprocess  # exclusive holder child
def test_enforce_registry_apply_exits_75_but_dry_run_works(exclusive_holder, monkeypatch, tmp_path, capsys):
    import decision_registry

    data = tmp_path / "grill"
    data.mkdir()
    monkeypatch.setattr(sys, "argv", ["decision_registry.py", "--data-dir", str(data), "--apply"])
    with pytest.raises(SystemExit) as ctx:
        decision_registry.main()
    assert ctx.value.code == 75
    err = capsys.readouterr().err
    assert err.splitlines()[0].startswith("[decision_registry] ")
    assert_lock_footer(err, "decision_registry", "migration-lock")
    monkeypatch.setattr(sys, "argv", ["decision_registry.py", "--data-dir", str(data)])
    decision_registry.main()  # dry run takes no scope, so it still runs


@pytest.mark.allow_real_subprocess  # exclusive holder child
def test_registry_apply_checks_the_old_store_inside_the_scope(
    exclusive_holder, monkeypatch, tmp_path
):
    """The unmigrated-store guard runs under the shared scope: while the
    installer's move holds the lock, --apply waits (75), never reads early."""
    import decision_registry

    data = tmp_path / "grill"
    (data / "vitals").mkdir(parents=True)
    monkeypatch.setattr(sys, "argv", ["decision_registry.py", "--data-dir", str(data), "--apply"])
    with pytest.raises(SystemExit) as ctx:
        decision_registry.main()
    assert ctx.value.code == 75


@pytest.mark.allow_real_subprocess  # exclusive holder child
def test_enforce_ticket_runner_exits_75(exclusive_holder, monkeypatch, tmp_path, capsys):
    import json

    import to_tickets_runner

    batch = tmp_path / "b.json"
    batch.write_text(json.dumps([{"id": "never-made", "summary": "x"}]))
    monkeypatch.setattr(sys, "argv", ["to_tickets_runner.py", "run", str(batch)])
    with pytest.raises(SystemExit) as ctx:
        to_tickets_runner.main()
    assert ctx.value.code == 75
    err = capsys.readouterr().err
    assert err.splitlines()[0].startswith("[to-tickets] ")
    assert_lock_footer(err, "to_tickets_runner", "migration-lock")


@pytest.mark.allow_real_subprocess  # exclusive holder child
def test_enforce_cited_by_lock_refusal_exits_75(exclusive_holder, monkeypatch, tmp_path, capsys):
    import work_tracker_impl

    monkeypatch.setattr(sys, "argv", ["work_tracker.py", "cited-by", str(tmp_path / "nope")])
    with pytest.raises(SystemExit) as ctx:
        work_tracker_impl.main()
    assert ctx.value.code == 75
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines()[0].startswith("[cited-by] ")
    assert_lock_footer(captured.err, "work_tracker", "migration-lock")


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_lock_unusable_footer_end_to_end(tmp_path, monkeypatch, capsys):
    import work_tracker_impl

    lock_dir = tmp_path / "state" / "agent-toolkit"
    lock_dir.mkdir(parents=True)
    lock_dir.chmod(0o555)
    try:
        monkeypatch.setattr(sys, "argv", ["work_tracker.py", "add", '{"id": "blocked-item", "summary": "x"}'])
        with pytest.raises(SystemExit) as ctx:
            work_tracker_impl.main()
    finally:
        lock_dir.chmod(0o755)
    assert ctx.value.code == 75
    err = capsys.readouterr().err
    assert err.splitlines()[0].startswith("[add] ")
    assert_lock_footer(err, "work_tracker", "lock-unusable")


@pytest.mark.allow_real_subprocess  # exclusive holder child
def test_enforce_telemetry_skips_and_observes_without_breaking_callers(
    exclusive_holder, monkeypatch, tmp_path, home, capsys
):
    import cli_common
    import guard_rails
    import herdr_queue_runner
    import llm_backends

    audit = agent_toolkit_paths.path_for("guard-rail-log")
    guard_rails._audit_verdict("claude", None, guard_rails.Verdict("allow"))
    assert not audit.exists()

    backend = tmp_path / "backend.jsonl"
    monkeypatch.setattr(llm_backends, "_backend_call_log_path", lambda: backend)
    llm_backends._log_backend_call("codex", None, "ok", 0.1, 10)
    assert not backend.exists()

    cli_common._append_timing_record({"x": 1})

    herdr_queue_runner._append_launch_record(
        kind="worker",
        slug="atk-test",
        model=None,
        agent="atk-test",
        pane="p",
        tab="t",
    )
    assert not herdr_queue_runner.launch_log_file().exists()

    assert ("guard-rail-log", "refused-telemetry") in outcomes()
    assert ("backend-log", "refused-telemetry") in outcomes()
    assert ("timing-log", "refused-telemetry") in outcomes()
    assert ("launch-log", "refused-telemetry") in outcomes()
    assert capsys.readouterr().err == ""


@pytest.mark.allow_real_subprocess  # exclusive holder child
def test_observe_mode_machine_id_creation_under_a_migration_records_and_proceeds(
    exclusive_holder, tmp_path, monkeypatch
):
    monkeypatch.setattr(migration_lock, "ENFORCE", False)
    d = tmp_path / "backlog"
    created = work_tracker_storage.machine_id(d / "_machine_id", d)
    assert (d / "_machine_id").read_text() == created
    assert ("machine-id", "would-block") in outcomes()


# ── scope boundaries ─────────────────────────────────────────────────────────


def test_registry_apply_reads_inside_the_scope_and_dry_run_outside(monkeypatch, tmp_path):
    import grill
    import decision_registry

    depths: list[int] = []
    real = grill.scan_sessions

    def spy(*a, **k):
        depths.append(migration_lock._depth())
        return real(*a, **k)

    monkeypatch.setattr(grill, "scan_sessions", spy)
    data = tmp_path / "grill"
    data.mkdir()
    monkeypatch.setattr(sys, "argv", ["decision_registry.py", "--data-dir", str(data), "--apply"])
    decision_registry.main()
    monkeypatch.setattr(sys, "argv", ["decision_registry.py", "--data-dir", str(data)])
    decision_registry.main()
    assert depths == [1, 0]


def test_ticket_batch_holds_one_scope_through_state_deletion(monkeypatch, tmp_path, home):
    import json

    import to_tickets_runner

    seen: list[int] = []
    real = to_tickets_runner.delete_state

    def spy(*a, **k):
        seen.append(migration_lock._depth())
        return real(*a, **k)

    monkeypatch.setattr(to_tickets_runner, "delete_state", spy)
    batch = tmp_path / "b.json"
    batch.write_text(json.dumps([{"id": "one-ticket", "summary": "x"}]))
    to_tickets_runner.run_batch(batch)
    assert seen and all(depth >= 1 for depth in seen)
    assert_all_released()


def test_grill_and_adversarial_review_directory_creation_take_a_scope(
    monkeypatch, tmp_path, home
):
    import grill
    import adversarial_review

    sites: list[str] = []
    real = migration_lock.shared

    def spy(site, **kw):
        sites.append(site)
        return real(site, **kw)

    monkeypatch.setattr(migration_lock, "shared", spy)
    grill.ensure_data_dir(tmp_path / "g")
    adversarial_review.ensure_data_dir()
    assert sites == ["grill", "decisions"]


def test_work_tracker_mutation_writes_inside_the_migration_scope(tmp_path, monkeypatch):
    # work_tracker_mutation writes through work_tracker_storage (TOOLKIT_DATA_VIA);
    # prove a real mutation's save happens inside the scope.
    import work_tracker_mutation

    d = tmp_path / "backlog"
    d.mkdir()
    (d / "_machine_id").write_text("0ee2ec8d")
    depths: list[int] = []
    real_save = work_tracker_storage.save_items

    def spy(*a, **k):
        depths.append(migration_lock._depth())
        return real_save(*a, **k)

    monkeypatch.setattr(work_tracker_storage, "save_items", spy)
    work_tracker_mutation.add_item(
        work_tracker_mutation.NewItemRequest(id="scoped-item", summary="s"),
        items_path=d / "items.json",
    )
    assert depths and all(depth >= 1 for depth in depths)
    assert_all_released()


@pytest.mark.allow_real_subprocess  # exclusive holder child
def test_enforce_foreman_authority_and_queue_writes_exit_75(
    exclusive_holder, monkeypatch, home, capsys
):
    # foreman_authority (grant) and foreman_queue (park ledger) are writers:
    # through the runner's CLI, each refuses with 75 and writes nothing.
    import foreman_authority
    import foreman_queue
    import herdr_queue_runner

    root = home / "repo"
    monkeypatch.setattr(
        foreman_authority,
        "resolve_cli_repo_path",
        lambda path: (root, None) if path == str(root) else (None, "unresolved"),
    )
    runner = ["herdr_queue_runner.py"]
    for argv, written in (
        (
            ["authority", "grant", "--run", "r", "--repo", str(root),
             "--actions", "merge", "--expires", "2099-01-01T00:00:00+00:00",
             "--cost-cap-total", "5"],
            foreman_authority.record_path("r"),
        ),
        (
            ["park", "--run", "r", "--slug", "s", "--reason", "x"],
            foreman_queue.ledger_path("r"),
        ),
    ):
        monkeypatch.setattr(sys, "argv", [*runner, *argv])
        with pytest.raises(SystemExit) as ctx:
            herdr_queue_runner.main()
        assert ctx.value.code == 75, argv
        assert not written.exists()
        err = capsys.readouterr().err
        assert str(migration_lock.lock_path()) in err
        assert "Traceback" not in err
        assert err.splitlines()[0].startswith("[herdr_queue_runner] ")
        assert_lock_footer(err, "herdr_queue_runner", "migration-lock")


@pytest.mark.allow_real_subprocess  # exclusive holder child
def test_enforce_foreman_queue_coordinator_write(exclusive_holder, monkeypatch, tmp_path):
    """The coordinator file is a foreman_queue write like the park ledger."""
    import foreman_queue

    foreman = tmp_path / "foreman"
    foreman.mkdir()
    monkeypatch.setattr(foreman_queue, "foreman_dir", lambda: foreman)
    with pytest.raises(migration_lock.MigrationLockBusy):
        foreman_queue.record_coordinator("run-a", "s-1")
    assert not (foreman / "run-a-coordinator.json").exists()


@pytest.mark.allow_real_subprocess  # exclusive holder child
def test_foreman_land_deletion_takes_the_migration_scope(exclusive_holder, tmp_path):
    """foreman_land deletes its foreman artifacts under the migration scope:
    while the installer's move holds the exclusive lock, the shared scope
    refuses (MigrationLockBusy) and deletes nothing."""
    import foreman_land

    target = tmp_path / "atk-x-digest.json"
    target.write_text("{}\n", encoding="utf-8")
    with pytest.raises(migration_lock.MigrationLockBusy):
        foreman_land._delete_files_under_lock([target])
    assert target.exists()
