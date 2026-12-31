#!/usr/bin/env python3
"""Provenance-root allowlist behaviour of guard_rails.py against REAL git
repositories.

A repo may declare gitignored provenance roots (``.guard-rails.json``); the
guard permits a write into a *busy* main checkout only when the target lies
under one of those roots and git actually ignores it. Everything else — a
tracked path, an undeclared ignored path, a ``..`` or symlink escape — stays
refused. Like test_guard_rails_topology.py, these deliberately do not mock
git: the rule turns on how git reports ``check-ignore`` and walks up to a
repo, so mocked output would encode the very assumptions under test.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "agent-scripts"))

import agent_toolkit_paths  # noqa: E402
import cli_common  # noqa: E402
import guard_rails  # noqa: E402
import worker_policy  # noqa: E402

pytestmark = pytest.mark.allow_real_subprocess


class _FakeLookup:
    """Minimal BacklogClaimLookup fake: items in, no claims (a None claim is
    exactly what the unclaimed-item deny path needs)."""

    def __init__(self, items: list[dict] | None = None) -> None:
        self._items = items or []

    def in_progress_items(self) -> list[dict]:
        return list(self._items)

    def ready_items(self, prefix: str | None = None) -> list[dict]:
        return []

    def claim_info(self, slug: str) -> None:
        return None

    def get_item(self, slug: str) -> dict | None:
        for item in self._items:
            if item.get("id") == slug:
                return item
        return None


def _fake_lookup(items: list[dict] | None = None) -> _FakeLookup:
    return _FakeLookup(items)


def _git(*args: str, cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _init_repo(path: Path, branch: str = "main") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", "-b", branch, ".", cwd=path)
    _git("config", "user.email", "t@example.invalid", cwd=path)
    _git("config", "user.name", "t", cwd=path)
    _git("config", "gc.auto", "0", cwd=path)
    _git("config", "maintenance.auto", "false", cwd=path)
    (path / "f.txt").write_text("a\n")
    _git("add", "f.txt", cwd=path)
    _git("commit", "-q", "-m", "init", cwd=path)
    return path


def _write_marker(repo: Path, roots: object) -> None:
    (repo / ".guard-rails.json").write_text(
        json.dumps({"provenance_roots": roots}), encoding="utf-8"
    )


def _gitignore(repo: Path, pattern: str) -> None:
    with (repo / ".gitignore").open("a", encoding="utf-8") as fh:
        fh.write(f"{pattern}\n")


def _busy_item(main_checkout: Path) -> list[dict]:
    return [
        {
            "id": "demo-slug",
            "status": "in-progress",
            "related_files": [{"path": str(main_checkout / "f.txt")}],
        }
    ]


def _evaluate_write(main_checkout: Path, target: Path, items: list[dict]):
    return guard_rails.evaluate(
        guard_rails.Request("write", str(main_checkout), str(target)),
        _fake_lookup(items),
    )


@pytest.fixture
def main_checkout(tmp_path: Path) -> Path:
    return _init_repo(tmp_path / "proj")


def test_declared_ignored_provenance_write_is_allowed(main_checkout: Path) -> None:
    """The regression: a busy main checkout must allow a write under a
    declared, gitignored provenance root."""
    _gitignore(main_checkout, "reports/local/")
    _write_marker(main_checkout, ["reports/local/"])
    verdict = _evaluate_write(
        main_checkout,
        main_checkout / "reports/local/x.py",
        _busy_item(main_checkout),
    )
    assert verdict.decision == "allow", verdict.reason


def test_tracked_file_under_declared_root_is_refused(main_checkout: Path) -> None:
    """A tracked file under the declared root is not ignored, so it stays
    refused even though it sits under a provenance root."""
    _gitignore(main_checkout, "reports/local/")
    _write_marker(main_checkout, ["reports/local/"])
    (main_checkout / "reports/local").mkdir(parents=True)
    (main_checkout / "reports/local/tracked.txt").write_text("tracked\n")
    _git("add", "-f", "reports/local/tracked.txt", cwd=main_checkout)
    _git("commit", "-q", "-m", "tracked provenance file", cwd=main_checkout)

    verdict = _evaluate_write(
        main_checkout,
        main_checkout / "reports/local/tracked.txt",
        _busy_item(main_checkout),
    )
    assert verdict.decision == "deny"
    assert verdict.rule == "main-checkout-write"


def test_undeclared_ignored_path_is_refused(main_checkout: Path) -> None:
    """A gitignored path outside any declared root is still refused."""
    _gitignore(main_checkout, "other/")
    _write_marker(main_checkout, ["reports/local/"])
    verdict = _evaluate_write(
        main_checkout, main_checkout / "other/y.py", _busy_item(main_checkout)
    )
    assert verdict.decision == "deny"
    assert verdict.rule == "main-checkout-write"


def test_dotdot_escape_is_refused(main_checkout: Path) -> None:
    """A ``..`` path that lexically leaves the declared root is refused."""
    _gitignore(main_checkout, "reports/local/")
    _write_marker(main_checkout, ["reports/local/"])
    target = main_checkout / "reports/local/../../escape.txt"
    verdict = _evaluate_write(main_checkout, target, _busy_item(main_checkout))
    assert verdict.decision == "deny"


def test_symlink_escape_is_refused(main_checkout: Path, tmp_path: Path) -> None:
    """A symlink inside the declared root pointing outside it is refused."""
    outside = tmp_path / "outside"
    outside.mkdir()
    _gitignore(main_checkout, "reports/local/")
    _write_marker(main_checkout, ["reports/local/"])
    (main_checkout / "reports/local").mkdir(parents=True)
    os.symlink(outside, main_checkout / "reports/local/esc")

    verdict = _evaluate_write(
        main_checkout,
        main_checkout / "reports/local/esc/x.py",
        _busy_item(main_checkout),
    )
    assert verdict.decision == "deny"


def test_ignored_symlink_to_tracked_file_is_refused(main_checkout: Path) -> None:
    """The combination the two simpler cases miss: an ignored symlink whose
    target is a tracked file inside the root. The lexical path reads as
    ignored (the symlink itself), but the write lands on a tracked file, so
    the resolved path's gitignore status must decide -- and refuse."""
    _gitignore(main_checkout, "reports/local/")
    _write_marker(main_checkout, ["reports/local/"])
    (main_checkout / "reports/local").mkdir(parents=True)
    tracked = main_checkout / "reports/local/tracked.txt"
    tracked.write_text("tracked\n")
    _git("add", "-f", "reports/local/tracked.txt", cwd=main_checkout)
    _git("commit", "-q", "-m", "tracked provenance file", cwd=main_checkout)
    os.symlink("tracked.txt", main_checkout / "reports/local/alias.txt")

    verdict = _evaluate_write(
        main_checkout,
        main_checkout / "reports/local/alias.txt",
        _busy_item(main_checkout),
    )
    assert verdict.decision == "deny"


