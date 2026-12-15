"""Tests for foreman_authority.py: the operator's grant for an unattended run.

Repository resolution is a git subprocess, which the sandbox blocks, so the
tests patch the resolver seams (``resolve_cli_repo_path`` for the grant's
``--repo``, ``item_target_root`` for the checked item) and the backlog lookup;
the record itself is real files under a temp foreman directory.
"""

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402, F401

import foreman_authority  # noqa: E402
import herdr_queue_runner  # noqa: E402

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
ROOT = Path("/work/agent-toolkit")
TWIN = Path("/elsewhere/agent-toolkit")  # same directory name, other checkout
ITEMS = {
    "atk-in-repo": ROOT,
    "atk-in-twin": TWIN,
}


@pytest.fixture
def grants(tmp_path, monkeypatch):
    """A temp foreman dir, with the resolvers mapped to fixed roots."""
    monkeypatch.setattr(foreman_authority, "foreman_dir", lambda: tmp_path)
    monkeypatch.setattr(
        foreman_authority,
        "resolve_cli_repo_path",
        lambda path: (
            (ROOT, None)
            if path.startswith(str(ROOT))
            else (None, f"{path} does not resolve to a repository's main checkout")
        ),
    )
    monkeypatch.setattr(
        foreman_authority,
        "resolve_backlog_item",
        lambda slug: {"id": slug} if slug in ITEMS or slug == "atk-unresolved" else None,
    )
    monkeypatch.setattr(
        foreman_authority,
        "item_target_root",
        lambda item: (ITEMS[item["id"]], None)
        if item["id"] in ITEMS
        else (None, "related_files resolve to multiple repositories"),
    )
    return tmp_path


def _grant(run="run-a", actions=("merge", "push"), hours=2.0, cost_cap_total=5.0):
    expires = (NOW + timedelta(hours=hours)).isoformat()
    return foreman_authority.grant(
        run,
        str(ROOT / "agent-scripts"),
        actions,
        expires,
        cost_cap_total=cost_cap_total,
        now=NOW,
    )


def _refused(call) -> str:
    with pytest.raises(foreman_authority.AuthorityError) as ctx:
        call()
    return str(ctx.value)


def test_grant_records_the_main_checkout_root_mode_0600(grants):
    record = _grant()
    path = grants / "run-a-authority.json"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    on_disk = json.loads(path.read_text())
    assert on_disk == record
    assert on_disk["repo"] == str(ROOT)
    assert on_disk["actions"] == ["merge", "push"]
    assert on_disk["cost_cap_total"] == 5.0


def test_check_passes_for_a_granted_action_on_the_granted_root(grants):
    _grant()
    record = foreman_authority.check("run-a", "atk-in-repo", ["merge", "push"], now=NOW)
    assert record["run"] == "run-a"


@pytest.mark.parametrize(
    ("setup", "slug", "actions", "now", "token"),
    [
        ("none", "atk-in-repo", ["merge"], NOW, "no grant"),
        ("grant", "atk-in-repo", ["approve"], NOW, "approve"),
        ("grant", "atk-in-twin", ["merge"], NOW, str(TWIN)),
        ("grant", "atk-missing", ["merge"], NOW, "atk-missing"),
        ("grant", "atk-unresolved", ["merge"], NOW, "multiple repositories"),
        ("grant", "atk-in-repo", ["merge"], NOW + timedelta(hours=3), "expired"),
        ("grant", "atk-in-repo", ["merge"], NOW + timedelta(minutes=95), "expires within"),
    ],
    ids=[
        "missing-record",
        "ungranted-action",
        "same-name-other-checkout",
        "unknown-slug",
        "unresolvable-item",
        "expired",
        "expiring-within-margin",
    ],
)
def test_check_refuses(grants, setup, slug, actions, now, token):
    if setup == "grant":
        _grant()
    reason = _refused(lambda: foreman_authority.check("run-a", slug, actions, now=now))
    assert token in reason


def test_check_refuses_a_record_that_is_not_0600(grants):
    _grant()
    path = grants / "run-a-authority.json"
    os.chmod(path, 0o644)
    assert "644" in _refused(
        lambda: foreman_authority.check("run-a", "atk-in-repo", ["merge"], now=NOW)
    )


