"""Tests for foreman_queue.py: picking an unattended run's next items.

The READY bucket and the backlog lookup are patched at their module seams
(``ready_records``, ``resolve_backlog_item``), and repository resolution
(a git subprocess the sandbox blocks) is patched to a temp directory laid out
like this repo: ``agent-scripts/<module>.py`` plus ``test/test_<module>*.py``.
The park ledger is real files under a temp foreman directory.
"""

import json
import shlex
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402, F401

import foreman_queue  # noqa: E402
import herdr_queue_runner  # noqa: E402
import work_tracker_impl  # noqa: E402

OTHER = Path("/elsewhere/agent-toolkit")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repo root with modules and tests, plus a temp foreman dir."""
    root = (tmp_path / "agent-toolkit").resolve()
    for rel in [
        "agent-scripts/alpha.py",
        "agent-scripts/beta.py",
        "agent-scripts/work_tracker_impl.py",
        "agent-scripts/work_tracker_types.py",
        "agent-scripts/lonely.py",
        "test/test_alpha.py",
        "test/test_beta.py",
        "test/test_work_tracker.py",
        "test/test_work_tracker_acceptance.py",
        "README.md",
    ]:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("")
    foreman = tmp_path / "foreman"
    foreman.mkdir()
    monkeypatch.setattr(foreman_queue, "foreman_dir", lambda: foreman)
    monkeypatch.setattr(
        work_tracker_impl,
        "named_repo_root_for_path",
        lambda path: root if Path(path).is_relative_to(root) else None,
    )

    def target_root(item):
        paths = [Path(e["path"]) for e in item.get("related_files", [])]
        if paths and all(p.is_relative_to(root) for p in paths):
            return root, None
        if paths and all(p.is_relative_to(OTHER) for p in paths):
            return OTHER, None
        return None, "related_files resolve to multiple repositories"

    monkeypatch.setattr(foreman_queue, "item_target_root", target_root)
    return root


def item(root, slug, *rels, safe=True, tags=None, base=None):
    record = {
        "id": slug,
        "summary": f"summary of {slug}",
        "related_files": [{"path": str((base or root) / rel), "note": ""} for rel in rels],
        "worker_safe": safe,
    }
    if not safe:
        record["worker_safety_reason"] = "item opted out of worker delegation"
    if tags:
        record["resource_tags"] = tags
    return record


def use_backlog(monkeypatch, ready, others=()):
    """READY records for next, and every record findable by slug."""
    by_id = {r["id"]: r for r in [*ready, *others]}
    monkeypatch.setattr(foreman_queue, "ready_records", lambda: (7, list(ready)))
    monkeypatch.setattr(foreman_queue, "resolve_backlog_item", by_id.get)


def pick_ids(result):
    return [p["id"] for p in result["picks"]]


def test_picks_non_conflicting_safe_items_of_the_root(repo, monkeypatch):
    use_backlog(
        monkeypatch,
        [
            item(repo, "a", "agent-scripts/alpha.py"),
            item(repo, "b", "agent-scripts/beta.py"),
            item(repo, "unsafe", "README.md", safe=False),
            item(repo, "elsewhere", "x.py", base=OTHER),
        ],
    )
    result = foreman_queue.next_items("run-a", str(repo), [], limit=5)
    assert pick_ids(result) == ["a", "b"]
    assert result["skipped"] == [
        {"id": "unsafe", "worker_safety_reason": "item opted out of worker delegation"}
    ]
    assert result["deferred"] == []
    assert result["repo"] == str(repo)
    assert result["rev"] == 7


def test_unresolved_ready_items_are_reported_not_silently_dropped(repo, monkeypatch):
    unresolved = item(repo, "unresolved", "nowhere.py", safe=False)
    use_backlog(monkeypatch, [item(repo, "pick", "agent-scripts/alpha.py"), unresolved])

    original_target_root = foreman_queue.item_target_root

    def target_root(record):
        if record["id"] == "unresolved":
            return None, "unresolved-target"
        return original_target_root(record)

    monkeypatch.setattr(foreman_queue, "item_target_root", target_root)
    result = foreman_queue.next_items("run-a", str(repo), [], limit=5)

    assert pick_ids(result) == ["pick"]
    assert result["unresolved"] == [
        {
            "id": "unresolved",
            "target_resolution_reason": "unresolved-target",
            "worker_safety_reason": "item opted out of worker delegation",
        }
    ]


@pytest.mark.parametrize(
    ("running_rels", "candidate_rels", "tags"),
    [
        (["agent-scripts/alpha.py"], ["agent-scripts/alpha.py"], (None, None)),
        (["test/test_alpha.py"], ["agent-scripts/alpha.py"], (None, None)),
        (["agent-scripts/work_tracker_impl.py"], ["test/test_work_tracker_acceptance.py"], (None, None)),
        (["README.md"], ["agent-scripts/beta.py"], (["gpu0"], ["gpu0"])),
    ],
    ids=["shared-path", "mapped-test", "stem-mapped-test", "shared-tag"],
)
def test_a_conflict_with_a_running_item_defers(
    repo, monkeypatch, running_rels, candidate_rels, tags
):
    running = item(repo, "running", *running_rels, tags=tags[0])
    use_backlog(monkeypatch, [item(repo, "cand", *candidate_rels, tags=tags[1])], [running])
    result = foreman_queue.next_items("run-a", str(repo), ["running"], limit=5)
    assert pick_ids(result) == []
    assert result["deferred"] == ["cand"]


def test_unrelated_modules_do_not_conflict(repo, monkeypatch):
    running = item(repo, "running", "agent-scripts/alpha.py")
    use_backlog(monkeypatch, [item(repo, "cand", "agent-scripts/beta.py")], [running])
    assert pick_ids(foreman_queue.next_items("run-a", str(repo), ["running"])) == ["cand"]


def test_a_later_pick_conflicting_with_an_earlier_one_defers(repo, monkeypatch):
    use_backlog(
        monkeypatch,
        [
            item(repo, "first", "agent-scripts/work_tracker_impl.py"),
            item(repo, "second", "agent-scripts/work_tracker_types.py"),
            item(repo, "third", "agent-scripts/beta.py"),
        ],
    )
    result = foreman_queue.next_items("run-a", str(repo), [], limit=5)
    assert pick_ids(result) == ["first", "third"]
    assert result["deferred"] == ["second"]


def test_limit_defers_the_rest(repo, monkeypatch):
    use_backlog(
        monkeypatch,
        [item(repo, "a", "agent-scripts/alpha.py"), item(repo, "b", "agent-scripts/beta.py")],
    )
    result = foreman_queue.next_items("run-a", str(repo), [], limit=1)
    assert pick_ids(result) == ["a"]
    assert result["deferred"] == ["b"]


def test_mapped_test_files_only_for_python_under_a_test_dir(repo, tmp_path):
    assert foreman_queue.mapped_test_files(repo, repo / "agent-scripts/lonely.py") == set()
    assert foreman_queue.mapped_test_files(repo, repo / "README.md") == set()
    assert foreman_queue.mapped_test_files(repo, repo / "agent-scripts/work_tracker_impl.py") == {
        repo / "test/test_work_tracker.py",
        repo / "test/test_work_tracker_acceptance.py",
    }
    bare = tmp_path / "no-tests"
    bare.mkdir()
    assert foreman_queue.mapped_test_files(bare, bare / "alpha.py") == set()


def test_a_parked_item_is_not_picked_until_unparked(repo, monkeypatch):
    use_backlog(monkeypatch, [item(repo, "a", "agent-scripts/alpha.py")])
    foreman_queue.park("run-a", "a", "third send-back")
    result = foreman_queue.next_items("run-a", str(repo), [])
    assert pick_ids(result) == []
    assert result["parked"] == {"a": "third send-back"}
    foreman_queue.unpark("run-a", "a")
    assert pick_ids(foreman_queue.next_items("run-a", str(repo), [])) == ["a"]
    other_run = foreman_queue.next_items("run-b", str(repo), [])
    assert other_run["parked"] == {}


def test_ledger_lines_and_mode(repo):
    foreman_queue.park("run-a", "a", "rebase conflict")
    foreman_queue.unpark("run-a", "a")
    path = foreman_queue.ledger_path("run-a")
    events = [json.loads(line) for line in path.read_text().splitlines()]
    assert [(e["slug"], e["event"]) for e in events] == [("a", "park"), ("a", "unpark")]
    assert events[0]["reason"] == "rebase conflict"
    assert oct(path.stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize(
    "line",
    ["not json", json.dumps({"slug": "a", "event": "paused"}), json.dumps(["a"])],
    ids=["unparseable", "unknown-event", "not-an-object"],
)
def test_a_damaged_ledger_refuses_rather_than_reading_as_empty(repo, monkeypatch, line):
    foreman_queue.park("run-a", "a", "x")
    with foreman_queue.ledger_path("run-a").open("a") as handle:
        handle.write(line + "\n")
    use_backlog(monkeypatch, [item(repo, "a", "agent-scripts/alpha.py")])
    with pytest.raises(foreman_queue.QueueError):
        foreman_queue.next_items("run-a", str(repo), [])


@pytest.mark.parametrize(
    ("call", "token"),
    [
        (lambda repo: foreman_queue.next_items("run-a", str(repo), ["ghost"]), "ghost"),
        (lambda repo: foreman_queue.next_items("run-a", "/not/a/repo", []), "/not/a/repo"),
        (lambda repo: foreman_queue.unpark("run-a", "never-parked"), "never-parked"),
        (lambda repo: foreman_queue.park("run-a", "a", "  "), "reason"),
        (lambda repo: foreman_queue.next_items("run-a", str(repo), [], limit=0), "--max"),
    ],
    ids=["unknown-running-slug", "not-a-repo", "unpark-not-parked", "blank-reason", "zero-max"],
)
def test_refusals(repo, monkeypatch, call, token):
    use_backlog(monkeypatch, [])
    with pytest.raises(foreman_queue.QueueError) as ctx:
        call(repo)
    assert token in str(ctx.value)


def test_blank_repo_is_refused_not_read_as_the_current_directory(repo, monkeypatch):
    monkeypatch.chdir(repo)
    use_backlog(monkeypatch, [item(repo, "a", "agent-scripts/alpha.py")])
    assert pick_ids(foreman_queue.next_items("run-a", ".", [])) == ["a"]
    with pytest.raises(foreman_queue.QueueError):
        foreman_queue.next_items("run-a", "", [])


def test_cli_next_prints_json_and_refuses_with_exit_1(repo, monkeypatch, capsys):
    use_backlog(monkeypatch, [item(repo, "a", "agent-scripts/alpha.py")])
    monkeypatch.setattr(
        sys, "argv", ["herdr_queue_runner.py", "next", "--run", "run-a", "--repo", str(repo)]
    )
    herdr_queue_runner.main()
    assert pick_ids(json.loads(capsys.readouterr().out)) == ["a"]
    monkeypatch.setattr(
        sys,
        "argv",
        ["herdr_queue_runner.py", "next", "--run", "run-a", "--repo", str(repo), "--running", "ghost"],
    )
    with pytest.raises(SystemExit) as ctx:
        herdr_queue_runner.main()
    assert ctx.value.code == 1


# ── run membership and status ─────────────────────────────────────────────

def test_membership_events_order_remove_and_park_coexist(repo):
    foreman_queue.add("run-a", ["b", "a", "b"])
    foreman_queue.add("run-a", ["c"])
    assert foreman_queue.members("run-a") == ["b", "a", "c"]
    foreman_queue.remove("run-a", ["a"])
    foreman_queue.add("run-a", ["a"])
    foreman_queue.park("run-a", "b", "why")
    assert foreman_queue.members("run-a") == ["b", "c", "a"]
    assert foreman_queue.parked("run-a") == {"b": "why"}
    path = foreman_queue.ledger_path("run-a")
    events = [json.loads(line) for line in path.read_text().splitlines()]
    assert [(e["slug"], e["event"]) for e in events] == [
        ("b", "add"), ("a", "add"), ("c", "add"), ("a", "remove"), ("a", "add"), ("b", "park"),
    ]
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_all_members_and_damaged_membership_ledger(repo):
    foreman_queue.add("run-a", ["a"])
    foreman_queue.add("run-b", ["b"])
    assert foreman_queue.all_members() == {"a", "b"}
    path = foreman_queue.ledger_path("run-b")
    with path.open("a") as handle:
        handle.write(json.dumps({"slug": "x", "event": "paused"}) + "\n")
    with pytest.raises(foreman_queue.QueueError):
        foreman_queue.all_members()
    before = path.read_text()
    with pytest.raises(foreman_queue.QueueError):
        foreman_queue.remove("run-b", ["b"])
    assert path.read_text() == before


def run_cli(monkeypatch, capsys, argv):
    monkeypatch.setattr(sys, "argv", ["herdr_queue_runner.py", *argv])
    code = 0
    try:
        herdr_queue_runner.main()
    except SystemExit as exc:
        code = int(exc.code or 0)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _run_status_env(tmp_path, monkeypatch):
    import subprocess

    monkeypatch.delenv("COPILOT_AGENT_SESSION_ID", raising=False)
    foreman = tmp_path / "foreman"
    foreman.mkdir()
    monkeypatch.setattr(foreman_queue, "foreman_dir", lambda: foreman)
    monkeypatch.setattr(herdr_queue_runner.foreman_authority, "foreman_dir", lambda: foreman)
    repo_a, repo_b = tmp_path / "repo-a", tmp_path / "repo-b"
    repo_a.mkdir()
    repo_b.mkdir()
    items = {
        "item-a": {"id": "item-a", "status": "open", "blocked_by": ["item-b", "ghost"],
                   "acceptance": {"criteria": []}, "related_files": [{"path": str(repo_a / "a.py")}]},
        "item-b": {"id": "item-b", "status": "done", "blocked_by": [], "related_files": [{"path": str(repo_b / "b.py")}]},
        "stray-item": {"id": "stray-item", "status": "open", "blocked_by": [], "related_files": [{"path": str(repo_a / "s.py")}]},
        "other-item": {"id": "other-item", "status": "open", "blocked_by": [], "related_files": [{"path": str(repo_a / "o.py")}]},
    }
    monkeypatch.setattr(herdr_queue_runner.work_tracker_storage, "load_all_items",
                        lambda: [dict(v) for v in items.values()])
    repos = {"item-a": {repo_a}, "item-b": {repo_b}, "stray-item": {repo_a}, "other-item": {repo_a}}
    monkeypatch.setattr(herdr_queue_runner, "resolve_item_repos",
                        lambda item: repos.get(str(item.get("id")), set()))
    journal = tmp_path / "journal.jsonl"
    ts = "2026-01-01T00:00:00Z"
    journal.write_text("\n".join(json.dumps(x) for x in [
        {"cmd": "sendback", "slug": "item-a", "ts": ts, "fault": "worker", "reason": "other"},
        {"cmd": "sendback", "slug": "item-a", "ts": ts, "fault": "worker", "reason": "other"},
        {"cmd": "sendback", "slug": "other-item", "ts": ts, "fault": "worker", "reason": "other"},
    ]) + "\n")
    monkeypatch.setattr(herdr_queue_runner.work_tracker_storage, "journal_file", lambda: journal)
    listing = {"result": {"agents": [
        {"name": "item-a", "agent_status": "working", "state_change_seq": 1, "pane_id": "p1"},
        {"name": "stray-item", "agent_status": "blocked", "state_change_seq": 2, "pane_id": "p2"},
        {"name": "other-item", "agent_status": "idle", "state_change_seq": 3, "pane_id": "p3"},
    ]}}
    monkeypatch.setattr(herdr_queue_runner, "herdr", lambda argv: listing)
    monkeypatch.setattr(herdr_queue_runner.ci_status, "fetch_runs", lambda repo, branch: [repo])
    monkeypatch.setattr(herdr_queue_runner.ci_status, "describe",
                        lambda runs: (0, ["green"]) if runs[0] == str(repo_a) else (2, ["unknown"]))

    def run_git(args, *, cwd=None, **kwargs):
        key = tuple(args)
        if key == ("rev-parse", "--verify", "--quiet", "refs/heads/main^{commit}"):
            return subprocess.CompletedProcess(args, 0, "a" * 40 + "\n", "")
        if key == ("rev-parse", "--verify", "--quiet", "refs/remotes/origin/main^{commit}"):
            return subprocess.CompletedProcess(args, 0, "b" * 40 + "\n", "")
        if key[:2] == ("status", "--porcelain"):
            out = " M a.py\n" if str(cwd).endswith("-item-a") else ""
            return subprocess.CompletedProcess(args, 0, out, "")
        return subprocess.CompletedProcess(args, 1, "", "unexpected git")

    monkeypatch.setattr(herdr_queue_runner.cli_common, "run_git", run_git)
    return {"foreman": foreman, "repo_a": repo_a, "repo_b": repo_b}


PI_APPROVAL_ITEM_A = (
    "approve with: python3 ~/.agent-toolkit/scripts/herdr_queue_runner.py "
    "approve item-a --expect-pane p1 --class commit "
    "--worktree WORKTREE_FROM_RUN_STATUS "
    "--option \"<exact affirmative label>\""
)
COPILOT_APPROVAL_OTHER_ITEM = (
    "read the open ask_user requestedSchema from events.jsonl, then "
    "approve with: python3 ~/.agent-toolkit/scripts/herdr_queue_runner.py "
    "approve other-item --expect-pane p3 --class commit "
    "--worktree WORKTREE_FROM_RUN_STATUS "
    "--option \"<exact affirmative value or label>\"; the picker starts on "
    "No, so select the affirmative choice explicitly, never by cursor or "
    "guessed index"
)


def test_run_status_json_shape_and_absent_semantics(tmp_path, monkeypatch, capsys):
    env = _run_status_env(tmp_path, monkeypatch)
    foreman_queue.add("run-a", ["item-a", "item-b"])
    foreman_queue.park("run-a", "item-b", "waiting")
    foreman_queue.add("run-b", ["other-item"])
    (tmp_path / "repo-a-item-a").mkdir()
    launch_log = tmp_path / "launch.jsonl"
    launch_log.write_text(
        json.dumps({"pane": "p1", "agent": "item-a", "slug": "item-a",
                    "worker_harness": "pi"}) + "\n"
    )
    monkeypatch.setattr(herdr_queue_runner, "launch_log_file", lambda: launch_log)
    code, out, err = run_cli(monkeypatch, capsys, ["run-status", "--run", "run-a"])
    assert code == 0 and err == ""
    data = json.loads(out)
    assert set(data) == {"run", "watch_lock_held", "repos", "items", "unassigned_workers"}
    assert data["run"] == "run-a" and data["watch_lock_held"] is False
    assert data["repos"] == [
        {"path": str(env["repo_a"]), "main": "a" * 40, "origin_main": "b" * 40, "ci": "green"},
        {"path": str(env["repo_b"]), "main": "a" * 40, "origin_main": "b" * 40, "ci": "unknown"},
    ]
    a, b = data["items"]
    assert a == {
        "slug": "item-a", "status": "open", "acceptance_set": True,
        "unmet_blockers": ["ghost"], "sendbacks": 2, "park_reason": None,
        "agent": "item-a", "pane": "p1", "agent_status": "working",
        "worktree": str(tmp_path / "repo-a-item-a"), "uncommitted": True,
        "commit_approval": PI_APPROVAL_ITEM_A.replace(
            "WORKTREE_FROM_RUN_STATUS", str(tmp_path / "repo-a-item-a")
        ),
    }
    assert b["slug"] == "item-b" and b["status"] == "done" and b["acceptance_set"] is False
    assert b["commit_approval"] is None
    assert b["park_reason"] == "waiting" and b["agent"] is None and b["pane"] is None
    assert b["agent_status"] is None and b["worktree"] is None and b["uncommitted"] is None
    assert data["unassigned_workers"] == [{"agent": "stray-item", "pane": "p2", "agent_status": "blocked"}]


def test_run_status_commit_approval_uses_launch_harness(tmp_path, monkeypatch, capsys):
    _run_status_env(tmp_path, monkeypatch)
    slugs = ("item-a", "other-item", "unknown-item", "stale-item",
             "missing-item")
    items = {
        slug: {"id": slug, "status": "open", "blocked_by": [], "related_files": []}
        for slug in slugs
    }
    monkeypatch.setattr(
        herdr_queue_runner.work_tracker_storage, "load_all_items",
        lambda: [dict(v) for v in items.values()],
    )
    listing = {"result": {"agents": [
        {"name": "item-a", "agent_status": "working", "state_change_seq": 1,
         "pane_id": "p1", "agent": "copilot"},
        {"name": "other-item", "agent_status": "working", "state_change_seq": 2,
         "pane_id": "p3"},
        {"name": "unknown-item", "agent_status": "working", "state_change_seq": 3,
         "pane_id": "p5"},
        {"name": "stale-item", "agent_status": "working", "state_change_seq": 4,
         "pane_id": "p6"},
        {"name": "missing-item", "agent_status": "working", "state_change_seq": 5,
         "pane_id": "p7"},
    ]}}
    monkeypatch.setattr(herdr_queue_runner, "herdr", lambda argv: listing)
    launch_log = tmp_path / "launch.jsonl"
    launch_log.write_text("\n".join(json.dumps(x) for x in [
        {"pane": "p1", "agent": "item-a", "slug": "item-a", "worker_harness": "pi"},
        {"pane": "p3", "agent": "other-item", "slug": "other-item", "worker_harness": "copilot"},
        {"pane": "p5", "agent": "unknown-item", "slug": "unknown-item", "worker_harness": "mystery"},
        {"pane": "p6", "agent": "not-stale-item", "slug": "stale-item", "worker_harness": "pi"},
    ]) + "\n")
    monkeypatch.setattr(herdr_queue_runner, "launch_log_file", lambda: launch_log)
    foreman_queue.add("run-a", list(items))

    code, out, err = run_cli(monkeypatch, capsys, ["run-status", "--run", "run-a"])
    assert code == 0 and err == ""
    rows = {row["slug"]: row for row in json.loads(out)["items"]}
    assert rows["item-a"]["commit_approval"] == PI_APPROVAL_ITEM_A
    assert rows["other-item"]["commit_approval"] == COPILOT_APPROVAL_OTHER_ITEM
    for slug in ("unknown-item", "stale-item", "missing-item"):
        assert rows[slug]["commit_approval"] is None


@pytest.mark.regression(
    "copilot-caller-run-status-uses-launcher",
    "AssertionError: assert ['python3', '...y', 'approve'] == ['copilot-wor...y', 'approve']",
)
def test_run_status_copilot_caller_uses_launcher_prefix(tmp_path, monkeypatch, capsys):
    _run_status_env(tmp_path, monkeypatch)
    launch_log = tmp_path / "launch.jsonl"
    launch_log.write_text("\n".join(json.dumps(x) for x in [
        {"pane": "p1", "agent": "item-a", "slug": "item-a", "worker_harness": "pi"},
        {"pane": "p3", "agent": "other-item", "slug": "other-item", "worker_harness": "agy"},
    ]) + "\n")
    monkeypatch.setattr(herdr_queue_runner, "launch_log_file", lambda: launch_log)
    foreman_queue.add("run-a", ["item-a", "other-item"])
    for copilot in (False, True):
        if copilot:
            monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "c-42")
        else:
            monkeypatch.delenv("COPILOT_AGENT_SESSION_ID", raising=False)
        code, out, err = run_cli(monkeypatch, capsys, ["run-status", "--run", "run-a"])
        assert code == 0 and err == ""
        rows = {row["slug"]: row for row in json.loads(out)["items"]}
        runner = (
            ["copilot-work-python", "herdr_queue_runner.py"]
            if copilot
            else ["python3", "~/.agent-toolkit/scripts/herdr_queue_runner.py"]
        )
        for slug, verb in (("item-a", "approve"), ("other-item", "grant")):
            step = rows[slug]["commit_approval"]
            assert shlex.split(step.split("with: ", 1)[1])[:3] == [*runner, verb]


def test_run_status_flock_probe_distinguishes_held_from_unheld(tmp_path, monkeypatch, capsys):
    import fcntl
    import os

    env = _run_status_env(tmp_path, monkeypatch)
    foreman_queue.add("run-a", ["item-b"])
    lock = env["foreman"] / "run-a-watch-state.json.lock"
    lock.write_text("")
    code, out, _ = run_cli(monkeypatch, capsys, ["run-status", "--run", "run-a"])
    assert code == 0 and json.loads(out)["watch_lock_held"] is False
    fd = os.open(lock, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, out, _ = run_cli(monkeypatch, capsys, ["run-status", "--run", "run-a"])
        assert code == 0 and json.loads(out)["watch_lock_held"] is True
    finally:
        os.close(fd)


@pytest.mark.parametrize("failure", ["ledger", "item", "malformed-item", "bad-fields", "herdr"])
def test_run_status_unreadable_inputs_fail_closed(tmp_path, monkeypatch, capsys, failure):
    _run_status_env(tmp_path, monkeypatch)
    foreman_queue.add("clean-run", ["item-a"])
    code0, out0, _ = run_cli(monkeypatch, capsys, ["run-status", "--run", "clean-run"])
    assert code0 == 0 and json.loads(out0)["items"][0]["slug"] == "item-a"
    foreman_queue.add("run-a", ["item-a"])
    if failure == "ledger":
        with foreman_queue.ledger_path("run-a").open("a") as handle:
            handle.write("not json\n")
    elif failure == "item":
        foreman_queue.add("run-a", ["missing-item"])
    elif failure == "malformed-item":
        monkeypatch.setattr(herdr_queue_runner.work_tracker_storage, "load_all_items", lambda: [{}])
    elif failure == "bad-fields":
        monkeypatch.setattr(
            herdr_queue_runner.work_tracker_storage,
            "load_all_items",
            lambda: [{"id": "item-a", "status": "open", "blocked_by": "item-b"}],
        )
    else:
        monkeypatch.setattr(herdr_queue_runner, "herdr", lambda argv: {"result": {"agents": "bad"}})
    code, out, err = run_cli(monkeypatch, capsys, ["run-status", "--run", "run-a"])
    assert code != 0 and out == ""
    expected = {"ledger": "store-unreadable", "item": "item-state",
                "malformed-item": "store-unreadable", "bad-fields": "store-unreadable",
                "herdr": "herdr-drift"}[failure]
    assert err.rstrip("\n").splitlines()[-1] == f"[herdr_queue_runner] reason={expected}"
    assert err.count("reason=") == 1


def test_run_membership_cli_and_launch_run(tmp_path, monkeypatch, capsys):
    import argparse

    env = _run_status_env(tmp_path, monkeypatch)
    code, out, _ = run_cli(monkeypatch, capsys, ["run-add", "run-a", "item-a", "other-item"])
    assert code == 0 and out == "" and foreman_queue.members("run-a") == ["item-a", "other-item"]
    code, out, _ = run_cli(monkeypatch, capsys, ["run-remove", "run-a", "item-a"])
    assert code == 0 and out == "" and foreman_queue.members("run-a") == ["other-item"]
    monkeypatch.setattr(herdr_queue_runner, "require_herdr_env", lambda env: None)
    monkeypatch.setattr(herdr_queue_runner, "resolve_launch_target", lambda args: None)
    monkeypatch.setattr(herdr_queue_runner, "check_launchable", lambda **kw: None)
    monkeypatch.setattr(herdr_queue_runner, "resolve_worker_cwd", lambda slug: str(tmp_path))
    monkeypatch.setattr(herdr_queue_runner, "worker_prompt", lambda slug, **kw: "p")
    calls: list[str] = []

    def spawn(**kwargs):
        calls.append("spawn")
        assert foreman_queue.members("run-b") == ["item-a"]
        return {"agent": "item-a", "pane": "p", "prompt": "p", "tab": "t"}

    monkeypatch.setattr(herdr_queue_runner, "spawn_in_new_tab", spawn)
    args = argparse.Namespace(slug="item-a", model=None, reasoning_effort=None,
                              cwd=None, kind="pi", handoff=False, run="run-b")
    herdr_queue_runner.cmd_launch(args)
    assert calls == ["spawn"]
    monkeypatch.setattr(herdr_queue_runner, "spawn_in_new_tab",
                        lambda **kw: {"agent": "item-b", "pane": "p", "prompt": "p", "tab": "t"})
    args.run = None
    herdr_queue_runner.cmd_launch(args)
    assert sorted(p.name for p in env["foreman"].glob("*-parked.jsonl")) == [
        "run-a-parked.jsonl", "run-b-parked.jsonl",
    ]
    args.run = ""
    with pytest.raises(herdr_queue_runner.RefusedError):
        herdr_queue_runner.cmd_launch(args)


def test_run_status_reports_unreadable_ci_as_unknown(tmp_path, monkeypatch, capsys):
    _run_status_env(tmp_path, monkeypatch)
    foreman_queue.add("run-a", ["item-a"])
    code, out, _ = run_cli(monkeypatch, capsys, ["run-status", "--run", "run-a"])
    assert code == 0 and json.loads(out)["repos"][0]["ci"] == "green"

    def unreadable(repo, branch):
        raise herdr_queue_runner.ci_status.UnknownStatusError("gh unavailable")

    monkeypatch.setattr(herdr_queue_runner.ci_status, "fetch_runs", unreadable)
    code, out, _ = run_cli(monkeypatch, capsys, ["run-status", "--run", "run-a"])
    assert code == 0 and json.loads(out)["repos"][0]["ci"] == "unknown"
