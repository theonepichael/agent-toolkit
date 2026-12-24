#!/usr/bin/env python3
"""SessionStart hook + CLI: flag when a managed symlink on this machine no
longer points where links.toml says it should.

Why this exists
---------------
install.py's ``--check-links`` already finds this drift, and finds it in
0.1s -- but nothing ever runs it. A link can sit wrong for days, and the
symptom when it finally bites is silence: a dangling symlink means the
harness simply never loads whatever it provided, with no error anywhere.

The recurring cause is a hand-repointed link. Live verification of an
extension change tempts you to aim the installed link at the worktree you
are working in; the worktree is then removed at cleanup and the link
dangles. This has happened three times -- ``custom-footer.ts``, then
``permission-gate.ts`` and ``swarm-tool.ts`` on 2026-09-02 -- each time
losing a pi extension silently, well after the change that caused it.

Prefer ``pi -e <path>`` over repointing a link: it loads an extension for
one session and leaves no state behind to forget to undo.

What it reports
---------------
The same audit ``--check-links`` runs, condensed to one line per bucket plus
a pointer at the full audit. The audit computation is shared with install.py through
``link_inspect.collect_link_findings`` -- this hook shells out to nothing and
parses no audit stdout, so the two can never disagree about what counts as
drift. Silent and exit 0 when the machine is clean, so it costs a session
nothing to have running. Also silent when the audit cannot run at all
(links.toml missing or malformed): a broken checker must not itself become
a session-start warning about the checker rather than the machine.

Two finding classes print louder than the summary: ``uninstalled-imported``
renders its full importer and fix command on every run, and
``stale-composed`` renders external-drift, unknown-drift, manifest-error, or
live-error recovery detail. Both print even under ``--quiet``. The cache
replay includes them: the buckets are cached verbatim, and the cache key hashes
the installed Python modules' contents so relevant edits invalidate stale
escalations.

A fingerprint cache memoizes the findings keyed on the exact state of
links.toml, this file, install.py, link_inspect.py, the history manifest,
all managed symlink targets, and the directory listing of each declared
``[[managed_dir]]``, reducing a repeat run to a cache read.

Usage:
    link_drift_check.py check   print a line per drifted bucket (default)

Flags
  --quiet, -q    suppress non-essential output
  --verbose, -v  emit extra diagnostic messages to stderr
"""

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path

import cli_common
import link_inspect

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "none"

REPO = Path(__file__).resolve().parents[1]

# Audit cache configuration. Memoizing the audit result keyed on the exact
# state of links.toml, this file, install.py, link_inspect.py, the history
# manifest, all managed symlink targets, and each declared managed_dir's
# directory listing keeps a repeat invocation from re-walking every
# destination.
_CACHE_REPO_DIRNAME: str = "agent-toolkit"
_CACHE_FILENAME: str = "link-drift-check-cache.json"
# Bumped whenever the payload shape changes; an entry without a matching
# marker is a miss, never misread across schema edits.
_CACHE_SCHEMA: int = 3

# Repo-side files whose content the findings depend on. links.toml holds the
# rows themselves; the other three are the code that interprets them (the
# hook's own assembly included) -- an edit to any invalidates the cache.
_FINGERPRINT_FILES: tuple[str, ...] = (
    "links.toml",
    "install.py",
    "agent-scripts/link_inspect.py",
    "agent-scripts/link_drift_check.py",
)


def _cache_path() -> Path:
    """Resolve the cache file path at call time — honoring
    ``$XDG_CACHE_HOME`` (tests redirect it there), falling back to
    ``~/.cache``, under this repo's own directory name."""
    root = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(root) / _CACHE_REPO_DIRNAME / _CACHE_FILENAME


