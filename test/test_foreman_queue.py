"""Tests for foreman_queue.py: picking an unattended run's next items.

The READY bucket and the backlog lookup are patched at their module seams
(``ready_records``, ``resolve_backlog_item``), and repository resolution
(a git subprocess the sandbox blocks) is patched to a temp directory laid out
like this repo: ``agent-scripts/<module>.py`` plus ``test/test_<module>*.py``.
The park ledger is real files under a temp foreman directory.
"""

import json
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