def test_nonexistent_descendant_beneath_symlink_is_refused(
    main_checkout: Path, tmp_path: Path
) -> None:
    """A not-yet-created parent under an escape symlink still resolves to the
    main checkout (walk-up discovery) and is refused, not fail-open."""
    outside = tmp_path / "outside2"
    outside.mkdir()
    _gitignore(main_checkout, "reports/local/")
    _write_marker(main_checkout, ["reports/local/"])
    (main_checkout / "reports/local").mkdir(parents=True)
    os.symlink(outside, main_checkout / "reports/local/esc")

    verdict = _evaluate_write(
        main_checkout,
        main_checkout / "reports/local/esc/nonexistent/x.py",
        _busy_item(main_checkout),
    )
    assert verdict.decision == "deny"


def test_declared_root_symlinked_outside_repo_is_refused(
    main_checkout: Path, tmp_path: Path
) -> None:
    """A declared root that is itself a symlink out of the repo is dropped, so
    the write stays refused."""
    outside = tmp_path / "outside3"
    outside.mkdir()
    (main_checkout / "reports").mkdir()
    os.symlink(outside, main_checkout / "reports/local")
    _write_marker(main_checkout, ["reports/local/"])

    verdict = _evaluate_write(
        main_checkout,
        main_checkout / "reports/local/x.py",
        _busy_item(main_checkout),
    )
    assert verdict.decision == "deny"


def test_declaration_of_repo_root_is_dropped(main_checkout: Path) -> None:
    """Declaring ``.`` would widen the exception to every ignored path; it is
    dropped and the write is refused."""
    _gitignore(main_checkout, "build/")
    _write_marker(main_checkout, ["."])
    verdict = _evaluate_write(
        main_checkout, main_checkout / "build/x.py", _busy_item(main_checkout)
    )
    assert verdict.decision == "deny"


