"""Filesystem orphan discovery for dead links the install history never recorded.

The history only records symlinks the installer creates fresh; links that
predate the state directory (or were re-pointed) have no entry, so a removed
links.toml row leaves a dangling link the manifest-only finder cannot see.
These tests cover the bounded destination-folder scan, its keep rules, the
read-only audit report, and the existing cleanup path.
"""

import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "agent-scripts"))
sys.path.insert(0, str(REPO))

import install  # noqa: E402
import link_inspect  # noqa: E402


def _repo(root: Path) -> Path:
    repo = root / "repo"
    (repo / "agent-scripts").mkdir(parents=True)
    (repo / "links.toml").write_text("")
    (repo / "install.py").write_text("")
    (repo / "agent-scripts" / "link_inspect.py").write_text("")
    (repo / ".git").mkdir()
    return repo


def _ctx(repo: Path, home: Path) -> install.Context:
    return install.Context(
        repo_root=repo,
        home=home,
        opts=install.Options(harnesses=("claude",)),
        manifest=install.Manifest(
            home / ".local" / "state" / "agent-toolkit" / "history.jsonl"
        ),
        reporter=install.Reporter(),
        system="Linux",
        is_wsl=False,
    )


@pytest.fixture
def offline(monkeypatch):
    for name in (
        "capture_service_baseline",
        "enable_managed_services",
        "capture_git_hooks_path_baseline",
        "install_global_git_hooks_path",
    ):
        monkeypatch.setattr(install, name, lambda *a, **k: None)


@pytest.fixture
def no_fsync(monkeypatch):
    monkeypatch.setattr(os, "fsync", lambda fd: None)


def _source(repo: Path, rel: str) -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(rel + "\n")
    return path


def test_install_cleans_unrecorded_dead_links_and_keeps_every_guard_case(
    tmp_path, offline, no_fsync, capsys, monkeypatch
):
    home = tmp_path / "home"
    home.mkdir()
    repo = _repo(tmp_path)
    (repo / "links.toml").write_text(
        '[[link]]\nsrc = "claude/commands/current.md"\n'
        'dest = "~/.claude/commands/current.md"\nharness = "claude"\n\n'
        '[[link]]\nsrc = "claude/skills/current/SKILL.md"\n'
        'dest = "~/.claude/skills/current/SKILL.md"\nharness = "claude"\n\n'
        '[[link]]\nsrc = "mac/mac.md"\n'
        'dest = "~/.claude/commands/mac.md"\n'
        'harness = "claude"\nplatform = "mac"\n'
    )
    _source(repo, "claude/commands/current.md")
    _source(repo, "claude/commands/live.md")
    _source(repo, "claude/skills/current/SKILL.md")
    specs = [
        install.LinkSpec(
            src="claude/commands/current.md",
            dest="~/.claude/commands/current.md",
            harness="claude",
        ),
        install.LinkSpec(
            src="claude/skills/current/SKILL.md",
            dest="~/.claude/skills/current/SKILL.md",
            harness="claude",
        ),
        install.LinkSpec(
            src="mac/mac.md",
            dest="~/.claude/commands/mac.md",
            harness="claude",
            platform="mac",
        ),
    ]
    ctx = _ctx(repo, home)
    install.run_install(ctx, specs)

    commands = home / ".claude" / "commands"
    removed = commands / "removed.md"
    removed.symlink_to(repo / "claude" / "commands" / "removed.md")
    nested = home / ".claude" / "skills" / "removed" / "SKILL.md"
    nested.parent.mkdir(parents=True)
    nested.symlink_to(repo / "claude" / "skills" / "removed" / "SKILL.md")
    outside = commands / "outside.md"
    outside.symlink_to(tmp_path / "outside" / "gone.md")
    live = commands / "live.md"
    live.symlink_to(repo / "claude" / "commands" / "live.md")
    gated = commands / "mac.md"
    gated.symlink_to(repo / "mac" / "mac.md")
    unreadable = commands / "unreadable.md"
    unreadable.symlink_to(repo / "claude" / "commands" / "unreadable.md")

    kept = [outside, live, gated, unreadable]
    kept_targets = {path: os.readlink(path) for path in kept}
    for path in kept:
        assert path.is_symlink()
    all_targets = {p: os.readlink(p) for p in (removed, nested, *kept)}
    real_readlink = os.readlink

    def flaky(path, *a, **k):
        if Path(path) == unreadable:
            raise PermissionError("denied")
        return real_readlink(path, *a, **k)

    monkeypatch.setattr(link_inspect.os, "readlink", flaky)

    assert install.do_check_links(ctx) == 1
    out = capsys.readouterr().out
    assert "orphaned (2)" in out
    assert "~/.claude/commands/removed.md" in out
    assert "~/.claude/skills/removed/SKILL.md" in out
    for path in kept:
        assert ctx.display(path) not in out
    for path, target in all_targets.items():
        assert path.is_symlink(), "the audit must be read-only"
        assert real_readlink(path) == target

    capsys.readouterr()
    install.run_install(ctx, specs)
    assert not removed.is_symlink()
    assert not nested.is_symlink()
    for path in kept:
        assert path.is_symlink(), f"kept link was removed: {path}"
        assert real_readlink(path) == kept_targets[path]
    assert install.do_check_links(ctx) == 0


def test_cleanup_keeps_a_link_repointed_after_the_scan(
    tmp_path, offline, no_fsync, monkeypatch
):
    home = tmp_path / "home"
    home.mkdir()
    repo = _repo(tmp_path)
    current = _source(repo, "claude/commands/current.md")
    specs = [
        install.LinkSpec(
            src="claude/commands/current.md",
            dest="~/.claude/commands/current.md",
            harness="claude",
        )
    ]
    ctx = _ctx(repo, home)
    install.run_install(ctx, specs)
    dest = home / ".claude" / "commands" / "removed.md"
    dest.symlink_to(repo / "claude" / "commands" / "removed.md")
    real_find = install._find_orphaned_links

    def find_then_repoint(ctx_, links):
        found = real_find(ctx_, links)
        assert dest in found
        dest.unlink()
        dest.symlink_to(current)
        return found

    monkeypatch.setattr(install, "_find_orphaned_links", find_then_repoint)
    install._cleanup_orphaned_links(ctx, install.gather_links(ctx, specs))

    assert dest.is_symlink()
