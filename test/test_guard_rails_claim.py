#!/usr/bin/env python3
"""guard_rails.py's claim check (R4): a write pointing at an in-progress
item — its exact related_files path, or a worktree whose branch is the item
slug — is denied unless the calling session holds an active claim on it.

Session identity is monkeypatched at guard_rails._session_identity in the
end-to-end tests (the real ancestor walk gets dedicated subprocess tests);
every store is a throwaway injected as ``LocalClaimLookup(store_path=...)``
— no monkeypatching of the store read, which now lives in
backlog_claim_lookup.py.
"""

import io
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "agent-scripts"))

import guard_rails  # noqa: E402
import worker_policy  # noqa: E402
from backlog_claim_lookup import ClaimInfo, LocalClaimLookup  # noqa: E402
import pytest  # noqa: E402

pytestmark = pytest.mark.allow_real_subprocess  # git in tmp_path; /proc reads


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _init_repo(path: Path, branch: str = "develop") -> Path:
    path.mkdir(parents=True)
    _git("init", "-q", "-b", branch, cwd=path)
    _git("config", "user.email", "t@example.invalid", cwd=path)
    _git("config", "user.name", "t", cwd=path)
    # Disable git's background maintenance -- it can create/remove a
    # maintenance.lock file well after commit returns. Confirmed live in CI
    # (2026-09-18) racing an explicit shutil.rmtree() teardown elsewhere in
    # this repo (test_bundle_drift_check.py); this repo's own tests use
    # pytest's tmp_path here instead, so the same immediate race is less
    # likely, but the config costs nothing and removes the class of risk.
    _git("config", "gc.auto", "0", cwd=path)
    _git("config", "maintenance.auto", "false", cwd=path)
    (path / "tracked.txt").write_text("x\n")
    _git("add", "tracked.txt", cwd=path)
    _git("commit", "-qm", "init", cwd=path)
    return path


def _worktree(repo: Path, path: Path, slug: str) -> Path:
    _git("worktree", "add", "-q", str(path), "-b", slug, cwd=repo)
    return path


def _item(
    slug: str,
    related: list[str],
    claim: dict | None,
    status: str = "in-progress",
) -> dict:
    return {
        "id": slug,
        "status": status,
        "related_files": [{"path": p} for p in related],
        "claimed_by": claim,
    }


def _claim(
    owner_pid: int,
    machine: str | None = None,
    minutes_ago: int = 0,
    harness: str = "pi",
) -> dict:
    import work_tracker_impl

    now = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "harness": harness,
        "machine_id": machine if machine is not None else work_tracker_impl.machine_id(),
        "pid": owner_pid,  # realistic: the short-lived child is the same live process
        "owner_pid": owner_pid,
        "claimed_at": stamp,
        "last_active": stamp,
    }


_SLEEPERS: list[subprocess.Popen] = []