def test_sibling_prefix_does_not_match(main_checkout: Path) -> None:
    """``reports/local2/`` must not match a declared ``reports/local/`` (the
    containment check is component-aware, not a string prefix)."""
    _gitignore(main_checkout, "reports/local2/")
    _write_marker(main_checkout, ["reports/local/"])
    verdict = _evaluate_write(
        main_checkout,
        main_checkout / "reports/local2/x.py",
        _busy_item(main_checkout),
    )
    assert verdict.decision == "deny"


def test_related_file_still_requires_claim(main_checkout: Path) -> None:
    """The allowlist must not bypass R4: a declared, ignored target that is
    also an in-progress item's related_file is still denied without a claim."""
    _gitignore(main_checkout, "reports/local/")
    _write_marker(main_checkout, ["reports/local/"])
    (main_checkout / "reports/local").mkdir(parents=True)
    related = main_checkout / "reports/local/foo.py"
    related.write_text("x\n")
    items = [
        {
            "id": "demo-slug",
            "status": "in-progress",
            "related_files": [{"path": str(related)}],
        }
    ]
    verdict = _evaluate_write(main_checkout, related, items)
    assert verdict.decision == "deny"
    assert verdict.rule == "unclaimed-item-write"


def test_missing_marker_still_refuses(main_checkout: Path) -> None:
    _gitignore(main_checkout, "reports/local/")
    verdict = _evaluate_write(
        main_checkout,
        main_checkout / "reports/local/x.py",
        _busy_item(main_checkout),
    )
    assert verdict.decision == "deny"
    assert verdict.rule == "main-checkout-write"


def test_malformed_marker_still_refuses(main_checkout: Path) -> None:
    _gitignore(main_checkout, "reports/local/")
    (main_checkout / ".guard-rails.json").write_text("{not json", encoding="utf-8")
    verdict = _evaluate_write(
        main_checkout,
        main_checkout / "reports/local/x.py",
        _busy_item(main_checkout),
    )
    assert verdict.decision == "deny"


def test_marker_with_invalid_entries_still_refuses(main_checkout: Path) -> None:
    _gitignore(main_checkout, "reports/local/")
    _write_marker(main_checkout, [None, 123, "", "/abs", "..", {"a": 1}, "reports/local/"])
    # Only "reports/local/" survives; the rest are dropped. But this target is
    # under the surviving root and ignored, so it is allowed — the point is
    # that invalid entries are skipped without aborting the read. To pin the
    # refusal side, also assert a path under no surviving bad entry is refused.
    allowed = _evaluate_write(
        main_checkout,
        main_checkout / "reports/local/x.py",
        _busy_item(main_checkout),
    )
    assert allowed.decision == "allow"

    verdict = _evaluate_write(
        main_checkout,
        main_checkout / "unrelated/z.py",
        _busy_item(main_checkout),
    )
    assert verdict.decision == "deny"


