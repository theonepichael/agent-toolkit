#!/usr/bin/env python3
"""Forwarder parity: the old ``dev_status.py`` path must behave exactly like ``work_tracker.py``.

The old CLI path stays installed for the switch-over window as a script-only
forwarder: it prints one stderr line, then runs ``work_tracker_impl.main()``
with argv untouched. This test pins that promise end to end through the
*installed* layout rather than the source files -- the links come from
``links.toml``'s own rows, expanded by ``link_inspect`` exactly as the installer
does, and the commands are invoked through those links.

For a representative command set (``render``, ``show``, ``list``, a numeric
``--if-rev`` mutation, a refused mutation, and a fixture ``start``/``review``/
``approve``) the case command runs through both entry points from two copies of
one byte-identical store snapshot. They must produce byte-identical stdout
(usage/help text excepted -- argparse derives the prog name from the entry
point), the same exit code and the same resulting store, with the forwarder
adding exactly one stderr line.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "agent-scripts"
STORE_REL = Path(".agent-toolkit") / "data" / "backlog"
TOOLKIT_SCRIPTS_REL = Path(".agent-toolkit") / "scripts"

sys.path.insert(0, str(SCRIPTS))
import link_inspect  # noqa: E402

FORWARDER_LINE = (
    "dev_status.py is now work_tracker.py; "
    "this forwarder is removed once every machine is switched"
)

# Two items at rev 7, no claims: nothing in this fixture makes a read-only
# command advance the revision, so the numeric mutation below can pin it.
SNAPSHOT_ITEMS = {
    "schema_version": 2,
    "items": [
        {
            "id": "fixture-alpha",
            "summary": "fixture item that walks the lifecycle",
            "status": "open",
            "category": "chore",
            "created": "2026-01-02",
            "updated": "2026-01-02",
            "blocked_by": [],
            "related_files": [],
        },
        {
            "id": "fixture-beta",
            "summary": "fixture item that only gets read",
            "status": "open",
            "category": "chore",
            "created": "2026-01-03",
            "updated": "2026-01-03",
            "blocked_by": [],
            "related_files": [],
        },
    ],
}

START = ["start", "fixture-alpha", "--allow-main"]
REVIEW = ["review", "fixture-alpha"]
APPROVE = ["approve", "fixture-alpha"]

# (label, argv, prerequisite commands that must succeed first, expected exit code)
CASES = [
    ("render", ["render"], [], 0),
    ("show", ["show", "fixture-alpha"], [], 0),
    ("list", ["list"], [], 0),
    (
        "numeric-if-rev mutation",
        ["update", "1", '{"summary": "renamed by the parity run"}', "--if-rev", "7"],
        [],
        0,
    ),
    (
        "refused mutation",
        ["update", "1", '{"summary": "stale"}', "--if-rev", "6"],
        [],
        1,
    ),
    ("start", START, [], 0),
    ("review", REVIEW, [START], 0),
    ("approve", APPROVE, [START, REVIEW], 0),
]


def _write_store(home: Path) -> None:
    """Write the fixture snapshot into this home's backlog store."""
    data_dir = home / STORE_REL
    data_dir.mkdir(parents=True)
    (data_dir / "_meta.json").write_text(json.dumps({"rev": 7}))
    (data_dir / "_machine_id").write_text("0ee2ec8d")
    (data_dir / "items.json").write_text(json.dumps(SNAPSHOT_ITEMS))


def _install_links(home: Path) -> Path:
    """Lay out this home's scripts directory from ``links.toml``.

    Expanded through ``link_inspect`` (the same parser and ``dir``/dest rules
    the installer uses) rather than globbing ``agent-scripts/*.py``: a row
    dropped from ``links.toml`` -- say the forwarder's -- must break this test,
    since a machine installed from the same table would not have the entry
    point at all.
    """
    scripts_dir = home / TOOLKIT_SCRIPTS_REL
    scripts_dir.mkdir(parents=True)
    for spec in link_inspect.load_links(REPO / "links.toml"):
        for src, dest, _relative in link_inspect.iter_concrete_links(
            spec, repo_root=REPO, home=home
        ):
            if dest.parent != scripts_dir:
                continue
            dest.symlink_to(src)
    assert (scripts_dir / "dev_status.py").is_symlink(), "forwarder row missing"
    assert (scripts_dir / "work_tracker.py").is_symlink(), "work_tracker row missing"
    return scripts_dir


