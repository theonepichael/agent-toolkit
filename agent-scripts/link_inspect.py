#!/usr/bin/env python3
"""link_inspect.py — link inspection, path classification, drift finding,
and the self-contained audit assembly for install.py's ``--check-links``
audit and link_drift_check.py's SessionStart hook.

The drift-*finding* logic was extracted verbatim from install.py's
links.toml-audit region so it is reusable without importing the 5300-line
installer. Nothing here prints or exits; every function is
catch-and-classify, and findings come back as plain data (bucket → message
lines, raw Paths). The pure TOML parsing (``load_links``/
``load_managed_dirs``), triple expansion, applicability gating, and the
manifest reader joined them so links.toml has exactly one parser: the
Context-coupled adapters — display formatting delegation, manifest
construction — stay behind as wrappers in install.py, which keeps the
``do_check_links`` entrypoint and the ``_cleanup_orphaned_links``
repair/deletion execution.

``audit_links`` is the one consolidated assembly entrypoint: it reads
links.toml and the history manifest and stats live destinations, so it does
real filesystem I/O — what it never does is print, exit, or mutate. Callers
supply the machine facts (platform booleans, harnesses, profile) and get
findings back as plain data.

Interface preserved for existing callers: install.py re-exports every moved
name (``install.CHECK_BUCKETS``, ``install.audit_links``, ...), so
tests and callers resolve them through ``install`` exactly as before.

std library only; Python 3.12+. See ``test_link_inspect.py`` beside this
file for the isolated unit coverage; ``test/test_install.py`` still owns
the end-to-end audit coverage through the unchanged entrypoint.
"""

import ast
import contextlib
import fnmatch
import hashlib
import json
import os
import stat
import tomllib
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypeGuard

import agent_toolkit_paths
import harness_spec

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "reader"

# ── links.toml row schema ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class LinkSpec:
    """One row of ``links.toml``: a repo file and where it gets linked."""

    src: str
    dest: str
    harness: str | None = None
    platform: str | None = None
    wsl: str | None = None
    profile_exclude: tuple[str, ...] = ()
    dir: bool = False


@dataclass(frozen=True)
class ManagedDirSpec:
    """One row of ``links.toml``: a directory this repo owns exclusively.

    Exclusivity is opt-in rather than inferred. Inferring it from every link's
    ``dest.parent`` surfaces 230 unmanaged entries to find 2 real ones, 68 of
    them in ``$HOME`` alone, because seven separate rows happen to land there.
    """

    dest: str
    ignore: tuple[str, ...] = ()


JUNK_SUFFIXES = ("~", ".swp", ".swo", ".tmp")

# Destinations this repo used to symlink into the checkout and no longer does
# (`~/.gemini/config/hooks.json` is a copy-once seed now). Retired, not
# orphaned: generic orphan cleanup treats a non-symlink destination as ours to
# remove, so without this exemption it would delete the migrated live copy (or
# our own still-unmigrated link) on any run. Kept in this module rather than
# install.py because the audit is also consumed by `link_drift_check.py`, which
# cannot import the installer.
RETIRED_LINK_DESTS: tuple[str, ...] = ("~/.gemini/config/hooks.json",)


def retired_dest_paths(home: Path) -> set[Path]:
    """Return :data:`RETIRED_LINK_DESTS` expanded against ``home``."""
    return {expand_dest(dest, home) for dest in RETIRED_LINK_DESTS}


def expand_dest(dest: str, home: Path) -> Path:
    """Expand a ``links.toml`` destination against ``home``.

    Explicit rather than :func:`os.path.expanduser` so the destination
    tracks the context's home directory (which tests point at a temporary
    one) instead of the process environment.
    """
    if dest == "~":
        return home
    if dest.startswith("~/"):
        return home / dest[2:]
    return Path(dest)


# ── path classification ───────────────────────────────────────────────────────


def is_symlink(path: Path) -> bool:
    """Return whether ``path`` is a symlink, catching OSError when unreadable."""
    try:
        return path.is_symlink()
    except OSError:
        return False


def path_exists(path: Path) -> bool:
    """Return whether ``path`` exists, catching OSError when unreadable."""
    try:
        return path.exists()
    except OSError:
        return False


def link_target(dest: Path) -> Path:
    """Return what ``dest`` points at, as an absolute path.

    ``symlink`` only ever writes absolute targets, but a link placed there
    by hand may be relative — resolve those against the link's own
    directory the way the kernel does, rather than against the cwd.
    """
    target = Path(os.readlink(dest))
    return target if target.is_absolute() else dest.parent / target


def same_path(left: Path, right: Path) -> bool:
    """Compare two paths that may or may not exist, ignoring symlinked parents.

    A plain string comparison is the common case; the ``resolve`` fallback
    catches an installer run whose repo path reached the link through a
    symlink (a symlinked home, ``/tmp`` → ``/private/tmp`` on macOS), which
    would otherwise read as a wrong target.
    """
    if left == right:
        return True
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return False


def implied_repo_root(target: Path, relative_src: str) -> Path | None:
    """Return the repo root ``target`` implies, if it ends with ``relative_src``.

    ``/home/u/agent-toolkit-wt/claude/global-instructions.md`` with a
    ``claude/global-instructions.md`` entry implies ``/home/u/agent-toolkit-wt``.
    None if the tail doesn't match, which means the link points at
    something unrelated rather than at the same file in a different
    checkout.
    """
    tail = Path(relative_src).parts
    parts = target.parts
    if len(parts) <= len(tail) or parts[-len(tail) :] != tail:
        return None
    return Path(*parts[: -len(tail)])


def is_repo_checkout(root: Path) -> bool:
    """Return whether ``root`` looks like a checkout of this repo family —
    the standalone agent-toolkit checkout or the dotfiles repo checkout it
    ships inside."""
    return (root / "links.toml").is_file() and (root / "install.py").is_file()


def is_agent_toolkit_checkout(root: Path) -> bool:
    """Return whether ``root`` is an agent-toolkit checkout specifically.

    :func:`is_repo_checkout` also matches the sibling repo this one ships
    inside, which shares its two markers; ``agent-scripts/link_inspect.py``
    (this module) exists only in agent-toolkit.
    """
    return (
        is_repo_checkout(root)
        and (root / "agent-scripts" / "link_inspect.py").is_file()
    )


def _resolved_live_target(live: Path) -> Path | None:
    """``live`` with ``..`` and symlinks resolved, or None if it cannot be.

    An existing target resolves in full, so a final-component symlink is
    judged on where it really points. A dangling target (the usual orphan:
    its source was deleted) resolves through its longest existing prefix,
    which covers a renamed nested skill whose whole directory ``git rm``
    removed. The prefix is found on the raw path, so a symlink is resolved
    before any ``..`` after it; only a missing entry steps up, and any other
    ``OSError`` (unreadable or non-directory component) propagates. None
    when a missing component is ``..`` or the prefix is not a directory.
    """
    existing = live
    missing: list[str] = []
    while True:
        try:
            os.lstat(existing)
            break
        except FileNotFoundError:
            if existing == existing.parent:
                return None
            missing.append(existing.name)
            existing = existing.parent
    if not missing:
        return Path(os.path.realpath(live, strict=True))
    if ".." in missing:
        return None
    prefix = Path(os.path.realpath(existing, strict=True))
    if not prefix.is_dir():
        return None
    return prefix.joinpath(*reversed(missing))