def test_git_ignored_is_fail_closed_when_git_cannot_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_git_ignored`` answers False when git could not run at all.

    ``cli_common.run_git`` returns None (spawn failure or timeout) rather than
    raising; reading that as "ignored" would allow a provenance write on an
    unanswered question, so the probe stays fail-closed.
    """
    import cli_common

    calls: list[tuple[list[str], object]] = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs.get("cwd")))
        return None

    monkeypatch.setattr(cli_common, "run_git", fake_run)
    assert guard_rails._git_ignored("/repo/reports/x.py", "/repo") is False
    # It reached the shared runner (as a check-ignore probe on that toplevel),
    # not a direct spawn that happened to fail the same way.
    assert calls == [(["check-ignore", "-q", "--", "/repo/reports/x.py"], "/repo")]


FROZEN_SLUG = "atk-frozen-demo"


def _frozen_marker(repo: Path, value: object) -> None:
    (repo / ".guard-rails.json").write_text(json.dumps({"frozen_files": value}), encoding="utf-8")


def _worker_write(monkeypatch: pytest.MonkeyPatch, repo: Path, target: Path):
    monkeypatch.setenv("AGENT_TOOLKIT_WORKER", FROZEN_SLUG)
    monkeypatch.setenv("AGENT_TOOLKIT_WORKER_ROOT", str(repo))
    items = [{"id": FROZEN_SLUG, "status": "in-progress", "related_files": []}]
    return guard_rails.evaluate(
        guard_rails.Request("write", str(repo), str(target)), _fake_lookup(items)
    )


def _clear_approvals() -> None:
    shutil.rmtree(agent_toolkit_paths.path_for("question-answers") / "approvals", ignore_errors=True)


def test_frozen_declaration_states(main_checkout: Path) -> None:
    info = guard_rails.repo_info(str(main_checkout))
    assert info is not None
    absent = guard_rails._frozen_declaration(info)
    assert not absent.declared and not absent.problem
    _frozen_marker(main_checkout, ["docs/*.md"])
    declared = guard_rails._frozen_declaration(info)
    assert declared.declared and not declared.problem
    _frozen_marker(main_checkout, "docs/*.md")
    assert guard_rails._frozen_declaration(info).problem
    (main_checkout / ".guard-rails.json").write_text(json.dumps({"frozen_files": ["docs/*.md"], "typo": 1}))
    assert "typo" in (guard_rails._frozen_declaration(info).problem or "")


def test_guard_marker_reports_unknown_keys_sorted(tmp_path: Path) -> None:
    (tmp_path / ".guard-rails.json").write_text(json.dumps({"zeta": 1, "alpha": 2}))
    assert cli_common.guard_marker_data(str(tmp_path)) == ({"zeta": 1, "alpha": 2}, "unknown key(s): alpha, zeta")


def test_worker_frozen_write_needs_one_approval(
    main_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_approvals()
    _frozen_marker(main_checkout, ["docs/*.md"])
    (main_checkout / "docs").mkdir()
    target = main_checkout / "docs" / "spec.md"
    verdict = _worker_write(monkeypatch, main_checkout, target)
    assert verdict.decision == "deny"
    assert verdict.rule == "worker-approval-needed-frozen-edit", verdict.reason
    worker_policy.write_approval(FROZEN_SLUG, "frozen-edit", str(main_checkout))
    assert _worker_write(monkeypatch, main_checkout, target).decision == "allow"
    assert _worker_write(monkeypatch, main_checkout, target).decision == "deny"
    assert _worker_write(monkeypatch, main_checkout, main_checkout / "src.py").decision == "allow"


def test_worker_cannot_unfreeze_by_editing_the_marker(
    main_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_approvals()
    _frozen_marker(main_checkout, ["docs/*.md"])
    verdict = _worker_write(
        monkeypatch, main_checkout, main_checkout / ".guard-rails.json"
    )
    assert verdict.decision == "deny"
    assert verdict.rule == "worker-approval-needed-frozen-edit", verdict.reason


def test_malformed_declaration_fails_loud_for_every_write(
    main_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_approvals()
    _frozen_marker(main_checkout, "docs/*.md")
    verdict = _worker_write(monkeypatch, main_checkout, main_checkout / "src.py")
    assert verdict.decision == "deny"
    assert verdict.rule == "worker-approval-needed-frozen-edit", verdict.reason
    assert ".guard-rails.json" in verdict.reason
    (main_checkout / ".guard-rails.json").write_text(json.dumps({"frozen_files": ["docs/*.md"], "typo": 1}))
    verdict = _worker_write(monkeypatch, main_checkout, main_checkout / "src.py")
    assert verdict.decision == "deny" and "typo" in verdict.reason


def test_mixed_write_classes_need_separate_approvals(
    main_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_approvals()
    _frozen_marker(main_checkout, ["docs/*.md"])
    (main_checkout / "docs").mkdir()
    frozen, outside = main_checkout / "docs/a.md", Path("/no-repo/outside.md")
    monkeypatch.setenv("AGENT_TOOLKIT_WORKER", FROZEN_SLUG)
    monkeypatch.setenv("AGENT_TOOLKIT_WORKER_ROOT", str(main_checkout))
    items = [{"id": FROZEN_SLUG, "status": "in-progress", "related_files": []}]
    verdict = guard_rails.evaluate(
        guard_rails.Request(
            "write", str(main_checkout), str(frozen), paths=(str(frozen), str(outside))
        ),
        _fake_lookup(items),
    )
    assert verdict.decision == "deny"
    assert verdict.rule == "worker-approval-multiple", verdict.reason


LAUNCH_GUARD_SLUG = "atk-launch-guard"


def _launch_marker(repo: Path, value: object) -> None:
    (repo / ".guard-rails.json").write_text(json.dumps({"counted_commands": value}), encoding="utf-8")


def _worker_bash(monkeypatch: pytest.MonkeyPatch, repo: Path, command: str):
    monkeypatch.setenv("AGENT_TOOLKIT_WORKER", LAUNCH_GUARD_SLUG)
    monkeypatch.setenv("AGENT_TOOLKIT_WORKER_ROOT", str(repo))
    return guard_rails.evaluate(guard_rails.Request("bash", str(repo), "", command), _fake_lookup())


def _launch_count() -> int:
    slots = agent_toolkit_paths.path_for("question-answers") / "launch-budgets" / LAUNCH_GUARD_SLUG / "slots"
    try:
        return len(list(slots.iterdir()))
    except OSError:
        return 0


def _clear_launch_state() -> None:
    root = agent_toolkit_paths.path_for("question-answers")
    for name in ("launch-budgets", "approvals"): shutil.rmtree(root / name, ignore_errors=True)


def test_launch_budget_counts_and_grants_one_more(
    main_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_launch_state()
    _launch_marker(main_checkout, [["pkg.mod", "trace"]])
    worker_policy.write_launch_budget(LAUNCH_GUARD_SLUG, 2)
    command = "uv run python -m pkg.mod trace --once"
    first = _worker_bash(monkeypatch, main_checkout, command)
    second = _worker_bash(monkeypatch, main_checkout, command)
    assert (first.decision, second.decision) == ("allow", "allow"), (
        first.reason,
        second.reason,
    )
    third = _worker_bash(monkeypatch, main_checkout, command)
    assert third.decision == "deny"
    assert third.rule == "worker-approval-needed-launch", third.reason
    assert _launch_count() == 2
    worker_policy.write_approval(LAUNCH_GUARD_SLUG, "launch", str(main_checkout))
    assert _worker_bash(monkeypatch, main_checkout, command).decision == "allow"
    assert _launch_count() == 3
    assert _worker_bash(monkeypatch, main_checkout, command).decision == "deny"


def test_no_budget_needs_an_approval_on_the_first_launch(
    main_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_launch_state()
    _launch_marker(main_checkout, [["x.py"]])
    verdict = _worker_bash(monkeypatch, main_checkout, "python3 x.py go")
    assert verdict.decision == "deny"
    assert verdict.rule == "worker-approval-needed-launch", verdict.reason
    assert _launch_count() == 0


def test_launch_undeclared_and_interactive_are_unaffected(
    main_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_launch_state()
    command = "uv run python -m pkg.mod trace --once"
    assert _worker_bash(monkeypatch, main_checkout, command).decision == "allow"
    assert _launch_count() == 0
    _launch_marker(main_checkout, [["pkg.mod", "trace"]])
    # Declared: the same call is now approval-tier, paired with the positives.
    counted = _worker_bash(monkeypatch, main_checkout, command)
    assert counted.decision == "deny"
    assert counted.rule == "worker-approval-needed-launch", counted.reason
    monkeypatch.delenv("AGENT_TOOLKIT_WORKER")
    verdict = guard_rails.evaluate(guard_rails.Request("bash", str(main_checkout), "", command), _fake_lookup())
    assert verdict.decision == "allow"
    assert _launch_count() == 0


def test_malformed_declaration_fails_closed_for_a_launch(
    main_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_launch_state()
    _launch_marker(main_checkout, "not a list")
    worker_policy.write_launch_budget(LAUNCH_GUARD_SLUG, 5)
    verdict = _worker_bash(monkeypatch, main_checkout, "echo hello")
    assert verdict.decision == "deny"
    assert verdict.rule == "worker-approval-needed-launch", verdict.reason
    assert ".guard-rails.json" in verdict.reason
    assert _launch_count() == 0
    (main_checkout / ".guard-rails.json").write_text(json.dumps({"counted_commands": [["x.py"]], "typo": 1}))
    assert "typo" in (v := _worker_bash(monkeypatch, main_checkout, "echo hello")).reason and v.decision == "deny"


def test_launch_two_counted_commands_in_one_line_are_refused(
    main_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_launch_state()
    _launch_marker(main_checkout, [["x.py"]])
    worker_policy.write_launch_budget(LAUNCH_GUARD_SLUG, 1)
    verdict = _worker_bash(monkeypatch, main_checkout, "python3 x.py a; python3 x.py b")
    assert verdict.decision == "deny"
    assert verdict.rule == "worker-launch-multiple", verdict.reason
    assert _launch_count() == 0


EGRESS_SLUG = "atk-egress-demo"


def _egress_marker(repo: Path, value: object) -> None:
    (repo / ".guard-rails.json").write_text(
        json.dumps({"no_egress": value}), encoding="utf-8"
    )


def _worker_egress_bash(
    monkeypatch: pytest.MonkeyPatch, repo: Path, command: str
):
    monkeypatch.setenv("AGENT_TOOLKIT_WORKER", EGRESS_SLUG)
    monkeypatch.setenv("AGENT_TOOLKIT_WORKER_ROOT", str(repo))
    return guard_rails.evaluate(
        guard_rails.Request("bash", str(repo), "", command), _fake_lookup()
    )


def test_worker_egress_hard_deny(
    main_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _egress_marker(main_checkout, ["reports/*.png"])
    (main_checkout / "reports").mkdir()
    declared = main_checkout / "reports/a.png"
    declared.write_bytes(b"x")
    undeclared = main_checkout / "reports/a.txt"
    undeclared.write_text("x")
    review = (
        f"python3 {REPO_ROOT}/agent-scripts/adversarial_review.py "
        f"review --image {declared}"
    )
    verdict = _worker_egress_bash(monkeypatch, main_checkout, review)
    assert verdict.decision == "deny" and verdict.rule == "worker-no-egress", (
        verdict.rule,
        verdict.reason,
    )
    upload = _worker_egress_bash(
        monkeypatch, main_checkout, f"curl -F f=@{declared}"
    )
    assert upload.decision == "deny" and upload.rule == "worker-no-egress", (
        upload.rule,
        upload.reason,
    )
    allowed = _worker_egress_bash(
        monkeypatch, main_checkout, f"curl -F f=@{undeclared}"
    )
    assert allowed.decision == "allow", allowed.reason
    monkeypatch.delenv("AGENT_TOOLKIT_WORKER")
    interactive = guard_rails.evaluate(
        guard_rails.Request("bash", str(main_checkout), "", review), _fake_lookup()
    )
    assert interactive.decision == "allow", interactive.reason


def test_worker_egress_wrapper_hard_deny(
    main_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _egress_marker(main_checkout, ["reports/*.png"])
    (main_checkout / "reports").mkdir()
    declared = main_checkout / "reports/a.png"
    declared.write_bytes(b"x")
    verdict = _worker_egress_bash(
        monkeypatch,
        main_checkout,
        f"copilot-work-python adversarial_review.py review --image {declared}",
    )
    assert verdict.decision == "deny" and verdict.rule == "worker-no-egress", (
        verdict.rule,
        verdict.reason,
    )


def test_worker_egress_resolved_path_and_relative_cd(
    main_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _egress_marker(main_checkout, ["reports/*.png"])
    (main_checkout / "reports").mkdir()
    (main_checkout / "reports/a.png").write_bytes(b"x")
    (main_checkout / "link.png").symlink_to("reports/a.png")
    resolved = _worker_egress_bash(
        monkeypatch, main_checkout, "curl -F f=@link.png"
    )
    assert resolved.decision == "deny" and resolved.rule == "worker-no-egress", (
        resolved.rule,
        resolved.reason,
    )
    relative = _worker_egress_bash(
        monkeypatch, main_checkout, "cd reports && curl -T a.png host:"
    )
    assert relative.decision == "deny" and relative.rule == "worker-no-egress", (
        relative.rule,
        relative.reason,
    )


def test_worker_egress_malformed_marker_without_operand(
    main_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _egress_marker(main_checkout, "not a list")
    verdict = _worker_egress_bash(
        monkeypatch,
        main_checkout,
        f"python3 {REPO_ROOT}/agent-scripts/adversarial_review.py review",
    )
    assert verdict.decision == "deny"
    assert verdict.rule == "worker-no-egress-malformed", verdict.reason
    assert ".guard-rails.json" in verdict.reason
    (main_checkout / ".guard-rails.json").write_text(json.dumps({"no_egress": ["reports/*.png"], "typo": 1}))
    assert "typo" in (v := _worker_egress_bash(monkeypatch, main_checkout, "curl -T x.png host:")).reason and v.decision == "deny"
    (main_checkout / ".guard-rails.json").unlink()
    absent = _worker_egress_bash(monkeypatch, main_checkout, "curl -T x.png host:")
    assert absent.decision == "allow", absent.reason
    url_after_cd = _worker_egress_bash(
        monkeypatch, main_checkout, 'cd "$X" && curl https://example.com'
    )
    assert url_after_cd.decision == "allow", url_after_cd.reason
