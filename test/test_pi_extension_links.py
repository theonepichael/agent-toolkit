#!/usr/bin/env python3
"""Every pi/extensions/*.ts must have a links.toml entry.

Pi loads extensions from ~/.pi/agent/extensions/, so an extension file that
lands in the repo without a matching [[link]] block is never installed. It
looks finished in git and does nothing on the machine.

This has already bitten once: custom-footer.ts was hand-symlinked from the
worktree it was written in, so when that worktree was removed the installed
link dangled and the extension silently stopped loading.

A `dir = true` pi/extensions/* row (e.g. swarm-lib/, holding swarm-tool.ts's
internal helper modules) is a different animal: it links a whole
subdirectory rather than one loadable `*.ts` file, so it's excluded from the
per-file checks below and given its own existence check instead. It exists
specifically so pi's one-level discovery scan never tries to load those
helpers as their own extensions -- they don't export a factory function --
which is exactly the "Failed to load extension" regression the
swarm-picker/swarm-scheduling/swarm-herdr split first shipped with.

Standing exception: herdr-agent-state.ts in the installed directory is
installed by herdr itself, not by this repo's installer -- the [[managed_dir]] entry for
~/.pi/agent/extensions ignore-lists it. The tests below pin both halves of
that arrangement.
"""

import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
EXTENSIONS_DIR = REPO_ROOT / "pi" / "extensions"
LINKS_TOML = REPO_ROOT / "links.toml"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "agent-scripts"))

import check_toolkit_paths as c  # noqa: E402
import link_inspect  # noqa: E402


@dataclass(frozen=True)
class ScriptProblem:
    path: str
    script: str | None
    reason: str


def _installed_pi_scripts(root: Path) -> set[str]:
    """Script destinations a Pi install actually declares."""
    installed: set[str] = set()
    for spec in link_inspect.load_links(root / "links.toml"):
        if spec.dir or spec.harness not in (None, "pi"):
            continue
        prefix = "~/.agent-toolkit/scripts/"
        if spec.dest.startswith(prefix) and spec.dest.endswith(".py"):
            installed.add(spec.dest[len(prefix) :])
    return installed


def _script_problems(
    root: Path, files: list[str], installed: set[str]
) -> list[ScriptProblem]:
    problems: list[ScriptProblem] = []
    for rel in files:
        for ref in c.ts_script_references((root / rel).read_text()):
            if ref.script is None:
                problems.append(ScriptProblem(rel, None, "unresolved"))
            elif ref.script not in installed:
                problems.append(ScriptProblem(rel, ref.script, "not-installed"))
    return problems


def _write_ts(root: Path, rel: str, text: str) -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return rel


def _pi_extension_links() -> list[dict[str, object]]:
    data = tomllib.loads(LINKS_TOML.read_text())
    return [
        link
        for link in data.get("link", [])
        if str(link.get("src", "")).startswith("pi/extensions/")
    ]


def _linked_extension_file_sources() -> set[str]:
    """Sources of plain-file extension links — excludes `dir = true` rows,
    which link a whole subdirectory (e.g. swarm-tool.ts's internal helper
    modules) rather than a single loadable `*.ts` extension, so they don't
    belong in the same set as the `on_disk` `.ts` glob these checks compare
    against."""
    return {str(link["src"]) for link in _pi_extension_links() if not link.get("dir")}


def test_every_extension_is_linked() -> None:
    on_disk = {f"pi/extensions/{p.name}" for p in EXTENSIONS_DIR.glob("*.ts")}
    linked = _linked_extension_file_sources()

    unlinked = sorted(on_disk - linked)
    assert not unlinked, (
        f"pi extensions with no links.toml entry: {unlinked} — "
        'add a [[link]] block with harness = "pi" so install.py installs them'
    )


def test_no_link_points_at_a_missing_extension() -> None:
    on_disk = {f"pi/extensions/{p.name}" for p in EXTENSIONS_DIR.glob("*.ts")}
    dangling = sorted(_linked_extension_file_sources() - on_disk)
    assert not dangling, f"links.toml references missing pi extensions: {dangling}"


def test_no_extension_dir_link_points_at_a_missing_directory() -> None:
    dangling = sorted(
        str(link["src"])
        for link in _pi_extension_links()
        if link.get("dir") and not (REPO_ROOT / str(link["src"])).is_dir()
    )
    assert not dangling, (
        f"links.toml `dir = true` pi extension source(s) missing: {dangling}"
    )


def _pi_extensions_managed_dir_ignores() -> list[tuple[str, ...]]:
    data = tomllib.loads(LINKS_TOML.read_text())
    return [
        tuple(entry.get("ignore", ()))
        for entry in data.get("managed_dir", [])
        if entry.get("dest") == "~/.pi/agent/extensions"
    ]


def test_herdr_agent_state_ignore_entry_survives() -> None:
    ignores = _pi_extensions_managed_dir_ignores()
    assert ignores, "managed_dir entry for ~/.pi/agent/extensions is missing"
    assert any("herdr-agent-state.ts" in entry for entry in ignores), (
        "herdr-agent-state.ts is installed by herdr, not this repo — without "
        "it in the managed_dir ignore list, install.py --check-links reports "
        "the file as unmanaged and plain installs treat the directory as drift"
    )