def _resolved_lexical(path: Path) -> Path:
    """``path`` with its longest existing prefix resolved through symlinks."""
    path = Path(os.path.normpath(path))
    existing = path
    missing: list[str] = []
    while not os.path.lexists(existing) and existing != existing.parent:
        missing.append(existing.name)
        existing = existing.parent
    return Path(os.path.realpath(existing), *reversed(missing))


def same_file_in_moved_checkout(live: Path, recorded: Path) -> bool:
    """Whether ``live`` is ``recorded``'s file after this repo's checkout moved.

    The install history keeps a link's source as it was when the link was
    created. After the checkout moves (the flat ``~/Workspace/agent-toolkit``
    to the nested ``~/Workspace/agent-toolkit/agent-toolkit``), reinstalls
    point the live link into the new checkout while the history still names
    the old path, so an exact comparison wrongly treats agent-toolkit's own
    link as claimed by someone else.

    True only when the resolved live target sits in an agent-toolkit
    checkout (the nearest repo checkout above it, with no fallback to an
    outer one), its path inside that checkout has at least two components,
    ``recorded`` ends with that same path, and the recorded root is not
    inside any existing agent-toolkit checkout. Any filesystem error fails
    closed (False), so the link is kept.
    """
    try:
        resolved = _resolved_live_target(live)
        if resolved is None:
            return False
        checkout = next(
            (anc for anc in resolved.parents if is_repo_checkout(anc)), None
        )
        if checkout is None or not is_agent_toolkit_checkout(checkout):
            return False
        tail = resolved.relative_to(checkout).parts
        recorded_parts = Path(os.path.normpath(recorded)).parts
        if len(tail) < 2 or recorded_parts[-len(tail) :] != tail:
            return False
        recorded_root = _resolved_lexical(Path(*recorded_parts[: -len(tail)]))
        inside_a_checkout = any(
            os.path.isdir(anc) and is_agent_toolkit_checkout(anc)
            for anc in recorded_root.parents
        )
    except (OSError, ValueError, RuntimeError):
        return False
    else:
        return not inside_a_checkout


def is_main_checkout(root: Path) -> bool:
    """Return whether ``root`` is the repo's primary checkout, not a worktree.

    `git worktree add` gives a worktree a `.git` *file* holding a `gitdir:`
    pointer, while the primary checkout keeps `.git` as a directory. That
    difference is the whole test, and reading it costs one stat -- no git
    subprocess, which keeps this usable from the audit and from a test suite
    that blocks real subprocess calls.
    """
    try:
        return (root / ".git").is_dir()
    except OSError:
        return False


# ── links.toml scope constants ───────────────────────────────────────────

VALID_HARNESSES = harness_spec.ALL_NAMES
VALID_PROFILES = ("personal", "work")
DEFAULT_PROFILE = "personal"

_LINK_FIELDS = {
    "src",
    "dest",
    "harness",
    "platform",
    "wsl",
    "profile_exclude",
    "dir",
}

_MANAGED_DIR_FIELDS = {"dest", "ignore"}


# ── links.toml parsing ──────────────────────────────────────────────────


def load_links(path: Path) -> list[LinkSpec]:
    """Parse ``links.toml`` into an ordered list of link specs.

    Unknown keys and bad values are rejected loudly rather than ignored — a
    typo'd gate (``harnes = "claude"``) would otherwise silently widen a
    link to every run.

    Args:
        path: Path to the TOML table.

    Returns:
        The specs, in file order.

    Raises:
        ValueError: If the file is malformed or an entry is invalid.
    """
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"{path}: {exc}") from exc

    rows = data.get("link", [])
    if not isinstance(rows, list):
        raise TypeError(f"{path}: expected a [[link]] array")

    specs: list[LinkSpec] = []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise TypeError(f"{path}: entry {index} is not a table")
        unknown = sorted(set(row) - _LINK_FIELDS)
        if unknown:
            raise ValueError(f"{path}: entry {index} has unknown key(s): {unknown}")
        for required in ("src", "dest"):
            if not isinstance(row.get(required), str) or not row[required]:
                raise ValueError(f"{path}: entry {index} is missing '{required}'")
        harness = row.get("harness")
        if harness is not None and harness not in VALID_HARNESSES:
            raise ValueError(f"{path}: entry {index} has unknown harness {harness!r}")
        os_gate = row.get("platform")
        if os_gate is not None and os_gate not in ("mac", "linux"):
            raise ValueError(f"{path}: entry {index} has unknown platform {os_gate!r}")
        wsl = row.get("wsl")
        if wsl is not None and wsl not in ("only", "exclude"):
            raise ValueError(f"{path}: entry {index} has unknown wsl value {wsl!r}")
        excluded = row.get("profile_exclude", [])
        if not isinstance(excluded, list) or any(
            profile not in VALID_PROFILES for profile in excluded
        ):
            raise ValueError(f"{path}: entry {index} has invalid profile_exclude")
        dir_flag = row.get("dir", False)
        if not isinstance(dir_flag, bool):
            raise TypeError(f"{path}: entry {index} has non-bool 'dir'")
        specs.append(
            LinkSpec(
                src=row["src"],
                dest=row["dest"],
                harness=harness,
                platform=os_gate,
                wsl=wsl,
                profile_exclude=tuple(excluded),
                dir=dir_flag,
            )
        )
    return specs


def load_managed_dirs(path: Path) -> list[ManagedDirSpec]:
    """Parse the ``[[managed_dir]]`` rows declaring directories we own exclusively.

    Mirrors :func:`load_links` in refusing to guess — unknown keys and bad
    values are rejected loudly, because a typo'd row would otherwise silently
    widen or narrow the audit. An absent table is not an error: every
    ``links.toml`` predating this mechanism has none, and the audit then finds
    nothing declared.

    Args:
        path: Path to the TOML table.

    Returns:
        The specs, in file order.

    Raises:
        ValueError: If the file is malformed or an entry is invalid.
    """
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"{path}: {exc}") from exc

    rows = data.get("managed_dir", [])
    if not isinstance(rows, list):
        raise TypeError(f"{path}: expected a [[managed_dir]] array")

    specs: list[ManagedDirSpec] = []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise TypeError(f"{path}: managed_dir entry {index} is not a table")
        unknown = sorted(set(row) - _MANAGED_DIR_FIELDS)
        if unknown:
            raise ValueError(
                f"{path}: managed_dir entry {index} has unknown key(s): {unknown}"
            )
        dest = row.get("dest")
        if not isinstance(dest, str) or not dest:
            raise ValueError(f"{path}: managed_dir entry {index} is missing 'dest'")
        raw_ignore = row.get("ignore", [])
        if not isinstance(raw_ignore, list) or any(
            not isinstance(item, str) or not item for item in raw_ignore
        ):
            raise ValueError(f"{path}: managed_dir entry {index} has invalid 'ignore'")
        specs.append(ManagedDirSpec(dest=dest, ignore=tuple(raw_ignore)))
    return specs


# ── machine scoping and state resolution ─────────────────────────────────


def detect_wsl(system: str) -> bool:
    """Return whether this is a WSL kernel (as opposed to native Linux)."""
    if system != "Linux":
        return False
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        return "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        return False