def _spawn_sleeper() -> int:
    """A live process whose PID is guaranteed not to be in this test's
    ancestor chain, for foreign-claim and dead-claim scenarios."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _SLEEPERS.append(proc)
    return proc.pid


def _kill(pid: int) -> None:
    for proc in list(_SLEEPERS):
        if proc.pid == pid:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            _SLEEPERS.remove(proc)


def teardown_module(module) -> None:
    for proc in _SLEEPERS:
        proc.kill()
        proc.wait(timeout=5)
    _SLEEPERS.clear()


# ── unit: claim-activity semantics ─────────────────────────────────────────


class TestClaimIsActive:
    def test_same_machine_live_owner_in_chain_is_active(self) -> None:
        import work_tracker_impl

        claim = _claim(owner_pid=os.getpid(), minutes_ago=600)
        assert guard_rails._claim_is_active(ClaimInfo.from_dict(
            claim),
            current_machine=work_tracker_impl.machine_id(),
            owner_pid=os.getpid(),
            chain=[os.getpid()],
        )

    def test_same_machine_live_owner_despite_old_last_active(self) -> None:
        """Liveness, not TTL, governs same-machine claims: a session working
        longer than DEVSTATUS_CLAIM_TTL_SECONDS must not be locked out."""
        import work_tracker_impl

        claim = _claim(owner_pid=os.getpid(), minutes_ago=10_000)
        assert guard_rails._claim_is_active(ClaimInfo.from_dict(
            claim),
            current_machine=work_tracker_impl.machine_id(),
            owner_pid=os.getpid(),
            chain=[os.getpid()],
        )

    def test_same_machine_dead_owner_is_not_active(self) -> None:
        import work_tracker_impl

        sleeper = _spawn_sleeper()
        _kill(sleeper)
        claim = _claim(owner_pid=sleeper, minutes_ago=0)
        assert not guard_rails._claim_is_active(ClaimInfo.from_dict(
            claim),
            current_machine=work_tracker_impl.machine_id(),
            owner_pid=os.getpid(),
            chain=[os.getpid()],
        )

    def test_owner_recorded_but_dead_means_not_active_even_with_live_pid(
        self,
    ) -> None:
        """An owner PID recorded in the claim decides; no fallback to a
        possibly-reused child pid while an owner exists."""
        import work_tracker_impl

        sleeper = _spawn_sleeper()
        _kill(sleeper)
        claim = _claim(owner_pid=sleeper, minutes_ago=0)
        assert not guard_rails._claim_is_active(ClaimInfo.from_dict(
            claim),
            current_machine=work_tracker_impl.machine_id(),
            owner_pid=os.getpid(),
            chain=[os.getpid()],
        )

    def test_same_machine_live_owner_not_in_chain_is_foreign(self) -> None:
        import work_tracker_impl

        foreign = _spawn_sleeper()
        try:
            claim = _claim(owner_pid=foreign, minutes_ago=0)
            assert not guard_rails._claim_is_active(ClaimInfo.from_dict(
                claim),
                current_machine=work_tracker_impl.machine_id(),
                owner_pid=os.getpid(),
                chain=[os.getpid()],
            )
        finally:
            _kill(foreign)

    def test_foreign_machine_is_never_this_session(self) -> None:
        """A claim from another machine can never be this session's claim,
        whatever its TTL says — the TTL only governs whether work_tracker's
        start may take it over, not whether the guard grants a write."""
        import work_tracker_impl

        within = _claim(owner_pid=os.getpid(), machine="ffffffff", minutes_ago=5)
        past = _claim(owner_pid=os.getpid(), machine="ffffffff", minutes_ago=600)
        machine = work_tracker_impl.machine_id()
        for claim in (within, past):
            assert not guard_rails._claim_is_active(ClaimInfo.from_dict(
                claim), current_machine=machine, owner_pid=os.getpid(), chain=[]
            )

    def test_missing_or_malformed_claim_is_not_active(self) -> None:
        import work_tracker_impl

        machine = work_tracker_impl.machine_id()
        assert not guard_rails._claim_is_active(ClaimInfo.from_dict(
            None), current_machine=machine, owner_pid=os.getpid(), chain=[]
        )
        assert not guard_rails._claim_is_active(ClaimInfo.from_dict(
            {"harness": "pi"}),  # no machine_id, no pids
            current_machine=machine,
            owner_pid=os.getpid(),
            chain=[],
        )


# ── end-to-end through evaluate(), store via monkeypatched path ────────────


@pytest.fixture()
def repo_pair(tmp_path: Path) -> dict:
    repo = _init_repo(tmp_path / "proj")
    wt = _worktree(repo, tmp_path / "proj-demo-slug", "demo-slug")
    return {"repo": repo, "wt": wt}


@pytest.fixture()
def store(tmp_path: Path) -> Path:
    path = tmp_path / "store" / "items.json"
    return path


def _set_store(store: Path, items: list[dict]) -> None:
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(json.dumps({"items": items}))


_MACHINE = ""
_OWN_OWNER = -1


@pytest.fixture(autouse=True)
def _pin_identity_constants() -> None:
    global _MACHINE, _OWN_OWNER
    import work_tracker_impl

    _MACHINE = work_tracker_impl.machine_id()
    _OWN_OWNER = os.getpid()


@pytest.fixture()
def as_foreign_session(monkeypatch: pytest.MonkeyPatch) -> int:
    """Make the guard see this test process as a different session: a live
    foreign owner PID nowhere in the walked chain."""
    foreign = _spawn_sleeper()

    def identity() -> tuple[str, int, list[int]]:
        return (_MACHINE, _OWN_OWNER, [_OWN_OWNER])

    monkeypatch.setattr(guard_rails, "_session_identity", identity)
    try:
        yield foreign
    finally:
        _kill(foreign)


@pytest.fixture()
def as_own_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """The guard's own-session identity, pinned to this test process."""

    def identity() -> tuple[str, int, list[int]]:
        return (_MACHINE, _OWN_OWNER, [_OWN_OWNER])

    monkeypatch.setattr(guard_rails, "_session_identity", identity)