def _read_cache(path: Path) -> dict[str, object]:
    """Load the cache file, or an empty dict on any read/parse problem."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_cache(path: Path, entries: dict[str, object]) -> None:
    """Atomically replace the cache file (best effort: an unwritable cache is
    not an audit failure)."""
    with contextlib.suppress(OSError):
        cli_common.atomic_write_text(path, json.dumps(entries), mode=0o600)


def _py_dir_records(directory: Path) -> list[object]:
    """Hash the installed Python modules in ``directory`` for the cache key.

    An installed module's *content* is something the audit depends on (the
    uninstalled-imported escalation scans these files for imports of a
    never-installed sibling) but the plain listing and the per-dest records
    never covered: editing an importer to add or remove such an import
    changes neither its mtime-as-a-link-target nor any directory name, so a
    cached result could replay the escalation — or its absence — stale until
    an unrelated fingerprinted file happened to change. Each ``*.py`` entry
    is recorded with its mtime and size, so an edit flips the fingerprint in
    both directions; a file that cannot be stat'd is recorded as a marker, a
    missing directory as unreadable.
    """
    try:
        listing = sorted(os.listdir(directory))
    except OSError:
        return [str(directory), "dir-unreadable"]
    py_entries: list[object] = ["py-listing"]
    for name in listing:
        if not name.endswith(".py"):
            continue
        path = directory / name
        try:
            st = path.stat()
        except OSError:
            py_entries.append([name, "unreadable"])
        else:
            py_entries.append([name, st.st_mtime_ns, st.st_size])
    return [str(directory), *py_entries]


def _file_records(repo: Path, rel: str, records: list[object]) -> bool:
    """Append ``rel``'s (path, mtime, size) to ``records``; False on OSError.

    A repo-side file the fingerprint depends on must exist for the cache to
    be trustworthy: a missing interpreter of the audit is a changed world,
    and returning False makes the fingerprint None (uncached runs).
    """
    path = repo / rel
    try:
        st = path.stat()
    except OSError:
        return False
    records.extend([rel, st.st_mtime_ns, st.st_size])
    return True


def _fingerprint(
    specs: list[link_inspect.LinkSpec],
    repo: Path,
    home: Path,
    manifest: Path,
    managed_dirs: list[link_inspect.ManagedDirSpec] | None = None,
) -> str | None:
    """Compute a cryptographic hash representing the state everything the
    audit's findings depend on: the repo-side files in _FINGERPRINT_FILES,
    the composed-instructions inputs (core, the personal overlay and the
    composed file), the history manifest, each ``dir=true`` row's source root, the live
    managed symlink destinations, the dead links left beside them, and the
    directory listing of each declared ``[[managed_dir]]``.

    The directory listing matters because ``check_unmanaged_files`` reports
    foreign entries by walking ``os.listdir()`` at check time -- a listing
    the fingerprint used to never touch. Without it, a file appearing in or
    vanishing from an exclusive directory changed the audit's own findings
    but not the fingerprint, so a cached clean (or dirty) result could
    replay forever, stale, until some unrelated fingerprinted file happened
    to change.

    Returns None if any fingerprinted repo file cannot be stat'd. Per-link
    problems are not fatal: an unreadable destination is recorded as a
    marker in the hash (and is exactly the drift this hook exists to
    report), while a vanished manifest is recorded as "missing" -- a fresh
    machine, not a broken one.
    """
    records: list[object] = []
    for rel in _FINGERPRINT_FILES:
        if not _file_records(repo, rel, records):
            return None
    managed_dirs = managed_dirs or []
    # The composed-instructions staleness check reads these three by content,
    # and none of them is a link target or a fingerprinted repo file.
    try:
        instruction_inputs = [
            repo / link_inspect.PERSONAL_OVERLAY_SRC_REL,
            link_inspect.personal_instructions_path(home),
            link_inspect.composed_instructions_path(home),
        ]
    except ValueError:
        return None
    for path in instruction_inputs:
        try:
            st = path.stat()
            records.append([str(path), st.st_mtime_ns, st.st_size])
        except OSError:
            records.append([str(path), "missing"])
    try:
        st = manifest.stat()
        records.extend([str(manifest), st.st_mtime_ns, st.st_size])
    except OSError:
        records.append([str(manifest), "missing"])
    for spec in specs:
        if spec.dir:
            root = repo / spec.src
            try:
                st = root.stat()
            except OSError:
                records.append([spec.src, "dir-missing"])
            else:
                records.extend([[spec.src, "d"], st.st_mtime_ns, st.st_size])
        dest = link_inspect.expand_dest(spec.dest, home)
        try:
            target = os.readlink(dest)
            records.append([str(dest), "l", target])
        except OSError:
            try:
                st = dest.lstat()
                records.append([str(dest), "f", st.st_mtime_ns, st.st_size])
            except OSError:
                records.append([str(dest), "m"])
        if dest.suffix == ".py":
            # The importer directory of a potential never-installed module:
            # its contents must reach the fingerprint even when no
            # [[managed_dir]] row declares it, or the escalation and its
            # de-escalation replay stale behind a cache hit.
            records.append(_py_dir_records(dest.parent))
    for dir_spec in managed_dirs:
        directory = link_inspect.expand_dest(dir_spec.dest, home)
        try:
            entries = sorted(os.listdir(directory))
        except OSError:
            records.append([str(directory), "dir-unreadable"])
        else:
            records.append([str(directory), "listing", entries])
        records.append(_py_dir_records(directory))
    dests = {link_inspect.expand_dest(spec.dest, home) for spec in specs}
    records.append([str(p) for p in link_inspect.dead_links_into(repo, dests)])
    return hashlib.sha256(json.dumps(records, sort_keys=True).encode()).hexdigest()


def _machine_facts() -> tuple[bool, bool, bool]:
    """Detect this machine's platform booleans: (is_mac, is_linux, is_wsl)."""
    system = os.uname().sysname if hasattr(os, "uname") else ""
    return (system == "Darwin", system == "Linux", link_inspect.detect_wsl(system))