def _run(
    scripts_dir: Path, home: Path, entry: str, argv: list[str]
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, str(scripts_dir / entry), *argv],
        cwd=home,
        env={
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "WORK_TRACKER_AGENT": "1",
            "WORK_TRACKER_RECAP_DISABLE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
        check=False,
    )


# Wall-clock stamps: ``worked_by``/history/journal rows record when they
# happened, and two identical runs cannot share them.
VOLATILE_KEYS = {"at", "at_iso", "ts", "timestamp"}
# A claim names the claiming process -- its pid, ancestor chain and liveness
# stamps -- so only the stable ownership fields can be compared.
VOLATILE_CLAIM_KEYS = {"pid", "ancestors", "claimed_at", "last_active"}


def _normalised(value: object) -> object:
    """Recursively drop wall-clock stamps that two identical runs cannot share."""
    if isinstance(value, dict):
        return {
            key: _normalised(item)
            for key, item in sorted(value.items())
            if key not in VOLATILE_KEYS
        }
    if isinstance(value, list):
        return [_normalised(item) for item in value]
    return value


def _store_state(home: Path) -> dict[str, object]:
    """The store's resulting state: the items, the rev, and the journal.

    ``_meta.json`` and the parsed items are the state; the journal is compared
    too (with its stamps and process ids normalized) so a dropped audit event
    fails here rather than passing as "both sides empty".
    """
    data_dir = home / STORE_REL
    items = json.loads((data_dir / "items.json").read_text())
    for item in items["items"]:
        claim = item.get("claimed_by")
        if isinstance(claim, dict):
            item["claimed_by"] = {
                key: value
                for key, value in claim.items()
                if key not in VOLATILE_CLAIM_KEYS
            }
    journal = data_dir / "journal.jsonl"
    rows = (
        [_normalised(json.loads(line)) for line in journal.read_text().splitlines()]
        if journal.exists()
        else []
    )
    return {
        "meta": json.loads((data_dir / "_meta.json").read_text()),
        "items": _normalised(items),
        "journal": rows,
    }


@pytest.mark.allow_real_subprocess  # runs the installed CLI links in a temp HOME
@pytest.mark.parametrize("label,argv,prereqs,expected_rc", CASES, ids=[case[0] for case in CASES])
def test_forwarder_matches_work_tracker(
    label: str, argv: list[str], prereqs: list[list[str]], expected_rc: int
) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        seed = root / "seed"
        seed_scripts = _install_links(seed)
        _write_store(seed)

        # The prerequisite state is built once, through the real entry point,
        # and copied byte for byte into each side. Running the prerequisites
        # twice would leave the two cases starting from independently evolved
        # stores (claim stamps, work history), which is exactly what criterion
        # 2 rules out.
        for prereq in prereqs:
            setup = _run(seed_scripts, seed, "work_tracker.py", prereq)
            assert setup.returncode == 0, (label, prereq, setup.stderr)

        old_home, new_home = root / "old", root / "new"
        old_scripts = _install_links(old_home)
        new_scripts = _install_links(new_home)
        for home in (old_home, new_home):
            shutil.copytree(seed / STORE_REL, home / STORE_REL)

        before = date.today()
        old = _run(old_scripts, old_home, "dev_status.py", argv)
        new = _run(new_scripts, new_home, "work_tracker.py", argv)
        if date.today() != before:
            pytest.skip("the run straddled local midnight; stored dates legitimately differ")

        assert old.returncode == expected_rc, (label, old.stderr)
        assert new.returncode == expected_rc, (label, new.stderr)

        # Byte-identical stdout is the promise; usage/help text is the one
        # documented exception and no case here prints it.
        assert old.stdout == new.stdout, label

        # The forwarder adds exactly one stderr line, ahead of everything the
        # real CLI writes: drop it and the two streams must be identical.
        old_stderr = old.stderr.decode().splitlines(keepends=True)
        assert old_stderr and old_stderr[0].strip() == FORWARDER_LINE, label
        assert "".join(old_stderr[1:]) == new.stderr.decode(), label

        assert _store_state(old_home) == _store_state(new_home), label