class TestClaimEnforcementEndToEnd:
    def test_no_in_progress_item_allows(self, repo_pair, store) -> None:
        repo = repo_pair["repo"]
        _set_store(
            store,
            [_item("demo-slug", [str(repo / "tracked.txt")], None, status="open")],
        )
        assert _write(repo / "tracked.txt", store).decision == "allow"

    def test_exact_related_path_unclaimed_denied(self, repo_pair, store) -> None:
        repo = repo_pair["repo"]
        _set_store(store, [_item("demo-slug", [str(repo / "tracked.txt")], None)])
        verdict = _write(repo / "tracked.txt", store)
        assert verdict.decision == "deny"
        assert "demo-slug" in verdict.reason
        assert "work_tracker.py start" in verdict.reason

    def test_exact_related_path_dead_claim_denied(
        self, repo_pair, store, as_own_session
    ) -> None:
        sleeper = _spawn_sleeper()
        _kill(sleeper)
        repo = repo_pair["repo"]
        _set_store(
            store, [_item("demo-slug", [str(repo / "tracked.txt")], _claim(sleeper))]
        )
        verdict = _write(repo / "tracked.txt", store)
        assert verdict.decision == "deny"
        assert "work_tracker.py start" in verdict.reason
        assert "--force" not in verdict.reason

    def test_exact_related_path_foreign_live_claim_denied(
        self, repo_pair, store, as_foreign_session
    ) -> None:
        repo = repo_pair["repo"]
        _set_store(
            store,
            [
                _item(
                    "demo-slug",
                    [str(repo / "tracked.txt")],
                    _claim(as_foreign_session),
                )
            ],
        )
        verdict = _write(repo / "tracked.txt", store)
        assert verdict.decision == "deny"
        assert "demo-slug" in verdict.reason
        assert "--force" not in verdict.reason

    def test_exact_related_path_foreign_machine_claim_within_ttl_denied(
        self, repo_pair, store, as_own_session
    ) -> None:
        """A cross-machine claim is never this session's, even inside the
        TTL, and its holder may well be alive elsewhere — so the reason
        points at a human decision, not at --force."""
        repo = repo_pair["repo"]
        _set_store(
            store,
            [
                _item(
                    "demo-slug",
                    [str(repo / "tracked.txt")],
                    _claim(owner_pid=os.getpid(), machine="ffffffff"),
                )
            ],
        )
        verdict = _write(repo / "tracked.txt", store)
        assert verdict.decision == "deny"
        assert "--force" not in verdict.reason

    def test_unrelated_path_allowed_even_when_item_unclaimed(
        self, repo_pair, store
    ) -> None:
        repo = repo_pair["repo"]
        _set_store(store, [_item("demo-slug", [str(repo / "tracked.txt")], None)])
        assert _write(repo / "unrelated.txt", store).decision == "allow"

    def test_related_files_directory_prefix_must_not_widen(
        self, repo_pair, store, as_own_session
    ) -> None:
        """An unclaimed item pointing at one file must not block writes to
        its siblings, even in the same directory."""
        repo = repo_pair["repo"]
        _set_store(store, [_item("demo-slug", [str(repo / "tracked.txt")], None)])
        (repo / "sibling.txt").write_text("y\n")
        assert _write(repo / "sibling.txt", store).decision == "allow"

    def test_own_live_claim_exact_path_allowed(
        self, repo_pair, store, as_own_session
    ) -> None:
        repo = repo_pair["repo"]
        _set_store(
            store,
            [_item("demo-slug", [str(repo / "tracked.txt")], _claim(_OWN_OWNER))],
        )
        assert _write(repo / "tracked.txt", store).decision == "allow"

    def test_own_live_claim_in_slug_worktree_allowed(
        self, repo_pair, store, as_own_session
    ) -> None:
        """The slug-named worktree rule: the whole worktree belongs to the
        item, so any file inside it is allowed for the claim holder."""
        _set_store(store, [_item("demo-slug", [], _claim(_OWN_OWNER))])
        assert _write(repo_pair["wt"] / "new-file.txt", store).decision == "allow"

    def test_foreign_session_in_slug_worktree_denied(
        self, repo_pair, store, as_foreign_session
    ) -> None:
        _set_store(store, [_item("demo-slug", [], _claim(as_foreign_session))])
        assert _write(repo_pair["wt"] / "new-file.txt", store).decision == "deny"

    def test_unclaimed_item_in_slug_worktree_denied(self, repo_pair, store) -> None:
        _set_store(store, [_item("demo-slug", [], None)])
        assert _write(repo_pair["wt"] / "new-file.txt", store).decision == "deny"

    def test_own_claim_elsewhere_does_not_rescue_another_items_worktree(
        self, repo_pair, store, as_own_session
    ) -> None:
        """Holding a claim on item A must not let you write into the
        slug-named worktree of a different in-progress item."""
        _set_store(
            store,
            [
                _item("my-item", [], _claim(_OWN_OWNER)),
                _item("demo-slug", [], None),
            ],
        )
        assert _write(repo_pair["wt"] / "new-file.txt", store).decision == "deny"

    def test_r2_protected_main_checkout_still_denies_regardless_of_claim(
        self, tmp_path, store, as_own_session
    ) -> None:
        repo = _init_repo(tmp_path / "proj-main", branch="main")
        _set_store(
            store,
            [_item("demo-slug", [str(repo / "tracked.txt")], _claim(_OWN_OWNER))],
        )
        verdict = _write(repo / "tracked.txt", store)
        assert verdict.decision == "deny"
        assert "worktree" in verdict.reason  # R2's message, not the claim's

    def test_corrupt_store_fails_open(self, repo_pair, store) -> None:
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text("{not json")
        assert _write(repo_pair["repo"] / "tracked.txt", store).decision == "allow"


