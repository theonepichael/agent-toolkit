#!/usr/bin/env python3
"""The operator's written grant for an unattended foreman run.

``herdr_queue_runner.py authority grant|check|show|revoke`` is the CLI; this
module holds the record and its rules. A grant names one run, one repository
(its main checkout root, so two checkouts that share a directory name stay
distinct), the landing actions the foreman may take without asking, an expiry
and the run's cost cap. The unattended foreman runs ``check`` before every
delegated action and stops when it refuses.

What it is and is not: the operator and the foreman run as the same OS user,
so the record cannot stop a foreman that ignores it. It is a scoped, expiring
grant plus an audit trail, replacing delegation given only in conversation.
``grant`` and ``revoke`` are denied to agent tool calls by the permission seeds
and guard_rails as friction against an accidental self-grant; the operator
runs them from a plain shell or Claude Code's ``!`` prefix.

Every refusal raises :class:`AuthorityError` with a reason fit to show; a
record that is missing, unreadable, malformed, not mode 0600, expired or
expiring within :data:`EXPIRY_MARGIN` never reads as a grant.
"""

from __future__ import annotations

import json
import math
import re
import stat
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import agent_toolkit_paths
import cli_common
import migration_lock
from work_tracker_impl import item_target_root, named_repo_root_for_path
from worktree import resolve_backlog_item

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "writer"

ACTIONS = ("commit", "merge", "push", "gate-pass", "approve", "cleanup")
"""Every action a grant can name."""

EXPIRY_MARGIN = timedelta(minutes=30)
"""A record this close to expiry already refuses, so no landing starts that
could not finish inside the grant."""

_RUN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_LOCK_SITE = "foreman-authority"


class AuthorityError(RuntimeError):
    """A grant that is absent, invalid, or does not cover the request."""


def foreman_dir() -> Path:
    """The foreman's data directory (handoffs, digests, grants, ledgers)."""
    return agent_toolkit_paths.path_for("work-items").parent / "foreman"


def validate_run(run: str) -> str:
    """``run`` when it is a safe file-name stem; refuse anything else."""
    if not _RUN_RE.match(run):
        raise AuthorityError(
            f"run name {run!r} must be letters, digits, '.', '_' or '-', "
            "starting with a letter or digit"
        )
    return run


def record_path(run: str) -> Path:
    """Where the grant for ``run`` lives."""
    return foreman_dir() / f"{validate_run(run)}-authority.json"