def manifest_path(home: Path) -> Path:
    """Return the history-manifest path installs write under ``home``.

    The directory name ("agent-toolkit") is load-bearing:
    both repos' install.py write a symlink-creation manifest under a shared
    state directory, and orphan-cleanup deletes any manifest-recorded symlink
    the reading repo's own links.toml doesn't produce — a shared name means
    each repo's install treats the OTHER repo's still-wanted symlinks as its
    own stale orphans and deletes them. Reproduced directly: a fresh machine
    with the origin repo installed, then agent-toolkit installed on top,
    lost the origin repo's personal-only scripts with no warning under --quiet. Giving
    agent-toolkit its own state directory makes this permanently impossible,
    not just during a one-time cutover. install.py (the writer) and
    link_drift_check.py (the auditor) both resolve the path through this
    function, so the writer and the reader can never disagree.
    """
    return home / ".local" / "state" / "agent-toolkit" / "history.jsonl"


def read_manifest_entries(path: Path) -> list[dict[str, object]]:
    """Read every recorded entry from a history manifest, oldest first.

    Unparseable lines are dropped rather than raising: a truncated last line
    (power loss mid-append) must not make the whole history unrollbackable. A
    missing file (no run has ever recorded anything yet) returns an empty list
    rather than raising ``FileNotFoundError`` — callers on the normal (non-
    rollback) install path hit this on a fresh machine and have no external
    existence guard of their own.
    """
    if not path.is_file():
        return []
    entries: list[dict[str, object]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            entries.append(parsed)
    return entries


@dataclass(frozen=True)
class ComposedCopyBaseline:
    """Strict ownership record for one composed-instructions destination."""

    state: str
    sha256: str | None = None
    error_text: str | None = None


def is_valid_composed_sha256(digest: object) -> TypeGuard[str]:
    """Return whether an object is a lowercase 64-character SHA-256."""
    return (
        isinstance(digest, str)
        and len(digest) == 64
        and all(char in "0123456789abcdef" for char in digest)
    )


def inspect_composed_copy_manifest(
    manifest_path: Path, dest: Path
) -> ComposedCopyBaseline:
    """Inspect exact-destination copy history for drift-safe composition.

    This intentionally differs from ``read_manifest_entries``: compose and
    audit can only use a baseline they can trust, while rollback keeps the
    tolerant reader that survives unrelated truncated history.
    """
    try:
        text = manifest_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ComposedCopyBaseline("missing")
    except (OSError, UnicodeDecodeError) as exc:
        return ComposedCopyBaseline("manifest-error", error_text=str(exc))

    dest_text = str(dest)
    latest_sha: str | None = None
    found = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        if parsed.get("kind") != "file-copied" or parsed.get("dest") != dest_text:
            continue
        found = True
        if "sha256" not in parsed:
            latest_sha = None
            continue
        digest = parsed.get("sha256")
        if not is_valid_composed_sha256(digest):
            return ComposedCopyBaseline(
                "manifest-error",
                error_text="manifest contains an invalid composed-file digest",
            )
        latest_sha = digest

    if not found:
        return ComposedCopyBaseline("missing")
    if latest_sha is not None:
        return ComposedCopyBaseline("digest", sha256=latest_sha)
    return ComposedCopyBaseline("legacy")


def format_path(path: Path, home: Path) -> str:
    """Render ``path`` with the home directory shortened back to ``~``.

    install.py's ``Context.display`` delegates here, so the installer's
    report and any other consumer (the drift hook's cached findings) render
    destinations identically.
    """
    try:
        return f"~/{path.relative_to(home)}"
    except ValueError:
        return str(path)


def link_applies(
    spec: LinkSpec,
    *,
    harnesses: Iterable[str],
    is_mac: bool,
    is_linux: bool,
    is_wsl: bool,
    profile: str,
) -> bool:
    """Return whether ``spec`` should be linked for this machine/options.

    The environment inputs arrive pre-resolved (a harness *set*, platform
    booleans, the profile) rather than bundled in a run Context, so both the
    installer and the SessionStart hook gate identically without either
    importing the other's plumbing.
    """
    harness_set = frozenset(harnesses)
    if spec.harness is not None and spec.harness not in harness_set:
        return False
    if spec.platform == "mac" and not is_mac:
        return False
    if spec.platform == "linux" and not is_linux:
        return False
    if spec.wsl == "exclude" and is_wsl:
        return False
    if spec.wsl == "only" and not is_wsl:
        return False
    return profile not in spec.profile_exclude


def iter_concrete_links(
    spec: LinkSpec, *, repo_root: Path, home: Path
) -> Iterator[tuple[Path, Path, str]]:
    """Expand one ``links.toml`` row into concrete ``(src, dest, relative_src)`` triples.

    A normal row (``dir`` unset) yields exactly one triple. A ``dir=true``
    row recursively globs its source directory, skipping plain subdirectory
    entries (walked into, never linked themselves) and junk — dot files and
    editor swap/backup files — so those never get symlinked in. A missing,
    empty, or unreadable source directory yields nothing, with no error and
    no special-casing: see the plan's cleanup design for why "can't confirm"
    and "confirmed empty" are deliberately not distinguished.
    """
    src_root = repo_root / spec.src
    dest_root = expand_dest(spec.dest, home)
    if not spec.dir:
        yield src_root, dest_root, spec.src
        return
    try:
        candidates = sorted(src_root.rglob("*"))
    except OSError:
        return
    for path in candidates:
        if not (path.is_file() or path.is_symlink()):
            continue
        if path.name.startswith(".") or path.name.endswith(JUNK_SUFFIXES):
            continue
        relative = path.relative_to(src_root)
        yield path, dest_root / relative, f"{spec.src}/{relative}"


def _applies_kwargs(
    harnesses: Iterable[str],
    is_mac: bool,
    is_linux: bool,
    is_wsl: bool,
    profile: str,
) -> dict[str, object]:
    """Bundle the machine facts into one kwargs dict for the scoping calls."""
    return dict(
        harnesses=harnesses,
        is_mac=is_mac,
        is_linux=is_linux,
        is_wsl=is_wsl,
        profile=profile,
    )


def dir_applies(
    dir_spec: ManagedDirSpec,
    specs: Sequence[LinkSpec],
    *,
    repo_root: Path,
    home: Path,
    harnesses: Iterable[str],
    is_mac: bool,
    is_linux: bool,
    is_wsl: bool,
    profile: str,
) -> bool:
    """Return whether a declared directory is in scope for this run.

    A declared directory inherits its harness, platform, WSL, and profile
    scoping from the ``[[link]]`` rows whose destinations fall inside it,
    rather than carrying gating fields of its own. Reusing
    :func:`link_applies` picks up all four for free. A directory no row targets
    is audited unconditionally, since there is no evidence to gate on.
    """
    directory = expand_dest(dir_spec.dest, home)
    related = [
        spec for spec in specs if expand_dest(spec.dest, home).is_relative_to(directory)
    ]
    if not related:
        return True
    scope = _applies_kwargs(harnesses, is_mac, is_linux, is_wsl, profile)
    return any(link_applies(spec, **scope) for spec in related)  # type: ignore[arg-type]


def gather_links(
    specs: Sequence[LinkSpec],
    *,
    repo_root: Path,
    home: Path,
    harnesses: Iterable[str],
    is_mac: bool,
    is_linux: bool,
    is_wsl: bool,
    profile: str,
) -> list[tuple[Path, Path, str, bool]]:
    """Expand every ``links.toml`` row into concrete triples, once per run.

    Computed for every spec regardless of whether it applies to this run's
    machine/harness selection — the fourth element flags that separately.
    Creation and collision-detection only look at the applicable triples;
    orphan-detection's "still expected" set spans every triple regardless,
    so a harness/platform-gated row is never misreported as removed. This
    single pass feeds all three, rather than each recomputing its own
    expansion independently.
    """
    scope = _applies_kwargs(harnesses, is_mac, is_linux, is_wsl, profile)
    instructions = instructions_source(repo_root, home)
    result: list[tuple[Path, Path, str, bool]] = []
    for spec in specs:
        applicable = link_applies(spec, **scope)  # type: ignore[arg-type]
        for src, dest, rel in iter_concrete_links(spec, repo_root=repo_root, home=home):
            if rel == PERSONAL_OVERLAY_SRC_REL:
                src = instructions
            result.append((src, dest, rel, applicable))
    return result


# ── consolidated audit entry point ──────────────────────────────────────


@dataclass(frozen=True)
class LinkFinding:
    """One render-free audit finding with structured, kind-specific facts.

    ``kind`` selects the applicable optional fields. ``path`` is always the
    audited destination, managed root, or unmanaged child; raw paths stay
    unformatted until :func:`render_findings` adapts the record for display.
    """

    kind: str
    path: Path
    repo_source_path: Path | None = None
    symlink_target_path: Path | None = None
    managed_dir_root: Path | None = None
    managed_dir_decl: str | None = None
    entry_kind: str | None = None
    error_text: str | None = None
    drift: str | None = None
    source_missing: bool = False
    importers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Reject records missing the facts their finding variant requires."""
        required: dict[str, tuple[str, ...]] = {
            CHECK_BUCKET_NEVER_INSTALLED: ("repo_source_path",),
            CHECK_BUCKET_NOT_A_SYMLINK: ("repo_source_path", "entry_kind"),
            CHECK_BUCKET_WRONG_TARGET: ("repo_source_path", "symlink_target_path"),
            CHECK_BUCKET_BROKEN_SOURCE: ("repo_source_path", "symlink_target_path"),
            CHECK_BUCKET_UNMANAGED: ("managed_dir_root", "managed_dir_decl"),
        }
        for field in required.get(self.kind, ()):
            if getattr(self, field) is None:
                raise ValueError(f"{self.kind} finding requires {field}")
        if self.kind == CHECK_BUCKET_ORPHANED and (
            self.symlink_target_path is None and self.entry_kind is None
        ):
            raise ValueError("orphaned finding requires a target or entry kind")
        if (
            self.kind == CHECK_BUCKET_UNMANAGED
            and self.error_text is not None
            and self.path != self.managed_dir_root
        ):
            raise ValueError("unreadable managed finding path must be its root")


@dataclass(frozen=True)
class LinkAuditResult:
    """What one full link audit produced: typed findings plus the
    aggregates that are deliberately *not* findings (see
    :func:`check_applicable_links` for ``foreign``)."""

    findings: list[LinkFinding]
    foreign: dict[Path, int]
    dirs_audited: int


def collect_link_findings(
    *,
    repo_root: Path,
    home: Path,
    harnesses: Iterable[str],
    is_mac: bool,
    is_linux: bool,
    is_wsl: bool,
    profile: str,
    manifest_file: Path,
    report_uninstalled: bool = True,
    force_uninstalled: bool = False,
    specs: Sequence[LinkSpec] | None = None,
    managed_dirs: Sequence[ManagedDirSpec] | None = None,
) -> LinkAuditResult:
    """Run the full read-only link audit and return typed findings.

    The one assembly sequence, shared by every consumer: install.py's
    ``do_check_links`` (through :func:`audit_links`, which renders) and the
    drift hook (which renders its own way), so the two can never drift
    apart about what counts as drift.

    Parameters mirror :func:`audit_links` exactly minus ``format_path``;
    in particular ``specs``/``managed_dirs`` only skip re-parsing
    links.toml for a caller that already parsed the table (the drift hook
    fingerprints it) — the machine facts and ``manifest_file`` are always
    live inputs to applicability gating and the orphan/backup checks.

    Returns:
        The typed findings, the per-other-checkout link counts, and how many
        declared directories were audited. Malformed links.toml propagates
        the parsers' ``ValueError``/``TypeError`` so the caller decides how
        loudly to fail.
    """
    links_toml = repo_root / "links.toml"
    if specs is None:
        specs = load_links(links_toml)
    if managed_dirs is None:
        managed_dirs = load_managed_dirs(links_toml)
    scope = _applies_kwargs(harnesses, is_mac, is_linux, is_wsl, profile)
    links = gather_links(  # type: ignore[arg-type]
        specs, repo_root=repo_root, home=home, **scope
    )
    entries = read_manifest_entries(manifest_file)
    applicable, foreign = check_applicable_links(
        links,
        repo_root=repo_root,
        manifest_entries=entries,
        report_uninstalled=report_uninstalled,
        home=home,
        specs=specs,
        force_uninstalled=force_uninstalled,
    )
    orphaned = check_orphaned_links(
        links, manifest_entries=entries, home=home, repo_root=repo_root
    )
    unmanaged, dirs_audited = check_unmanaged_files(
        managed_dirs,
        links,
        home=home,
        dir_applies=lambda dir_spec: dir_applies(  # type: ignore[arg-type]
            dir_spec, specs, repo_root=repo_root, home=home, **scope
        ),
        manifest_entries=entries,
    )
    stale = check_composed_instructions(
        links,
        repo_root=repo_root,
        home=home,
        manifest_file=manifest_file,
    )
    return LinkAuditResult(
        findings=[*applicable, *orphaned, *unmanaged, *stale],
        foreign=foreign,
        dirs_audited=dirs_audited,
    )


def render_findings(
    findings: Iterable[LinkFinding],
    format_path: Callable[[Path], str],
    *,
    repo_root: Path | None = None,
) -> dict[str, list[str]]:
    """Render typed findings into the audit's bucket-of-messages shape.

    The one place the ``f"{format_path(path)} — {detail}"`` composition
    lives, so consumers cannot disagree about presentation. All
    :data:`CHECK_BUCKETS` keys are present (empty list when a bucket found
    nothing) and each bucket keeps the findings list's order, matching
    what the pre-rendered construction appended in the same sequence.

    ``repo_root`` supplies the absolute repository path the escalated
    bucket's fix command names — an absolute path the caller already knows,
    not a cwd assumption (a session may start anywhere).
    """
    buckets: dict[str, list[str]] = {bucket: [] for bucket in CHECK_BUCKETS}
    for finding in findings:
        if finding.kind == CHECK_BUCKET_NEVER_INSTALLED:
            detail = (
                f"{finding.repo_source_path} exists in the repo but was never linked "
                "here; run install.sh to link it"
            )
        elif finding.kind == CHECK_BUCKET_UNINSTALLED_IMPORTED:
            fix = (
                f"python3 {repo_root}/install.py"
                if repo_root is not None
                else "run install.py"
            )
            detail = (
                f"{finding.repo_source_path} exists in the repo but was never linked "
                f"here, and {', '.join(finding.importers)} imports it — session-start "
                f"code that needs it will fail with ModuleNotFoundError; "
                f"fix now: {fix}"
            )
        elif finding.kind == CHECK_BUCKET_NOT_A_SYMLINK:
            detail = (
                f"a real {finding.entry_kind} sits where a symlink to "
                f"{finding.repo_source_path} belongs; the next install run would "
                "back it up and replace it"
            )
        elif finding.kind == CHECK_BUCKET_WRONG_TARGET:
            detail = (
                f"points at {finding.symlink_target_path}, but links.toml says "
                f"{finding.repo_source_path}"
            )
        elif finding.kind == CHECK_BUCKET_BROKEN_SOURCE:
            suffix = (
                "in the repo (dangling symlink)"
                if finding.source_missing
                else "(dangling symlink)"
            )
            detail = f"links to {finding.symlink_target_path}, which no longer exists {suffix}"
        elif finding.kind == CHECK_BUCKET_ORPHANED:
            detail = (
                f"still symlinked → {finding.symlink_target_path}"
                if finding.symlink_target_path is not None
                else f"still present as a real {finding.entry_kind}"
            )
            detail = f"no links.toml entry produces it anymore; {detail}"
        elif finding.kind == CHECK_BUCKET_UNMANAGED:
            if finding.error_text is not None:
                detail = (
                    f"declared exclusive, but unreadable ({finding.error_text}), so "
                    "it could not be audited"
                )
            else:
                detail = (
                    f"{finding.managed_dir_decl} is declared exclusive to this repo, "
                    "but no links.toml entry produces it"
                )
        elif finding.kind == CHECK_BUCKET_STALE_COMPOSED:
            if finding.drift == "external-drift":
                detail = (
                    "external-drift: contains content not written by the last recorded toolkit "
                    "composition; move only the external block into the resolved "
                    "personal overlay, remove this generated file, and rerun"
                )
            elif finding.drift == "unknown-drift":
                detail = (
                    "unknown-drift: differs from the current composition and has no trusted "
                    "recorded digest; remove or restore the generated file after "
                    "preserving external text, then rerun"
                )
            elif finding.drift == "manifest-error":
                detail = f"manifest-error: history manifest could not be checked ({finding.error_text})"
            elif finding.drift == "live-error":
                detail = (
                    f"live-error: composed file could not be read or is not a regular "
                    f"file ({finding.error_text}); repair or restore it before rerunning"
                )
            else:
                reason = (
                    f"could not be checked ({finding.error_text})"
                    if finding.error_text is not None
                    else "no longer matches CORE_INSTRUCTIONS.md plus "
                    "personal-instructions.md"
                )
                detail = f"{reason}; run install.py to recompose it"
        else:
            raise ValueError(f"unknown finding kind: {finding.kind}")
        buckets[finding.kind].append(f"{format_path(finding.path)} — {detail}")
    return buckets


def audit_links(
    *,
    repo_root: Path,
    home: Path,
    harnesses: Iterable[str],
    is_mac: bool,
    is_linux: bool,
    is_wsl: bool,
    profile: str,
    manifest_file: Path,
    format_path: Callable[[Path], str],
    report_uninstalled: bool = True,
    force_uninstalled: bool = False,
    specs: Sequence[LinkSpec] | None = None,
    managed_dirs: Sequence[ManagedDirSpec] | None = None,
) -> tuple[dict[str, list[str]], dict[Path, int], int]:
    """Run the full read-only link audit and return its findings as plain data.

    Self-contained — it parses ``links.toml`` and stats live destinations, so
    it does real filesystem I/O — but it never prints, exits, or mutates.
    The assembly sequence lives here and nowhere else: install.py's
    ``do_check_links`` delegates its computation to this call (keeping its
    own printing), and the drift hook calls it directly, so the two consumers
    can never drift apart about what counts as drift.

    Args:
        repo_root: This checkout's root — the target live links are expected
            to point at.
        home: The home directory destinations expand against.
        harnesses: The harness selection in scope (``do_check_links`` widens
            no-``--harness`` to every harness; see install.py).
        manifest_file: The history manifest's path (read for orphans,
            never-installed, and live-backup exemptions).
        format_path: Renders a Path for a findings message (pure formatting).
        report_uninstalled: Also flag destinations the manifest never
            recorded creating; see :func:`check_applicable_links`.
        force_uninstalled: Also flag missing destinations for unprovisioned
            harnesses when report_uninstalled is set.
        specs, managed_dirs: Pre-parsed links.toml rows, for a caller that
            already parsed the table (the drift hook fingerprints it); parsed
            here when omitted.

    Returns:
        The findings by bucket, the per-other-checkout link counts (see
        :func:`check_applicable_links` — not a finding), and how many
        declared directories were audited. Malformed links.toml propagates
        the parsers' ``ValueError``/``TypeError`` so the caller decides how
        loudly to fail.

    The findings themselves are constructed (and best asserted) through
    :func:`collect_link_findings`'s typed records; this entrypoint is the
    string-rendering adapter over it.
    """
    result = collect_link_findings(
        repo_root=repo_root,
        home=home,
        harnesses=harnesses,
        is_mac=is_mac,
        is_linux=is_linux,
        is_wsl=is_wsl,
        profile=profile,
        manifest_file=manifest_file,
        report_uninstalled=report_uninstalled,
        force_uninstalled=force_uninstalled,
        specs=specs,
        managed_dirs=managed_dirs,
    )
    return (
        render_findings(result.findings, format_path, repo_root=repo_root),
        result.foreign,
        result.dirs_audited,
    )


# ── drift finding ─────────────────────────────────────────────────────────────

CHECK_BUCKET_BROKEN_SOURCE = "broken-source"
CHECK_BUCKET_WRONG_TARGET = "wrong-target"
CHECK_BUCKET_NOT_A_SYMLINK = "not-a-symlink"
CHECK_BUCKET_ORPHANED = "orphaned"
CHECK_BUCKET_UNMANAGED = "unmanaged"
CHECK_BUCKET_NEVER_INSTALLED = "never-installed"
CHECK_BUCKET_UNINSTALLED_IMPORTED = "uninstalled-imported"
CHECK_BUCKET_STALE_COMPOSED = "stale-composed"

CHECK_BUCKETS = (
    CHECK_BUCKET_BROKEN_SOURCE,
    CHECK_BUCKET_WRONG_TARGET,
    CHECK_BUCKET_NOT_A_SYMLINK,
    CHECK_BUCKET_ORPHANED,
    CHECK_BUCKET_UNMANAGED,
    CHECK_BUCKET_NEVER_INSTALLED,
    CHECK_BUCKET_UNINSTALLED_IMPORTED,
    CHECK_BUCKET_STALE_COMPOSED,
)


# The links.toml src whose destinations are every harness's global
# instructions file. When the user keeps a personal overlay, those
# destinations link the composed file instead (see
# :func:`instructions_source`). install.py imports this constant rather than
# keeping its own copy.
PERSONAL_OVERLAY_SRC_REL = "claude/CORE_INSTRUCTIONS.md"

COMPOSED_INSTRUCTIONS_MARKER = (
    "<!-- Composed by agent-toolkit's install.py: claude/CORE_INSTRUCTIONS.md "
    "above, personal-instructions.md below. Do not edit this file; edit those "
    "and re-run the installer. -->"
)


PERSONAL_INSTRUCTIONS_REL = "personal-instructions.md"
COMPOSED_INSTRUCTIONS_REL = "generated/CORE_INSTRUCTIONS.md"


def personal_instructions_path(home: Path) -> Path:
    """The user-authored overlay: ``<toolkit-root>/personal-instructions.md``.

    The installer only ever reads it. Raises ``ValueError`` for a relative
    ``AGENT_TOOLKIT_HOME``.
    """
    try:
        root = agent_toolkit_paths.toolkit_root(home)
    except agent_toolkit_paths.LayoutError as exc:
        raise ValueError(str(exc)) from exc
    return root / PERSONAL_INSTRUCTIONS_REL


def composed_instructions_path(home: Path) -> Path:
    """Where install writes core + overlay: ``<toolkit-root>/generated/``."""
    return personal_instructions_path(home).parent / COMPOSED_INSTRUCTIONS_REL


def compose_instructions(core_text: str, overlay_text: str) -> str:
    """Core, the do-not-edit marker, then the overlay, each unmodified."""
    core = core_text.rstrip("\n")
    overlay = overlay_text.rstrip("\n")
    return f"{core}\n\n{COMPOSED_INSTRUCTIONS_MARKER}\n\n{overlay}\n"


def instructions_source(repo_root: Path, home: Path) -> Path:
    """What the instruction destinations link: the composed file when an
    overlay exists (any entry at its path, so a non-file there fails loudly
    at compose time instead of silently linking bare core), else the core."""
    if os.path.lexists(personal_instructions_path(home)):
        return composed_instructions_path(home)
    return repo_root / PERSONAL_OVERLAY_SRC_REL


def personal_overlay_composed_target(home: Path) -> Path:
    """The file dotfiles actually composes and links ``PERSONAL_OVERLAY_SRC_REL``'s
    destinations to while it still provisions them on a machine with both
    repos checked out; the audit accepts it as correct until then."""
    return home / "dotfiles" / "claude" / "global-instructions.md"


def read_regular_file(path: Path) -> tuple[str, bytes | None, str | None]:
    """Read a regular file while distinguishing absence, special paths, and errors."""
    try:
        live_stat = path.lstat()
    except FileNotFoundError:
        return "missing", None, None
    except OSError as exc:
        return "error", None, str(exc)
    if not stat.S_ISREG(live_stat.st_mode):
        return "error", None, "path is not a regular file"
    try:
        return "present", path.read_bytes(), None
    except OSError as exc:
        return "error", None, str(exc)


def check_composed_instructions(
    links: Iterable[tuple[Path, Path, str, bool]],
    *,
    repo_root: Path,
    home: Path,
    manifest_file: Path,
) -> list[LinkFinding]:
    """Flag a composed instructions file that no longer matches core + overlay.

    Only when an applicable link uses it: core or the overlay changed since
    the last install, which is the one thing a link check cannot see. A file
    that cannot be read is reported too, never read as current.
    """
    composed = composed_instructions_path(home)
    if not any(
        applicable and rel == PERSONAL_OVERLAY_SRC_REL and same_path(src, composed)
        for src, _dest, rel, applicable in links
    ):
        return []
    live_state, current, live_error = read_regular_file(composed)
    if live_state == "missing":
        return []
    if live_state == "error":
        return [
            LinkFinding(
                CHECK_BUCKET_STALE_COMPOSED,
                composed,
                error_text=live_error,
                drift="live-error",
            )
        ]
    baseline = inspect_composed_copy_manifest(manifest_file, composed)
    if baseline.state == "manifest-error":
        return [
            LinkFinding(
                CHECK_BUCKET_STALE_COMPOSED,
                composed,
                error_text=baseline.error_text,
                drift="manifest-error",
            )
        ]
    try:
        want = compose_instructions(
            (repo_root / PERSONAL_OVERLAY_SRC_REL).read_text(encoding="utf-8"),
            personal_instructions_path(home).read_text(encoding="utf-8"),
        ).encode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [LinkFinding(CHECK_BUCKET_STALE_COMPOSED, composed, error_text=str(exc))]
    if current == want:
        return []
    if baseline.state == "digest":
        live_digest = hashlib.sha256(current).hexdigest()
        if live_digest == baseline.sha256:
            return [LinkFinding(CHECK_BUCKET_STALE_COMPOSED, composed)]
        return [
            LinkFinding(
                CHECK_BUCKET_STALE_COMPOSED,
                composed,
                error_text="contents differ from the last recorded toolkit composition",
                drift="external-drift",
            )
        ]
    return [
        LinkFinding(
            CHECK_BUCKET_STALE_COMPOSED,
            composed,
            error_text="no trusted recorded digest for the composed file",
            drift="unknown-drift",
        )
    ]


def scan_importers(import_dir: Path, module_name: str) -> list[str]:
    """Return the installed modules in ``import_dir`` that import ``module_name``.

    Pure apart from filesystem reads: ast-parses each ``*.py`` file directly
    in the directory (a flat top-level scripts directory — subdirectories are
    package-style layout, out of scope), counting ``import <name>`` and
    ``from <name> import ...`` statements whose top-level name matches —
    top-level and function-local alike, since a guarded import still fails
    when the module is missing. Relative imports (``from . import X``) are
    ignored and documented as such: in a flat top-level directory they are
    not sibling imports of a top-level module. A file that fails to parse is
    skipped, not raised — one broken module must not silence the scan for
    every other one.
    """
    importers: list[str] = []
    try:
        entries = sorted(os.listdir(import_dir))
    except OSError:
        return importers
    for entry in entries:
        if not entry.endswith(".py"):
            continue
        path = import_dir / entry
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
        except (OSError, SyntaxError, ValueError):
            continue
        imported = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(alias.name.split(".")[0] == module_name for alias in node.names):
                    imported = True
                    break
            elif (
                isinstance(node, ast.ImportFrom)
                and node.level == 0
                and node.module
                and node.module.split(".")[0] == module_name
            ):
                imported = True
                break
        if imported:
            importers.append(path.stem)
    return importers


def check_applicable_links(
    links: Sequence[tuple[Path, Path, str, bool]],
    *,
    repo_root: Path,
    manifest_entries: Iterable[dict[str, object]] = (),
    report_uninstalled: bool = False,
    home: Path | None = None,
    specs: Sequence[LinkSpec] | None = None,
    force_uninstalled: bool = False,
) -> tuple[list[LinkFinding], dict[Path, int]]:
    """Report inconsistencies on destinations in scope for this machine.

    Entries whose destination does not exist at all are silently fine by
    default: that is simply a link this machine has not installed (yet), not
    a defect. That is also what makes the widened-harness default safe — an
    entry for a harness that was never provisioned has no destination to
    report on. Passing ``report_uninstalled`` additionally flags a missing
    destination whose source exists but that the manifest has never once
    recorded creating — genuinely never installed, as distinct from a link
    that was installed and later removed (rollback or manual cleanup), which
    a manifest record still explains and which stays silent either way.

    Args:
        links: Every gathered ``(src, dest, rel, applicable)`` triple.
        repo_root: This checkout's root — the target live links are expected
            to point at.
        manifest_entries: The history manifest's recorded entries (only read
            when ``report_uninstalled`` is set).
        report_uninstalled: Also flag destinations the manifest never
            recorded creating; see above.
        home: The home directory to check the personal-overlay exemption
            against (see ``PERSONAL_OVERLAY_SRC_REL``). ``None`` (the
            default, and what every pre-existing caller passes) disables
            the exemption entirely rather than guessing at a home — a unit
            test exercising an unrelated entry has no reason to know about
            the composition convention.
        specs: Optional link declarations to filter never-installed checks to
            provisioned harnesses (unless force_uninstalled is set).
        force_uninstalled: When set, flag missing destinations even for
            unprovisioned harnesses.

    Returns:
        The typed findings (construction order preserved), and a count per
        *other* checkout the live links point into. The second value is not
        a finding: this repo mandates worktree-first development, so running
        the audit from a worktree while the machine's links point at the main
        checkout is the normal case, not a defect (see install.py's
        ``do_check_links``).
    """
    findings: list[LinkFinding] = []
    foreign: dict[Path, int] = {}
    installed_dests: set[Path] = set()
    if report_uninstalled:
        installed_dests = {
            Path(str(entry["dest"]))
            for entry in manifest_entries
            if entry.get("kind") == "symlink-created" and "dest" in entry
        }
    dest_home = home or Path.home()
    dest_to_harness: dict[Path, str | None] = {}
    dir_specs: list[tuple[Path, str | None]] = []
    provisioned_harnesses: set[str] = set()

    if specs is not None and not force_uninstalled:
        for spec in specs:
            expanded = expand_dest(spec.dest, dest_home)
            if spec.dir:
                dir_specs.append((expanded, spec.harness))
                if (
                    spec.harness is not None
                    and spec.harness not in provisioned_harnesses
                    and (
                        any(e.is_relative_to(expanded) for e in installed_dests)
                        or is_symlink(expanded)
                        or path_exists(expanded)
                    )
                ):
                    provisioned_harnesses.add(spec.harness)
            else:
                dest_to_harness[expanded] = spec.harness
                if (
                    spec.harness is not None
                    and spec.harness not in provisioned_harnesses
                    and (
                        expanded in installed_dests
                        or is_symlink(expanded)
                        or path_exists(expanded)
                    )
                ):
                    provisioned_harnesses.add(spec.harness)

    for src, dest, rel, applicable in links:
        if not applicable:
            continue
        if not is_symlink(dest) and not path_exists(dest):
            if report_uninstalled and path_exists(src) and dest not in installed_dests:
                if specs is not None and not force_uninstalled:
                    harness = dest_to_harness.get(dest)
                    if harness is None and dir_specs:
                        for d_root, h in dir_specs:
                            if dest.is_relative_to(d_root):
                                harness = h
                                break
                    if harness is not None and harness not in provisioned_harnesses:
                        continue
                importers: tuple[str, ...] = ()
                if dest.suffix == ".py":
                    # A never-installed module that an installed sibling
                    # imports is louder than an absent-but-unimported one:
                    # the importer will fail with ModuleNotFoundError on any
                    # sys.path that holds the unlinked directory (the
                    # dev_status_sync / agent_toolkit_paths incident), not
                    # merely stay unloaded. The scan keys on the destination
                    # itself — a .py file's own sibling directory is the
                    # import scope that reaches it.
                    importers = tuple(scan_importers(dest.parent, dest.stem))
                if importers:
                    findings.append(
                        LinkFinding(
                            CHECK_BUCKET_UNINSTALLED_IMPORTED,
                            dest,
                            repo_source_path=src,
                            importers=importers,
                        )
                    )
                else:
                    findings.append(
                        LinkFinding(
                            CHECK_BUCKET_NEVER_INSTALLED,
                            dest,
                            repo_source_path=src,
                        )
                    )
            continue

        if not is_symlink(dest):
            # Reached through a symlinked *parent* (a directory-level entry
            # linking the ancestor) the file is still correctly wired, even
            # though this path is not itself a link.
            if not same_path(dest, src):
                findings.append(
                    LinkFinding(
                        CHECK_BUCKET_NOT_A_SYMLINK,
                        dest,
                        repo_source_path=src,
                        entry_kind="directory" if dest.is_dir() else "file",
                    )
                )
            continue

        target = link_target(dest)
        if (
            home is not None
            and rel == PERSONAL_OVERLAY_SRC_REL
            and same_path(target, personal_overlay_composed_target(home))
        ):
            # Correctly recomposed by dotfiles/scripts/install-with-agent-
            # toolkit.sh, not a mismatch — see PERSONAL_OVERLAY_SRC_REL.
            continue
        if not same_path(target, src):
            other_root = implied_repo_root(target, rel)
            # Only a link into the PRIMARY checkout is excusable. The
            # direction matters and used to be ignored: auditing from a
            # worktree while the machine points at main is the normal state
            # under worktree-first development, but a link pointing INTO a
            # worktree is drift -- someone hand-pointed it for a live test and
            # left it there, and it dangles the moment that worktree is
            # removed, silently unloading whatever it provided. Both cases
            # answered "a different checkout?" the same way, so the second was
            # filed as a benign note and dropped from the audited count. It
            # has bitten three times: custom-footer.ts, then permission-gate.ts
            # and swarm-tool.ts on 2026-09-02.
            same_file_other_checkout = (
                other_root is not None
                and not same_path(other_root, repo_root)
                and is_repo_checkout(other_root)
                and is_main_checkout(other_root)
            )
            if same_file_other_checkout:
                # A dangling link is a real machine problem regardless of
                # which checkout it points into, so that still gets reported.
                if not path_exists(target):
                    findings.append(
                        LinkFinding(
                            CHECK_BUCKET_BROKEN_SOURCE,
                            dest,
                            repo_source_path=src,
                            symlink_target_path=target,
                            source_missing=False,
                        )
                    )
                else:
                    assert other_root is not None  # narrowed by the guard above
                    foreign[other_root] = foreign.get(other_root, 0) + 1
                continue
            findings.append(
                LinkFinding(
                    CHECK_BUCKET_WRONG_TARGET,
                    dest,
                    repo_source_path=src,
                    symlink_target_path=target,
                )
            )
            continue

        if not path_exists(src):
            findings.append(
                LinkFinding(
                    CHECK_BUCKET_BROKEN_SOURCE,
                    dest,
                    repo_source_path=src,
                    symlink_target_path=src,
                    source_missing=True,
                )
            )
    return findings, foreign


def dead_links_into(repo_root: Path, known: set[Path]) -> list[Path]:
    """Dead symlinks into ``repo_root`` beside a ``links.toml`` destination.

    The install history misses links that predate it, so a deleted row can
    leave one behind that no entry names. Only the folders the current rows
    write to are listed, plus each sibling of a ``<name>/SKILL.md`` folder.
    Folders that are symlinks, and links that cannot be read, are skipped.
    """
    root = repo_root.resolve()
    candidates: set[Path] = set()
    for folder in {dest.parent for dest in known}:
        with contextlib.suppress(OSError):
            if not folder.is_symlink():
                candidates.update(folder.iterdir())
    for skills in {dest.parent.parent for dest in known if dest.name == "SKILL.md"}:
        with contextlib.suppress(OSError):
            candidates.update(
                child / "SKILL.md"
                for child in skills.iterdir()
                if not child.is_symlink()
            )
    dead: list[Path] = []
    for dest in sorted(candidates - known):
        if not is_symlink(dest):
            continue
        try:
            os.stat(dest)
        except FileNotFoundError:
            pass
        except OSError:
            continue
        else:
            continue
        with contextlib.suppress(OSError):
            target = _resolved_live_target(link_target(dest))
            if target is not None and root == next(
                (anc for anc in target.parents if is_repo_checkout(anc)), None
            ):
                dead.append(dest)
    return dead


def find_orphaned_links(
    links: Sequence[tuple[Path, Path, str, bool]],
    *,
    manifest_entries: Iterable[dict[str, object]],
    home: Path | None = None,
    repo_root: Path | None = None,
) -> list[Path]:
    """Return symlink destinations no current entry produces.

    These are the ones the manifest records, plus, given ``repo_root``, the
    unrecorded dead links :func:`dead_links_into` finds.

    Compared against *every* triple's destination rather than only the
    applicable ones: a triple that is merely gated off on this machine (a
    mac-only link seen from Linux, a harness not selected this run) has not
    been removed from links.toml, so its recorded destination is not an
    orphan — reporting it as one would be a false positive on every
    cross-platform machine, or on a run scoped to a different harness.

    A destination whose *live* target no longer matches what this repo's
    manifest recorded creating is not orphaned — it's claimed. Some other
    tool (most commonly another repo's own installer, sharing this same
    destination) has already repointed it, and unlinking it here would
    delete that tool's live symlink, not ours. 2026-09-07: another repo's
    orphan-cleanup deleted three ~/.agent-toolkit/scripts/*.py symlinks
    agent-toolkit's installer had just created moments earlier in the same
    install-with-agent-toolkit.sh run, because this check didn't exist —
    _rollback_symlink already guards the equivalent case before removing
    anything; this mirrors that same guard here.

    One exception to that guard: a live target that is the recorded file
    inside a *moved* checkout of this repo (see
    :func:`same_file_in_moved_checkout`) is still ours. An installer can only
    point a destination into its own checkout (``links.toml`` sources are
    repo-relative), so a target inside an agent-toolkit checkout is
    agent-toolkit's. A destination that cannot be read is skipped.

    A :data:`RETIRED_LINK_DESTS` destination is never returned: this is the
    unlink path, and a retired destination is a live file (the copy-once seed
    now, or our own not-yet-migrated link) the installer must leave alone.
    """
    resolved_home = home if home is not None else Path.home()
    retired = retired_dest_paths(resolved_home)
    # The toolkit root is never a links.toml row: its symlink is placed by
    # install.py's own lifecycle (history + uninstall baseline), so it is
    # never an orphan. Left in place deliberately, including when the
    # override is unset — never delete a user's symlink at this root.
    root_alias = resolved_home / ".agent-toolkit"
    known = {dest for _src, dest, _rel, _applicable in links}
    orphans: list[Path] = []
    seen: set[Path] = set()
    for entry in manifest_entries:
        if entry.get("kind") != "symlink-created":
            continue
        dest = Path(str(entry.get("dest", "")))
        if dest in known or dest in seen or dest in retired or dest == root_alias:
            continue
        # A dest that no longer exists needs no report: a past --rollback,
        # or the user, already cleaned it up.
        if not is_symlink(dest) and not path_exists(dest):
            seen.add(dest)
            continue
        if not is_orphan_owned(dest, str(entry.get("src", ""))):
            continue
        seen.add(dest)
        orphans.append(dest)
    if repo_root is not None:
        orphans.extend(
            dest
            for dest in dead_links_into(repo_root, known)
            if dest not in seen and dest not in retired and dest != root_alias
        )
    return orphans


def is_orphan_owned(dest: Path, recorded_src: str) -> bool:
    """Whether an orphaned ``dest`` is still agent-toolkit's to remove.

    A non-symlink destination, or one with no recorded source, keeps today's
    behaviour (owned). A symlink is owned when it still points at the
    recorded source, or at that file in a moved checkout of this repo. An
    unreadable link is not owned, so it is never removed.
    """
    if not is_symlink(dest):
        return True
    try:
        target = os.readlink(dest)
    except OSError:
        return False
    if not recorded_src or target == recorded_src:
        return True
    live = Path(target)
    if not live.is_absolute():
        live = dest.parent / live
    return same_file_in_moved_checkout(live, Path(recorded_src))


def check_orphaned_links(
    links: Sequence[tuple[Path, Path, str, bool]],
    *,
    manifest_entries: Iterable[dict[str, object]],
    home: Path | None = None,
    repo_root: Path | None = None,
) -> list[LinkFinding]:
    """Return typed findings for symlinks that links.toml no longer produces.

    ``home`` is forwarded to :func:`find_orphaned_links` so the toolkit-root
    exemption uses the caller's sandbox rather than the real home.
    """
    findings: list[LinkFinding] = []
    for dest in find_orphaned_links(
        links, manifest_entries=manifest_entries, home=home, repo_root=repo_root
    ):
        if is_symlink(dest):
            try:
                target_path = link_target(dest)
            except OSError:
                continue
            finding = LinkFinding(
                CHECK_BUCKET_ORPHANED,
                dest,
                symlink_target_path=target_path,
            )
        else:
            finding = LinkFinding(
                CHECK_BUCKET_ORPHANED,
                dest,
                entry_kind="file",
            )
        findings.append(finding)
    return findings


def live_backup_paths(manifest_entries: Iterable[dict[str, object]]) -> set[Path]:
    """Return manifest-recorded backups that are still live ``--rollback`` payload.

    Liveness means "the destination is still present at all", not "it
    resolves": ``shutil.move(backup, dest)`` replaces a dangling symlink just
    as readily as a healthy one, so a broken link does not make its backup
    disposable. Reporting one would tell the user to delete the only copy of
    their pre-install original, which is the opposite of what the backup is
    for.
    """
    live: set[Path] = set()
    for entry in manifest_entries:
        if entry.get("kind") != "file-backed-up":
            continue
        dest = Path(str(entry.get("dest", "")))
        backup = Path(str(entry.get("backup", "")))
        if not dest.parts or not backup.parts:
            continue
        if path_exists(backup) and (path_exists(dest) or is_symlink(dest)):
            live.add(backup)
    return live


def check_unmanaged_files(
    managed_dirs: Sequence[ManagedDirSpec],
    links: Sequence[tuple[Path, Path, str, bool]],
    *,
    home: Path,
    dir_applies: Callable[[ManagedDirSpec], bool],
    manifest_entries: Iterable[dict[str, object]] = (),
) -> tuple[list[LinkFinding], int]:
    """Report foreign entries in directories ``links.toml`` owns exclusively.

    Nothing else catches these. ``--rollback`` only inspects what the history
    recorded, ``--uninstall`` compares against an install-time baseline, and the
    repo-to-links.toml parity tests check both directions of the mapping yet
    cannot see a file that exists only on the installed side.

    Args:
        managed_dirs: Parsed ``[[managed_dir]]`` rows.
        links: Every gathered triple, applicable or not — a gated row's
            destination is still ours, so it must never read as foreign.
        home: The home directory destinations expand against.
        dir_applies: Scope predicate for a declared directory (install.py's
            ``_dir_applies``, which needs the run's Context to inherit the
            gating of the ``[[link]]`` rows inside each directory).
        manifest_entries: The history manifest's recorded entries (live
            backups are exempt from the foreign-file report).

    Returns:
        The typed findings, and how many declared directories were actually
        audited.
    """
    findings: list[LinkFinding] = []
    live_backups = live_backup_paths(manifest_entries)
    audited = 0
    for dir_spec in managed_dirs:
        directory = expand_dest(dir_spec.dest, home)
        if not directory.is_dir():
            continue
        if not dir_applies(dir_spec):
            continue
        audited += 1
        managed = {
            dest
            for _src, dest, _rel, _applicable in links
            if dest.is_relative_to(directory)
        }
        try:
            entries = sorted(os.listdir(directory))
        except OSError as exc:
            findings.append(
                LinkFinding(
                    CHECK_BUCKET_UNMANAGED,
                    directory,
                    managed_dir_root=directory,
                    managed_dir_decl=dir_spec.dest,
                    error_text=str(exc.strerror or exc),
                )
            )
            continue
        for name in entries:
            path = directory / name
            if path in managed or path in live_backups:
                continue
            if any(fnmatch.fnmatch(name, pat) for pat in dir_spec.ignore):
                continue
            # Hidden files are skipped: macOS drops .DS_Store into any directory
            # the user merely opens in Finder.
            if name.startswith(".") or name.endswith(JUNK_SUFFIXES):
                continue
            if path.is_dir() and not is_symlink(path):
                continue
            findings.append(
                LinkFinding(
                    CHECK_BUCKET_UNMANAGED,
                    path,
                    managed_dir_root=directory,
                    managed_dir_decl=dir_spec.dest,
                )
            )
    return findings, audited