class TestWorkerStartCheck:
    def _worker_env(
        self, monkeypatch: pytest.MonkeyPatch, root: Path, slug: str = "demo-slug"
    ) -> None:
        monkeypatch.setenv("AGENT_TOOLKIT_WORKER", slug)
        monkeypatch.setenv("AGENT_TOOLKIT_WORKER_ROOT", str(root))

    @pytest.mark.regression(
        "worker-open-item-edit-allowed",
        "AssertionError: assert 'allow' == 'deny'",
    )
    def test_open_item_denies_in_repo_edit_until_started(
        self, repo_pair, store, monkeypatch, as_own_session
    ) -> None:
        wt = repo_pair["wt"]
        self._worker_env(monkeypatch, wt)
        _set_store(store, [_item("demo-slug", [], None, status="open")])
        verdict = _write(wt / "new-file.txt", store)
        assert verdict.decision == "deny"
        assert verdict.rule == "worker-item-not-in-progress"
        assert "demo-slug" in verdict.reason
        assert "work_tracker.py start demo-slug" in verdict.reason

        _set_store(store, [_item("demo-slug", [], _claim(_OWN_OWNER))])
        assert _write(wt / "new-file.txt", store).decision == "allow"

    @pytest.mark.regression(
        "worker-missing-status-allowed",
        "AssertionError: assert 'allow' == 'deny'",
    )
    def test_missing_or_unreadable_status_denies_worker(
        self, repo_pair, store, monkeypatch
    ) -> None:
        wt = repo_pair["wt"]
        self._worker_env(monkeypatch, wt)
        assert _write(wt / "new-file.txt", store).decision == "deny"

        _set_store(store, [_item("other-slug", [], None, status="in-progress")])
        verdict = _write(wt / "new-file.txt", store)
        assert verdict.decision == "deny"
        assert verdict.rule == "worker-item-not-in-progress"

        store.write_text("{not json")
        assert _write(wt / "new-file.txt", store).decision == "deny"

    @pytest.mark.regression(
        "worker-open-item-scoped-in-repo",
        "AssertionError: assert 'allow' == 'deny'",
    )
    def test_open_item_check_is_scoped_to_in_repo_writes(
        self, tmp_path, repo_pair, store, monkeypatch
    ) -> None:
        wt = repo_pair["wt"]
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        monkeypatch.setattr(worker_policy, "_temp_roots", lambda: (str(scratch),))
        self._worker_env(monkeypatch, wt)
        _set_store(store, [_item("demo-slug", [], None, status="open")])
        inside = _write(wt / "new-file.txt", store)
        assert inside.decision == "deny"
        assert inside.rule == "worker-item-not-in-progress"

        outside_req = guard_rails.Request(
            tool="write", cwd=str(wt), path=str(tmp_path / "outside" / "notes.md")
        )
        outside = guard_rails.evaluate(
            outside_req, LocalClaimLookup(store_path=store)
        )
        assert outside.decision == "deny"
        assert outside.rule == "worker-approval-needed-outside-write"

    def test_start_check_shares_one_repo_probe_per_directory(
        self, tmp_path, repo_pair, store, monkeypatch
    ) -> None:
        wt = repo_pair["wt"]
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        monkeypatch.setattr(worker_policy, "_temp_roots", lambda: (str(scratch),))
        self._worker_env(monkeypatch, wt)
        _set_store(store, [_item("demo-slug", [], None, status="open")])
        repo_common = guard_rails.common_dir_of(str(wt))
        calls: list[str] = []

        def flaky_common_dir_of(directory: str) -> str | None:
            calls.append(directory)
            return repo_common if len(calls) <= 2 else None

        monkeypatch.setattr(guard_rails, "common_dir_of", flaky_common_dir_of)
        verdict = guard_rails._evaluate_worker(
            guard_rails.Request("write", str(wt), str(wt / "new-file.txt")),
            "demo-slug",
            LocalClaimLookup(store_path=store),
        )
        assert verdict is not None
        assert verdict.rule == "worker-item-not-in-progress"
        assert len(calls) == 1

    def test_multi_path_denial_preserves_approval_for_retry(
        self, tmp_path, repo_pair, store, monkeypatch, as_own_session
    ) -> None:
        wt = repo_pair["wt"]
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        monkeypatch.setattr(worker_policy, "_temp_roots", lambda: (str(scratch),))
        self._worker_env(monkeypatch, wt)
        _set_store(store, [_item("demo-slug", [], None, status="open")])
        outside = tmp_path / "elsewhere" / "notes.md"
        worker_policy.write_approval("demo-slug", "outside-write", str(wt))
        approval = worker_policy.approvals_dir("demo-slug") / "outside-write.json"
        try:
            req = guard_rails.Request(
                tool="write",
                cwd=str(wt),
                path=str(outside),
                paths=(str(outside), str(wt / "new-file.txt")),
            )
            verdict = guard_rails.evaluate(req, LocalClaimLookup(store_path=store))
            assert verdict.decision == "deny"
            assert verdict.rule == "worker-item-not-in-progress"
            assert approval.exists()

            _set_store(store, [_item("demo-slug", [], _claim(_OWN_OWNER))])
            retry = guard_rails.evaluate(req, LocalClaimLookup(store_path=store))
            assert retry.decision == "allow", retry.reason
            assert not approval.exists()
        finally:
            approval.unlink(missing_ok=True)