def test_regrant_tightens_a_loose_existing_file(grants):
    path = grants / "run-a-authority.json"
    path.write_text("{}")
    os.chmod(path, 0o644)
    _grant()
    assert oct(path.stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize(
    "content",
    ["not json", "[]", json.dumps({"run": "run-a", "repo": str(ROOT)})],
    ids=["unparseable", "not-an-object", "missing-fields"],
)
def test_check_refuses_a_malformed_record(grants, content):
    path = grants / "run-a-authority.json"
    path.write_text(content)
    os.chmod(path, 0o600)
    _refused(lambda: foreman_authority.check("run-a", "atk-in-repo", ["merge"], now=NOW))


def test_a_second_run_cannot_take_the_same_root_until_the_first_expires(grants):
    _grant(run="run-a", hours=2)
    assert "run-a" in _refused(lambda: _grant(run="run-b"))
    later = NOW + timedelta(hours=2, minutes=1)
    foreman_authority.grant(
        "run-b",
        str(ROOT),
        ["merge"],
        (later + timedelta(hours=2)).isoformat(),
        cost_cap_total=5.0,
        now=later,
    )
    assert (grants / "run-b-authority.json").exists()


@pytest.mark.parametrize(
    ("kwargs", "token"),
    [
        ({"hours": 0.25}, "within"),
        ({"actions": ("merge", "deploy")}, "deploy"),
        ({"actions": ()}, "at least one"),
        ({"run": "../escape"}, "run name"),
        ({"cost_cap_total": 0.0}, "cost-cap-total"),
        ({"cost_cap_total": float("nan")}, "cost-cap-total"),
        ({"cost_cap_total": float("inf")}, "cost-cap-total"),
    ],
    ids=[
        "expiry-inside-margin",
        "unknown-action",
        "no-actions",
        "bad-run",
        "zero-cap",
        "nan-cap",
        "infinite-cap",
    ],
)
def test_grant_refuses_invalid_requests(grants, kwargs, token):
    assert token in _refused(lambda: _grant(**kwargs))
    assert list(grants.iterdir()) == []


@pytest.mark.regression(
    "foreman-grant-copied-to-another-run",
    "Failed: DID NOT RAISE AuthorityError",
)
def test_check_refuses_a_record_copied_under_another_run_name(grants):
    _grant(run="run-a")
    copy = grants / "run-b-authority.json"
    copy.write_bytes((grants / "run-a-authority.json").read_bytes())
    os.chmod(copy, 0o600)
    assert "run-a" in _refused(
        lambda: foreman_authority.check("run-b", "atk-in-repo", ["merge"], now=NOW)
    )


@pytest.mark.parametrize(
    "cap", ["NaN", "null", '"5"'], ids=["nan", "missing", "string"]
)
def test_check_refuses_a_record_without_a_finite_cap(grants, cap):
    _grant()
    path = grants / "run-a-authority.json"
    record = path.read_text().replace('"cost_cap_total": 5.0', f'"cost_cap_total": {cap}')
    path.write_text(record)
    assert "cost_cap_total" in _refused(
        lambda: foreman_authority.check("run-a", "atk-in-repo", ["merge"], now=NOW)
    )


def test_grant_refuses_a_path_outside_any_repository(grants):
    reason = _refused(
        lambda: foreman_authority.grant(
            "run-a",
            "/not/a/repo",
            ["merge"],
            (NOW + timedelta(hours=2)).isoformat(),
            cost_cap_total=5.0,
            now=NOW,
        )
    )
    assert "/not/a/repo" in reason


def test_revoke_removes_the_grant_and_check_then_refuses(grants):
    _grant()
    foreman_authority.revoke("run-a")
    assert not (grants / "run-a-authority.json").exists()
    _refused(lambda: foreman_authority.check("run-a", "atk-in-repo", ["merge"], now=NOW))
    _refused(lambda: foreman_authority.revoke("run-a"))


def test_cli_check_exit_status(grants, monkeypatch, capsys):
    """The foreman acts on the exit status: 0 granted, 1 refused."""
    real_check = foreman_authority.check
    monkeypatch.setattr(
        foreman_authority,
        "check",
        lambda run, slug, actions: real_check(run, slug, actions, now=NOW),
    )
    _grant()
    argv = ["herdr_queue_runner.py", "authority", "check", "--run", "run-a", "--slug"]
    monkeypatch.setattr(sys, "argv", [*argv, "atk-in-repo", "--action", "merge", "push"])
    herdr_queue_runner.main()
    monkeypatch.setattr(sys, "argv", [*argv, "atk-in-repo", "--action", "approve"])
    with pytest.raises(SystemExit) as ctx:
        herdr_queue_runner.main()
    assert ctx.value.code == 1
    assert "approve" in capsys.readouterr().err