def _parse_expiry(value: str) -> datetime:
    """An ISO timestamp; one without an offset is local time."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise AuthorityError(f"expiry {value!r} is not an ISO timestamp") from exc
    return parsed.astimezone(UTC)


def _validate_actions(actions: Iterable[str]) -> list[str]:
    wanted = list(dict.fromkeys(actions))
    if not wanted:
        raise AuthorityError("name at least one action")
    unknown = [action for action in wanted if action not in ACTIONS]
    if unknown:
        raise AuthorityError(
            f"unknown action(s) {', '.join(unknown)}; known: {', '.join(ACTIONS)}"
        )
    return wanted


def _valid_cap(cap: object) -> bool:
    """A positive, finite number: ``watch`` compares spend against it, and a
    NaN or infinite cap would never trip."""
    return (
        not isinstance(cap, bool)
        and isinstance(cap, int | float)
        and math.isfinite(cap)
        and cap > 0
    )


def _read_record(path: Path) -> dict[str, object]:
    """The record at ``path``, validated; any doubt refuses."""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError as exc:
        raise AuthorityError(f"no grant at {path}") from exc
    except OSError as exc:
        raise AuthorityError(f"cannot read {path}: {exc}") from exc
    if mode != 0o600:
        raise AuthorityError(f"{path} is mode {mode:o}, not 600; re-grant it")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AuthorityError(f"cannot parse {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise AuthorityError(f"{path} does not hold a JSON object")
    run, repo, actions, expires = (
        data.get("run"),
        data.get("repo"),
        data.get("actions"),
        data.get("expires"),
    )
    if not isinstance(run, str) or not isinstance(repo, str) or not repo:
        raise AuthorityError(f"{path} is missing its run or repo")
    if not isinstance(actions, list) or not all(isinstance(a, str) for a in actions):
        raise AuthorityError(f"{path} has no valid action list")
    _validate_actions(actions)
    if not isinstance(expires, str):
        raise AuthorityError(f"{path} has no expiry")
    _parse_expiry(expires)
    if not _valid_cap(data.get("cost_cap_total")):
        raise AuthorityError(f"{path} has no valid cost_cap_total")
    return data


def _remaining(record: Mapping[str, object], now: datetime) -> timedelta:
    return _parse_expiry(str(record["expires"])) - now


def load(run: str) -> dict[str, object]:
    """The validated record for ``run``, expired or not.

    A record whose own ``run`` names another run refuses: a grant copied to a
    new name is not a grant for that run.
    """
    path = record_path(run)
    record = _read_record(path)
    if record["run"] != run:
        raise AuthorityError(
            f"{path} is the grant for run {record['run']!r}, not {run!r}"
        )
    return record


def grant(
    run: str,
    repo: str,
    actions: Iterable[str],
    expires: str,
    *,
    cost_cap_total: float,
    now: datetime | None = None,
) -> dict[str, object]:
    """Write the grant for ``run`` and return it.

    ``repo`` is any path inside the repository; the record holds its main
    checkout root. Re-granting the same run replaces its record. A grant
    refuses while another run holds an unexpired grant for the same root
    (one unattended run per repository), or when any other record in the
    directory cannot be read, since it might be one.
    """
    now = now or datetime.now(UTC)
    path = record_path(run)
    wanted = _validate_actions(actions)
    expiry = _parse_expiry(expires)
    if expiry - now <= EXPIRY_MARGIN:
        raise AuthorityError(
            f"expiry {expiry.isoformat()} is within {EXPIRY_MARGIN} of now; "
            "every check would refuse"
        )
    if not _valid_cap(cost_cap_total):
        raise AuthorityError("--cost-cap-total must be a positive, finite number")
    root = named_repo_root_for_path(str(Path(repo).expanduser().absolute()))
    if root is None:
        raise AuthorityError(f"{repo} does not resolve to a repository's main checkout")

    for other in sorted(foreman_dir().glob("*-authority.json")):
        if other == path:
            continue
        record = _read_record(other)
        if record["repo"] == str(root) and _remaining(record, now) > timedelta(0):
            raise AuthorityError(
                f"run {record['run']!r} already holds an unexpired grant for {root} "
                f"({other}); revoke it first"
            )

    record: dict[str, object] = {
        "run": run,
        "repo": str(root),
        "actions": wanted,
        "expires": expiry.isoformat(),
        "granted_at": now.isoformat(),
        "cost_cap_total": cost_cap_total,
    }
    with migration_lock.shared(_LOCK_SITE):
        cli_common.atomic_write_text(
            path, json.dumps(record, indent=2) + "\n", mode=0o600
        )
    return record


def check(
    run: str,
    slug: str,
    actions: Iterable[str],
    *,
    now: datetime | None = None,
) -> dict[str, object]:
    """Return the record when it covers every action for ``slug``; else refuse."""
    now = now or datetime.now(UTC)
    wanted = _validate_actions(actions)
    record = load(run)
    remaining = _remaining(record, now)
    if remaining <= timedelta(0):
        raise AuthorityError(
            f"the grant for run {run!r} expired at {record['expires']}"
        )
    if remaining <= EXPIRY_MARGIN:
        raise AuthorityError(
            f"the grant for run {run!r} expires within {EXPIRY_MARGIN} "
            f"({record['expires']}); no new landing step starts"
        )
    item = resolve_backlog_item(slug)
    if item is None:
        raise AuthorityError(f"no backlog item matches {slug!r}")
    root, reason = item_target_root(item)
    if root is None:
        raise AuthorityError(f"{slug}: {reason}")
    if str(root) != record["repo"]:
        raise AuthorityError(
            f"{slug} targets {root}, but the grant for run {run!r} covers "
            f"{record['repo']}"
        )
    granted = set(cast(list[str], record["actions"]))
    missing = [action for action in wanted if action not in granted]
    if missing:
        raise AuthorityError(
            f"the grant for run {run!r} does not cover {', '.join(missing)}"
        )
    return record


def revoke(run: str) -> Path:
    """Delete the grant for ``run``; refuse when there is none."""
    path = record_path(run)
    with migration_lock.shared(_LOCK_SITE):
        try:
            path.unlink()
        except FileNotFoundError as exc:
            raise AuthorityError(f"no grant at {path}") from exc
    return path