def _summary(buckets: dict[str, list[str]]) -> str:
    """Render the bucket summary exactly as the audit's stdout would show it.

    Buckets in CHECK_BUCKETS order as ``name (count)``, ``; ``-joined; the
    pointer at the full audit stands in when nothing parseable was found.
    """
    named = [
        f"{bucket} ({len(buckets[bucket])})"
        for bucket in link_inspect.CHECK_BUCKETS
        if buckets.get(bucket)
    ]
    return "; ".join(named) if named else "see the full audit"


def _report(
    findings: dict[str, list[str]],
    escalations: list[str],
    quiet: bool,
    repo: Path,
) -> None:
    summary = _summary(findings)
    cli_common.qprint(
        f"links: {summary} — run `python3 {repo}/install.py --check-links`",
        quiet=quiet,
    )
    for message in escalations:
        print(message)
    for message in findings.get(link_inspect.CHECK_BUCKET_UNINSTALLED_IMPORTED, ()):
        # The escalation is essential output, not a note: a failing importer
        # breaks session-start code, so it prints even under --quiet, and on
        # every run — the cached replay includes it because the cache stores
        # the rendered buckets verbatim.
        print(message)


def _audit(
    specs: list[link_inspect.LinkSpec],
    managed_dirs: list[link_inspect.ManagedDirSpec],
    repo: Path,
    home: Path,
    machine: tuple[bool, bool, bool],
) -> tuple[dict[str, list[str]], list[str]] | None:
    """Run the shared audit in-process and render its buckets, or None.

    Consumes the typed result API (``collect_link_findings``) and renders
    here, exactly as ``audit_links`` does for install.py — same records,
    same composition. Data-shaped failures (malformed links.toml —
    ValueError/TypeError, the same classification install.py's
    --check-links entrypoint catches) and environmental ones (OSError) both
    map to None: the hook never reports problems with itself. Unexpected
    internal errors are deliberately not caught — in a dev repo a bug must
    be visible.
    """
    is_mac, is_linux, is_wsl = machine
    try:
        result = link_inspect.collect_link_findings(
            repo_root=repo,
            home=home,
            harnesses=link_inspect.VALID_HARNESSES,
            is_mac=is_mac,
            is_linux=is_linux,
            is_wsl=is_wsl,
            profile=link_inspect.DEFAULT_PROFILE,
            manifest_file=link_inspect.manifest_path(home),
            report_uninstalled=True,
            specs=specs,
            managed_dirs=managed_dirs,
        )
    except (OSError, ValueError, TypeError):
        return None

    def format_path(path: Path) -> str:
        return link_inspect.format_path(path, home)

    findings = link_inspect.render_findings(
        result.findings,
        format_path,
        repo_root=repo,
    )
    escalations: list[str] = []
    for finding in result.findings:
        if finding.kind == link_inspect.CHECK_BUCKET_STALE_COMPOSED and finding.drift:
            rendered = link_inspect.render_findings(
                [finding],
                format_path,
                repo_root=repo,
            )
            messages = rendered.get(link_inspect.CHECK_BUCKET_STALE_COMPOSED, [])
            if messages:
                escalations.append(messages[0])
    return findings, escalations