def test_extension_links_target_the_pi_harness() -> None:
    data = tomllib.loads(LINKS_TOML.read_text())
    wrong = sorted(
        link["src"]
        for link in data.get("link", [])
        if link.get("src", "").startswith("pi/extensions/")
        and link.get("harness") != "pi"
    )
    assert not wrong, f'pi extension links missing harness = "pi": {wrong}'


# ── script paths named inside extensions ────────────────────────────────────


@pytest.mark.parametrize(
    ("source", "script"),
    [
        (
            'const P = "python3 ~/.agent-toolkit/scripts/bogus_literal.py prune*";\n',
            "bogus_literal.py",
        ),
        (
            'const P = join(homedir(), ".agent-toolkit", "scripts", '
            '"bogus_join.py");\n',
            "bogus_join.py",
        ),
        (
            'const P = join(\n  homedir(),\n  ".agent-toolkit",\n  "scripts",\n'
            '  "bogus_split.py",\n);\n',
            "bogus_split.py",
        ),
        (
            'const P = path.resolve(\n  homedir(),\n  ".agent-toolkit",\n'
            '  "scripts",\n  "bogus_resolve.py",\n);\n',
            "bogus_resolve.py",
        ),
    ],
)
def test_bogus_script_in_each_path_form_fails(
    tmp_path: Path, source: str, script: str
) -> None:
    rel = _write_ts(tmp_path, "pi/extensions/bogus.ts", source)
    assert {(p.path, p.script, p.reason) for p in _script_problems(
        tmp_path, [rel], {"work_tracker.py"}
    )} == {(rel, script, "not-installed")}


def test_unresolved_script_reference_fails_with_positive_controls(
    tmp_path: Path,
) -> None:
    rel = _write_ts(
        tmp_path,
        "pi/extensions/dynamic.ts",
        'const A = join(homedir(), ".agent-toolkit", "scripts", SCRIPT);\n'
        'const B = "~/.agent-toolkit/data/grill/<slug>-plan.md";\n'
        'const C = "python3 ~/.agent-toolkit/scripts/work_tracker.py show";\n',
    )
    problems = _script_problems(tmp_path, [rel], {"work_tracker.py"})
    assert {(p.script, p.reason) for p in problems} == {(None, "unresolved")}
    assert "work_tracker.py" in {
        ref.script for ref in c.ts_script_references((tmp_path / rel).read_text())
    }


def test_non_script_join_argument_is_ignored(tmp_path: Path) -> None:
    rel = _write_ts(
        tmp_path,
        "pi/extensions/other-dir.ts",
        'const P = join(homedir(), ".agent-toolkit", "scripts-backup", '
        '"bogus.py");\n',
    )
    assert _script_problems(tmp_path, [rel], {"work_tracker.py"}) == []


def test_harness_gated_destination_does_not_count_as_installed(
    tmp_path: Path,
) -> None:
    (tmp_path / "links.toml").write_text(
        '[[link]]\nsrc = "agent-scripts/work_tracker.py"\n'
        'dest = "~/.agent-toolkit/scripts/work_tracker.py"\n'
        '[[link]]\nsrc = "agent-scripts/opencode_trust.py"\n'
        'dest = "~/.agent-toolkit/scripts/opencode_trust.py"\n'
        'harness = "opencode"\n'
        '[[link]]\nsrc = "pi/extensions"\n'
        'dest = "~/.pi/agent/extensions"\ndir = true\n'
        '[[link]]\nsrc = "agent-scripts/dir_only.py"\n'
        'dest = "~/.agent-toolkit/scripts/dir_only.py"\ndir = true\n'
    )
    installed = _installed_pi_scripts(tmp_path)
    assert installed == {"work_tracker.py"}
    rel = _write_ts(
        tmp_path,
        "pi/extensions/gated.ts",
        'const P = join(homedir(), ".agent-toolkit", "scripts", '
        '"opencode_trust.py");\n',
    )
    problems = _script_problems(tmp_path, [rel], installed)
    assert {(p.script, p.reason) for p in problems} == {
        ("opencode_trust.py", "not-installed")
    }


def test_real_extensions_only_name_installed_scripts() -> None:
    rels = [
        str(path.relative_to(REPO_ROOT)) for path in EXTENSIONS_DIR.rglob("*.ts")
    ]
    assert rels, "no pi extensions found to scan"
    assert _script_problems(REPO_ROOT, rels, _installed_pi_scripts(REPO_ROOT)) == []

    found = {
        (rel, ref.script)
        for rel in rels
        for ref in c.ts_script_references((REPO_ROOT / rel).read_text())
    }
    assert {
        ("pi/extensions/custom-footer.ts", "work_tracker.py"),
        ("pi/extensions/adversarial-review-tool.ts", "adversarial_review.py"),
        ("pi/extensions/guard-rails.ts", "guard_rails.py"),
        ("pi/extensions/decision-registry-tool.ts", "decision_registry.py"),
        ("pi/extensions/permission-gate.ts", "dev_status.py"),
    } <= found