# ── per-worktree provenance marker (atk-guardrail-mutation-authority) ──────


class TestWorktreeProvenanceMarker:
    """The marker attributes a worktree to its item even when the branch name
    no longer says so — and a LIVE marker decides attribution alone, which is
    what keeps concurrent same-repo items from false-denying each other."""

    def test_renamed_branch_still_attributed_via_marker(
        self, repo_pair, store, as_own_session
    ) -> None:
        """Branch renamed off the slug: branch==slug is gone; only the
        marker keeps the worktree protected. Unclaimed -> deny, own claim ->
        allow."""
        wt = repo_pair["wt"]
        _git("branch", "-m", "renamed-elsewhere", cwd=wt)
        _stamp_marker(wt, "demo-slug")
        _set_store(store, [_item("demo-slug", [], None)])
        assert _write(wt / "new-file.txt", store).decision == "deny"
        _set_store(store, [_item("demo-slug", [], _claim(_OWN_OWNER))])
        assert _write(wt / "new-file.txt", store).decision == "allow"

    def test_live_marker_decides_and_branch_cannot_double_attribute(
        self, repo_pair, store, as_own_session
    ) -> None:
        """Worktree marked for in-progress item-a, branch re-tagged to
        in-progress item-b's slug: the live marker wins, so the write points
        ONLY at item-a. Holding item-b's claim does not rescue a write into
        item-a's marked worktree (true-positive denial), and the old
        every-pointed-item claim rule cannot deny an item-a holder via
        item-b double-attribution."""
        repo, wt = repo_pair["repo"], repo_pair["wt"]
        wt_b = repo.parent / "proj-item-b"
        _git("worktree", "add", "-q", str(wt_b), "-b", "item-b-branch", cwd=repo)
        _stamp_marker(wt_b, "item-b")
        _stamp_marker(wt, "item-a")
        _git("branch", "-m", "item-b", cwd=wt)
        _set_store(
            store,
            [
                _item("item-a", [], None),
                _item("item-b", [], _claim(_OWN_OWNER)),
            ],
        )
        verdict = _write(wt / "new-file.txt", store)
        assert verdict.decision == "deny"
        assert "item-a" in verdict.reason
        # Holding item-a's claim while item-b is unclaimed allows writing to wt
        # (no double-attribution to item-b).
        _set_store(
            store,
            [
                _item("item-a", [], _claim(_OWN_OWNER)),
                _item("item-b", [], None),
            ],
        )
        assert _write(wt / "new-file.txt", store).decision == "allow"
        # …and the same session writing in item-b's own worktree is allowed:
        # item-b's worktree has no marker naming item-a, so no double-attribution.
        _set_store(
            store,
            [
                _item("item-a", [], _claim(_OWN_OWNER)),
                _item("item-b", [], _claim(_OWN_OWNER)),
            ],
        )
        assert _write(wt_b / "other.txt", store).decision == "allow"

    def test_stale_marker_falls_back_to_branch(
        self, repo_pair, store, as_own_session
    ) -> None:
        """Marker names an item that is no longer in progress (completed,
        worktree kept): attribution falls back to branch==slug so a later
        slug-matched worktree is never silently un-attributed."""
        wt = repo_pair["wt"]
        _stamp_marker(wt, "gone-item")
        _set_store(
            store,
            [
                _item("demo-slug", [], _claim(_OWN_OWNER)),
                _item("gone-item", [], None, status="done"),
            ],
        )
        assert _write(wt / "new-file.txt", store).decision == "allow"

    def test_two_same_repo_items_no_false_denial_via_repo_identity(
        self, repo_pair, store, as_own_session
    ) -> None:
        """Regression for the rejected common_dir-widening idea: item-b
        shares the repository and is unclaimed, but item-a's marked,
        claimed worktree must stay writable for its own holder."""
        wt = repo_pair["wt"]
        _stamp_marker(wt, "demo-slug")
        _set_store(
            store,
            [
                _item("demo-slug", [], _claim(_OWN_OWNER)),
                _item("other-slug", [str(repo_pair["repo"] / "tracked.txt")], None),
            ],
        )
        assert _write(wt / "new-file.txt", store).decision == "allow"