def cmd_check(
    quiet: bool = False,
    *,
    repo_root: Path | None = None,
    home: Path | None = None,
    machine: tuple[bool, bool, bool] | None = None,
) -> None:
    """Print one summary line per run of drifted buckets, or nothing.

    ``repo_root``/``home``/``machine`` are injectable so tests can point the
    hook at fixture state instead of this machine; production leaves them
    all defaulted.
    """
    repo = repo_root or REPO
    home = home or Path.home()

    try:
        specs = link_inspect.load_links(repo / "links.toml")
        managed_dirs = link_inspect.load_managed_dirs(repo / "links.toml")
    except (OSError, ValueError, TypeError):
        return

    cache_path = _cache_path()
    cache = _read_cache(cache_path)
    cached_entry = cache.get("audit") if isinstance(cache, dict) else None
    fp: str | None = None
    if isinstance(cached_entry, dict) and cache.get("schema") == _CACHE_SCHEMA:
        fp = _fingerprint(
            specs, repo, home, link_inspect.manifest_path(home), managed_dirs
        )
        if (
            fp is not None
            and cached_entry.get("fingerprint") == fp
            and isinstance(cached_entry.get("buckets"), dict)
            and isinstance(cached_entry.get("exit"), int)
        ):
            if cached_entry["exit"] == 0:
                return
            raw_escalations = cached_entry.get("escalations", [])
            escalations = (
                [
                    str(message)
                    for message in raw_escalations
                    if isinstance(message, str)
                ]
                if isinstance(raw_escalations, list)
                else []
            )
            _report(
                cached_entry["buckets"],
                escalations,
                quiet,
                repo,
            )  # type: ignore[arg-type]
            return

    audit = _audit(specs, managed_dirs, repo, home, machine or _machine_facts())
    if audit is None:
        return
    findings, escalations = audit

    exit_code = (
        1 if any(findings[bucket] for bucket in link_inspect.CHECK_BUCKETS) else 0
    )
    if fp is None:
        fp = _fingerprint(
            specs, repo, home, link_inspect.manifest_path(home), managed_dirs
        )
    if fp is not None:
        _write_cache(
            cache_path,
            {
                "schema": _CACHE_SCHEMA,
                "audit": {
                    "fingerprint": fp,
                    "buckets": findings,
                    "escalations": escalations,
                    "exit": exit_code,
                },
            },
        )

    if exit_code == 0:
        return
    _report(findings, escalations, quiet, repo)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Flag managed symlinks that no longer point where "
        "links.toml says they should."
    )
    # --quiet/-v are defined once, on every leaf subcommand parser only (via
    # this shared `parents=` parser) -- never on `parser` itself. See
    # work_tracker_impl.py's build_parser() for the full rationale.
    verbosity_parent = argparse.ArgumentParser(add_help=False)
    cli_common.add_verbosity_args(verbosity_parent)
    subparsers = parser.add_subparsers(dest="subcommand")
    subparsers.add_parser(
        "check",
        help="print a line per drifted bucket (default)",
        parents=[verbosity_parent],
    )
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    cmd_check(quiet=getattr(args, "quiet", False))


if __name__ == "__main__":
    main()