def _stamp_marker(worktree: Path, slug: str) -> None:
    import worktree_provenance

    assert worktree_provenance.write_marker(worktree, slug) is True


def _write(path: Path, store: Path) -> guard_rails.Verdict:
    path.parent.mkdir(parents=True, exist_ok=True)
    return guard_rails.evaluate(
        guard_rails.Request(
            tool="write", cwd=str(path.parent), path=str(path), command=""
        ),
        LocalClaimLookup(store_path=store),
    )


# ── the real ancestor walk, end to end through a spawned guard ─────────────


class TestRealSessionIdentity:
    def _spawn_guard(self, args: list[str], store: Path) -> str:
        script = Path(guard_rails.__file__).resolve()
        env = dict(os.environ)
        env["GUARD_RAILS_STORE"] = str(store)
        out = subprocess.run(
            [sys.executable, str(script), *args],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        return out.stdout

    def test_spawned_guard_resolves_this_test_as_owner(self, repo_pair, store) -> None:
        """No monkeypatching: claim this test process (a live owner), then
        spawn guard_rails.py the way a hook would. The guard's real ancestor
        walk must land on the same owner and allow the write."""
        repo = repo_pair["repo"]
        _set_store(
            store,
            [
                _item(
                    "demo-slug",
                    [str(repo / "tracked.txt")],
                    _claim(os.getpid()),
                )
            ],
        )
        out = self._spawn_guard(
            [
                "--tool",
                "write",
                "--cwd",
                str(repo),
                "--path",
                str(repo / "tracked.txt"),
            ],
            store,
        )
        assert json.loads(out)["decision"] == "allow"

    def test_spawned_guard_denies_a_foreign_claim(self, repo_pair, store) -> None:
        foreign = _spawn_sleeper()
        try:
            repo = repo_pair["repo"]
            _set_store(
                store,
                [_item("demo-slug", [str(repo / "tracked.txt")], _claim(foreign))],
            )
            out = self._spawn_guard(
                [
                    "--tool",
                    "write",
                    "--cwd",
                    str(repo),
                    "--path",
                    str(repo / "tracked.txt"),
                ],
                store,
            )
            assert json.loads(out)["decision"] == "deny"
        finally:
            _kill(foreign)


class TestMultiPathPatchClaim:
    """A Copilot ``apply_patch`` naming several paths is one write tool call:
    any path pointing at an in-progress item this session does not hold decides
    the whole call. Driven in process through ``main()`` -- the pre-change tree
    parses no apply_patch at all, so it allows and exits 0."""

    def _run(
        self, payload: dict, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[int, str, str]:
        monkeypatch.setenv("GUARD_RAILS_STORE", str(store))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))):
            with mock.patch.object(sys, "stdout", out):
                with mock.patch.object(sys, "stderr", err):
                    code = guard_rails.main(["--harness", "copilot"])
        return code, out.getvalue(), err.getvalue()

    @pytest.mark.regression(
        "copilot-apply-patch-claim-deny",
        "assert 0 == 2",
    )
    def test_a_later_related_path_denies_the_patch(
        self, repo_pair, store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = repo_pair["repo"]
        _set_store(store, [_item("demo-slug", [str(repo / "tracked.txt")], None)])
        body = (
            "*** Begin Patch\n"
            f"*** Update File: {repo / 'other.txt'}\n@@\n-a\n+b\n"
            f"*** Update File: {repo / 'tracked.txt'}\n@@\n-a\n+b\n"
            "*** End Patch"
        )
        code, out, err = self._run(
            {
                "toolName": "apply_patch",
                "toolArgs": json.dumps(body),
                "cwd": str(repo),
            },
            store,
            monkeypatch,
        )
        assert code == 2, (out, err)
        assert "demo-slug" in err


class TestBrokenMachineId:
    def test_broken_machine_id_denies_instead_of_crashing(
        self, repo_pair, store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import work_tracker_storage

        def broken() -> tuple[str, int, list[int]]:
            raise work_tracker_storage.MachineIdError(
                "invalid machine id in /x/_machine_id", Path("/x/_machine_id")
            )

        monkeypatch.setattr(guard_rails, "_session_identity", broken)
        repo = repo_pair["repo"]
        _set_store(store, [_item("demo-slug", [str(repo / "tracked.txt")], None)])
        verdict = _write(repo / "tracked.txt", store)
        assert verdict.decision == "deny"
        assert verdict.rule == "machine-id"
        assert "machine-id --repair" in verdict.reason


class TestMigrationLockDuringIdentity:
    def test_refused_identity_creation_denies_instead_of_crashing(
        self, repo_pair, store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import migration_lock

        def busy() -> tuple[str, int, list[int]]:
            raise migration_lock.MigrationLockBusy(
                "migration lock held",
                state=migration_lock.failure_contract.SharedState.MIGRATION_LOCK,
            )

        monkeypatch.setattr(guard_rails, "_session_identity", busy)
        repo = repo_pair["repo"]
        _set_store(store, [_item("demo-slug", [str(repo / "tracked.txt")], None)])
        verdict = _write(repo / "tracked.txt", store)
        assert verdict.decision == "deny"
        assert verdict.rule == "migration-lock"
