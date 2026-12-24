#!/usr/bin/env python3
"""install.py — agent-toolkit provisioner for macOS/Linux.

Ported from the zsh ``install.sh`` this repo used through mid-2026; the
shell script is now a thin bootstrap that locates a Python 3.12+ and execs
this file.

Two properties from the shell version are load-bearing and preserved here:

* **Nothing aborts the run.** There is no ``set -e`` equivalent and no
  bare ``raise`` in the install path — a blocked installer or an offline
  package mirror must not stop the steps after it. Every failure is
  collected by :class:`Reporter` and printed loudly in the end-of-run
  summary; the exit code is 1 if anything was skipped, 0 otherwise.
* **Every file mutation is recorded** to an append-only history log
  (``~/.local/state/agent-toolkit/history.jsonl`` -- a directory of its own,
  distinct from the origin repo's own state directory, so this repo's
  orphan-cleanup never treats that repo's still-wanted symlinks as its own
  stale entries) that never gets truncated, so ``--rollback`` reverses
  *every* run ever recorded, not just the most recent one. Packages are
  reported but never uninstalled.

The dotfile symlink table itself lives in ``links.toml`` next to this file,
not in code — see that file's header for the per-entry schema.

Flags
  --quiet, -q    suppress non-essential output
  --verbose, -v  emit extra diagnostic messages to stderr

Requires Python 3.12+.
"""

import argparse
import contextlib
import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import NoReturn
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent / "agent-scripts"))

import agent_toolkit_paths  # noqa: E402 — sibling dir inserted above
import cli_common  # noqa: E402 — sibling dir inserted above
import gen_permissions  # noqa: E402 — sibling dir inserted above (codex seed expansion)
import harness_spec  # noqa: E402 — sibling dir inserted above
import link_inspect  # noqa: E402 — sibling dir inserted above
import settings_seed  # noqa: E402 — sibling dir inserted above
import setup_check  # noqa: E402 — sibling dir inserted above

import uninstall_exec  # noqa: E402 — sibling dir on path above
import uninstall_state  # noqa: E402 — sibling dir on path above

# Re-exports from link_inspect (the extracted links.toml-audit module in
# agent-scripts/): public names keep resolving through install for
# existing callers. Assignment style, so ruff's F401 has nothing
# to flag — these are the interface, not unused accidents.
JUNK_SUFFIXES = link_inspect.JUNK_SUFFIXES
CHECK_BUCKET_BROKEN_SOURCE = link_inspect.CHECK_BUCKET_BROKEN_SOURCE
CHECK_BUCKET_WRONG_TARGET = link_inspect.CHECK_BUCKET_WRONG_TARGET
CHECK_BUCKET_NOT_A_SYMLINK = link_inspect.CHECK_BUCKET_NOT_A_SYMLINK
CHECK_BUCKET_ORPHANED = link_inspect.CHECK_BUCKET_ORPHANED
CHECK_BUCKET_UNMANAGED = link_inspect.CHECK_BUCKET_UNMANAGED
CHECK_BUCKET_NEVER_INSTALLED = link_inspect.CHECK_BUCKET_NEVER_INSTALLED
CHECK_BUCKETS = link_inspect.CHECK_BUCKETS
LinkSpec = link_inspect.LinkSpec
ManagedDirSpec = link_inspect.ManagedDirSpec
expand_dest = link_inspect.expand_dest

# Re-exports from settings_seed (the extracted copy-once-settings module in
# agent-scripts/): public names keep resolving through install for
# existing callers — same assignment style as the link_inspect
# block above. Palette/color_enabled/PALETTE moved to cli_common, which both
# install.py and settings_seed.py import; main() mutates PALETTE.enabled on
# that single canonical object rather than rebinding the name.
PALETTE = cli_common.PALETTE
Palette = cli_common.Palette
color_enabled = cli_common.color_enabled
json_key_drift = settings_seed.json_key_drift
opencode_bypass_drift = settings_seed.opencode_bypass_drift
describe_settings_drift = settings_seed.describe_settings_drift
describe_opencode_drift = settings_seed.describe_opencode_drift
describe_vscode_drift = settings_seed.describe_vscode_drift
seed_file = settings_seed.seed_file

# VALID_HARNESSES/VALID_PROFILES re-export from link_inspect rather than a
# second literal here: install.py used to keep its own copy alongside
# link_inspect's, and that duplication is exactly what let link_inspect's
# copy go stale (missing "codex") while this one was updated for the Codex
# harness landing — the same class of drift atk-settings-unvendor-drift-
# helpers fixed for the settings hook. link_inspect.VALID_HARNESSES now
# includes "codex" too, so there is one source of truth again.
VALID_HARNESSES = link_inspect.VALID_HARNESSES
VALID_PROFILES = link_inspect.VALID_PROFILES
DEFAULT_PROFILE = link_inspect.DEFAULT_PROFILE
load_links = link_inspect.load_links
load_managed_dirs = link_inspect.load_managed_dirs
detect_wsl = link_inspect.detect_wsl
manifest_path = link_inspect.manifest_path
read_manifest_entries = link_inspect.read_manifest_entries
format_path = link_inspect.format_path
audit_links = link_inspect.audit_links
dir_applies = link_inspect.dir_applies

USAGE = """\
usage: ./install.sh --harness=<claude,copilot,opencode,agy,pi,codex>[,...]|all [--profile=personal|work] [--rollback] [--wipe] [--force] [--dry-run] [--reseed | --adopt] [--quiet | --verbose]
       ./install.sh --uninstall [--yes] [--dry-run] [--quiet | --verbose]
       ./install.sh --check-links [--harness=...] [--profile=personal|work] [--quiet | --verbose]
       ./install.sh --report-legacy-env [--quiet | --verbose]

  --quiet, -q   suppress non-essential output
  --verbose, -v emit extra diagnostic messages to stderr
  --harness   required for an install run; not needed by the undo/audit
              actions (--rollback, --uninstall, --check-links), though
              --check-links accepts it to scope which entries apply.
              Comma-separated, at least one of:
              claude, copilot, opencode, agy, pi, codex. Or all, alone: every
              harness whose CLI is on PATH, skipping the rest with a note
              (--force-harness keeps them; --profile=work leaves out
              opencode). No default — every run must
              state its intent explicitly. Purely additive: omitting a harness
              you previously selected does NOT uninstall or clean it up,
              it just skips re-provisioning it this run. Removal is a
              --rollback concern (reverses every run recorded in the
              history file, not just the most recent one) or manual cleanup.
  --profile   personal (default) or work. Controls machine-level concerns:
              excludes personal API-key setup, seeds
              tightened settings where a profile-specific variant exists
              (settings.work.json), and excludes opencode entirely — it is
              never installed on a work machine, regardless of --harness.
              Otherwise never restricts which harness(es) you can choose —
              --profile=work --harness=claude is honored as stated.
  --rollback  reverse every file mutation (symlinks, copies, backups) ever
              recorded across all past runs, using the history file, then
              exit. Not limited to the most recent run — running install.sh
              several times over weeks and then rolling back undoes all of
              it in one shot, oldest run included. Packages are reported
              but never uninstalled. Must be used alone (no --harness,
              --profile, or --force) — except --dry-run and --wipe, see
              below.
  --wipe      modifier for --rollback: instead of restoring the original
              pre-install files from their .bak backups, deletes the
              backups outright, so nothing installer-related is left behind.
              Also sweeps untracked state the installer creates but never
              records in its history — Neovim's XDG state dirs
              (~/.local/share/nvim, ~/.local/state/nvim, ~/.cache/nvim) and,
              on Linux, every managed systemd --user service (disabled
              and stopped). These are NOT where a Neovim binary itself
              belongs — a self-contained Neovim install (its share/nvim/
              runtime tree) must live outside ~/.local/share/nvim (a
              self-contained prefix such as ~/.local/opt/neovim), or
              --wipe deletes it along with everything else here. Packages
              are still never touched. Requires --rollback.
  --force     override the work-profile guard on a machine previously
              provisioned with --profile=work
  --dry-run   print what every step would do without doing it: no packages
              installed, no files written/symlinked/removed, no history
              written. Detection (what's already installed, which
              profile/harness branches apply) still runs for real, so the
              preview reflects actual machine state. The one flag allowed
              alongside --rollback, to preview an undo before running it.
  --reseed    force an overwrite of drifted copy-once seeds (VS Code
              settings.json/keybindings.json, Claude Code settings.json,
              opencode.jsonc, Pi settings.json) with the repo's current
              version, instead of only reporting drift. The pre-existing
              file is backed up to
              <name>.bak once, the first time a given file is reseeded;
              later reseeds of the same file reuse that backup rather than
              overwriting it again. Cannot be combined with --rollback.
  --adopt     copy every drifted live copy-once seed back into the repository
              (the reverse of --reseed), scoped to the selected harnesses and
              WSL VS Code files. The repo seed must be tracked and clean;
              adoption creates no backup or history entry and leaves the seed
              dirty by design, so commit it before adopting another edit.
              Missing live files are left missing. Empty, unreadable, dirty,
              untracked, or unparseable opencode.jsonc files are skipped;
              live opencode allowlist bypasses are refused. Cannot be combined
              with --reseed, --rollback, --uninstall, or --check-links.
  --uninstall    remove or restore everything a past install run (future
              installs only — this reasons entirely from a baseline
              recorded at install time, not from history.jsonl) owns on
              this machine: files, symlinks, packages, runtimes, and
              services. Must be used alone — the only other flags allowed
              alongside it are --yes and --dry-run. Refuses with no baseline
              recorded (exit 2). Prints a full preflight report and, on a
              real (non-dry-run) run, requires typing the exact token
              UNINSTALL to proceed unless --yes is passed. This is
              local-footprint cleanup, not forensic erasure — see README.md
              for the separate, genuinely destructive WSL unregister/
              recreate path for a guaranteed pristine reset.
  --yes       skip --uninstall's interactive confirmation prompt. Only valid
              alongside --uninstall.
  --check-links
              audit the live symlinks against links.toml and exit. Strictly
              read-only: nothing is created, removed, or repointed, so this
              is safe to run at any time. Reports several buckets —
              broken-source (the link is correct but its repo file is
              gone), wrong-target (the link points somewhere other than
              links.toml says), not-a-symlink (a real file sits where a
              link belongs), orphaned (a symlink no links.toml entry
              produces anymore, e.g. the entry was deleted or its dest
              renamed: one the history recorded, or a dead one into this
              checkout beside a current link), and
              unmanaged (a file sitting in a directory links.toml declares
              exclusive via a [[managed_dir]] row, that no [[link]] row
              produces) — none of which a plain re-run reports, since
              symlink() happily creates a dangling link and never revisits
              a dest that links.toml stopped mentioning (a plain install
              still removes orphaned links). --harness and
              --profile scope which entries are considered; with no
              --harness, every harness's entries are checked, which cannot
              produce false positives because every bucket requires the
              destination to already exist on disk. Links pointing at the
              same file in a different checkout of this repo — the normal
              state of affairs when auditing from a worktree — are
              collapsed into a single informational note instead of one
              finding each, and do not affect the exit code. never-installed
              reports an applicable row whose repo source exists but whose
              destination was never linked here at all (enabled by default
              for provisioned harnesses and unharnessed links; --no-report-
              uninstalled suppresses this check, while --report-uninstalled
              forces it across all harnesses). uninstalled-imported
              escalates one of those to a loud warning — the never-installed
              module is a .py file that an installed sibling imports, so
              session-start code needing it would fail with
              ModuleNotFoundError — naming the importers and the absolute-path
              fix command; link_drift_check prints these messages on every
              run, even under --quiet. stale-composed reports a composed
              instructions file (written when
              <toolkit-root>/personal-instructions.md exists) that no longer
              matches CORE_INSTRUCTIONS.md plus that overlay — a core or
              overlay edit since the last install, external drift, unknown
              drift without a trusted digest, an unreadable manifest, or a
              live file that is not a readable regular file.
              No other flag may be combined with --check-links.
              Exits 0 when nothing is wrong, 1 when any bucket finding is
              non-empty, 2 if links.toml itself cannot be read.
  --report-legacy-env
              list every environment variable still set under a name a
              clean-break rename retired, as OLD -> NEW, and exit.
              Read-only and used alone. Exits 0 when none are set, 1 when
              any are. Temporary: removed with the rename transition.

Examples:
  ./install.sh --harness=claude
  ./install.sh --profile=work --harness=copilot
  ./install.sh --harness=claude,opencode
  ./install.sh --harness=claude,agy
  ./install.sh --harness=all            # every harness whose CLI is installed
  ./install.sh --dry-run --harness=claude
  ./install.sh --dry-run --rollback
  ./install.sh --rollback --wipe        # full rollback to a blank slate
  ./install.sh --check-links            # read-only symlink audit
  ./install.sh --check-links --no-report-uninstalled  # skip never-installed links
  ./install.sh --report-legacy-env      # renamed env vars still in your shell

Exits 0 if every step ran, 1 if any step was skipped (see summary)."""


# ── skip-and-report plumbing ──────────────────────────────────────────────────


# Serializes whole-line console output: two threads printing half-lines at
# once would garble the terminal. list.append-style mutations stay lock-free
# (GIL-atomic); this only guards print statements.
_io_lock = threading.Lock()


@dataclass
class Reporter:
    """Collects every step that didn't run, for the end-of-run summary.

    Install steps and rollback steps each get their own reporter so their
    tallies (and exit codes) stay separate, mirroring the shell version's
    two arrays.
    """

    skipped: list[str] = field(default_factory=list)

    def skip(self, step: str, reason: str) -> None:
        """Record and print a skipped install step.

        Args:
            step: What was being attempted, e.g. ``"apt package: eza"``.
            reason: Why it didn't happen, in user-facing prose.
        """
        self.note(f"{step} — {reason}")

    def note(self, message: str) -> None:
        """Record and print an already-formatted skip message."""
        self.skipped.append(message)
        with _io_lock:
            print(PALETTE.warn(f"  !! SKIPPED: {message}"))

    def __len__(self) -> int:
        return len(self.skipped)


# ── run history (drives --rollback) ───────────────────────────────────────────


@dataclass
class Manifest:
    """Append-only JSON Lines history of every file mutation, across all runs.

    One JSON object per line, never truncated at the start of a run — that
    is what makes ``--rollback`` a full-history undo rather than a
    last-run-only one. A completed (non-dry-run) rollback deletes the file,
    which is correct: at that point every recorded mutation really has been
    undone, so the next run starts from a genuinely fresh history instead of
    one padded with already-reversed entries.

    Entry kinds:
        ``run``               ``timestamp``, ``profile``
        ``symlink-created``   ``dest``, ``src`` (the link's recorded target)
        ``file-copied``       ``dest``, optional ``sha256`` for composed
                              instructions
        ``file-backed-up``    ``dest``, ``backup``
        ``package-installed`` ``name`` (historical ledgers only — no longer
                              written, but ``--rollback`` still reports them)
    """

    path: Path
    dry_run: bool = False
    _append_lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False
    )

    def init_run(self, profile: str, quiet: bool = False) -> None:
        """Open a new run in the history (or preview doing so)."""
        if self.dry_run:
            cli_common.qprint(
                PALETTE.dim(f"  [dry-run] would record a new run in {self.path}"),
                quiet=quiet,
            )
            return
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        self._append({"kind": "run", "timestamp": stamp, "profile": profile})

    def record_symlink(self, dest: Path, src: Path) -> None:
        """Record a symlink this run created, along with what it points at."""
        self._record({"kind": "symlink-created", "dest": str(dest), "src": str(src)})

    def record_copy(self, dest: Path, *, sha256: str | None = None) -> None:
        """Record a file this run created, optionally with a content digest."""
        entry: dict[str, object] = {"kind": "file-copied", "dest": str(dest)}
        if sha256 is not None:
            if not link_inspect.is_valid_composed_sha256(sha256):
                raise ValueError("sha256 must be 64 lowercase hexadecimal characters")
            entry["sha256"] = sha256
        self._record(entry)

    def record_backup(self, dest: Path, backup: Path) -> None:
        """Record a pre-existing file this run moved aside."""
        self._record(
            {"kind": "file-backed-up", "dest": str(dest), "backup": str(backup)}
        )

    def entries(self) -> list[dict[str, object]]:
        """Read every recorded entry, oldest first.

        Unparseable lines are dropped rather than raising: a truncated last
        line (power loss mid-append) must not make the whole history
        unrollbackable. A missing file (no run has ever recorded anything
        yet) returns an empty list rather than raising ``FileNotFoundError``
        — callers on the normal (non-rollback) install path, like
        ``--reseed``'s ``has_backup`` lookup, hit this on a fresh machine
        and have no external existence guard of their own.
        """
        if not self.path.is_file():
            return []
        entries: list[dict[str, object]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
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

    def remove_symlink_entries(self, dests: set[Path]) -> None:
        """Drop every recorded ``symlink-created`` entry for the given destinations.

        Used by the automatic orphan-cleanup pass: those symlinks are gone
        from disk, so leaving their entries would make a later
        ``--rollback`` try (harmlessly, but confusingly) to remove
        something that no longer exists. A whole-file rewrite rather than
        an append, since this drops entries instead of adding one — through
        ``cli_common.atomic_write_text``, like :func:`settings_seed._adopt_file`.
        """
        if self.dry_run or not self.path.is_file():
            return
        dest_strs = {str(d) for d in dests}
        kept = [
            entry
            for entry in self.entries()
            if not (
                entry.get("kind") == "symlink-created"
                and entry.get("dest") in dest_strs
            )
        ]
        cli_common.atomic_write_text(
            self.path,
            "".join(json.dumps(entry) + "\n" for entry in kept),
            mode=0o600,
        )

    def has_backup(self, dest: Path) -> bool:
        """Return whether a ``file-backed-up`` entry exists for ``dest``.

        The source of truth for "has this dest's true original already been
        preserved," not merely whether a ``<name>.bak`` file happens to
        exist on disk — see ``seed_file``'s reseed branch.
        """
        return any(
            entry.get("kind") == "file-backed-up" and entry.get("dest") == str(dest)
            for entry in self.entries()
        )

    def _record(self, entry: dict[str, object]) -> None:
        if self.dry_run:
            return
        self._append(entry)

    def _append(self, entry: dict[str, object]) -> None:
        """Durably append one JSON object as a line.

        Appends (rather than the whole-file write ``cli_common`` does) because
        a single ``write`` of one short line under ``O_APPEND`` is already atomic
        with respect to other appenders; flush + fsync is what makes it
        survive a crash. The containing directory is fsynced the first time
        the file is created so the new directory entry is durable too.
        The lock is defensive: each call opens its own handle, so concurrent
        appends can't interleave each other's buffers anyway, but threads are
        a supported caller pattern and the cost is negligible.
        """
        with self._append_lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            is_new = not self.path.exists()
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            if is_new:
                _fsync_dir(self.path.parent)


def _fsync_dir(directory: Path) -> None:
    """fsync a directory so a newly created entry within it is durable."""
    fd = os.open(str(directory), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# ── options and run context ───────────────────────────────────────────────────


@dataclass(frozen=True)
class Options:
    """Validated command-line options for one invocation."""

    harnesses: tuple[str, ...] = ()
    profile: str = "personal"
    rollback: bool = False
    force: bool = False
    dry_run: bool = False
    wipe: bool = False
    reseed: bool = False
    adopt: bool = False
    uninstall: bool = False
    yes: bool = False
    check_links: bool = False
    # rename-transition: remove after the clean-break renames
    report_legacy_env: bool = False
    report_uninstalled: bool = True
    force_uninstalled: bool = False
    quiet: bool = False
    verbose: bool = False
    force_harness: bool = False
    # --harness=all: missing CLIs are skipped with a note, not refused.
    harness_all: bool = False


@dataclass
class Context:
    """Everything a step needs: paths, options, history, and the skip tally."""

    repo_root: Path
    home: Path
    opts: Options
    manifest: Manifest
    reporter: Reporter
    system: str
    is_wsl: bool
    # Set by capture_uninstall_baseline (Linux, non-dry-run only); uninstall
    # records are saved by run_install after every step.
    uninstall_baseline: uninstall_state.Baseline | None = None

    @property
    def state_dir(self) -> Path:
        """Where the history log and profile marker live.

        Derived from the manifest's own path rather than re-hardcoding the
        directory name a second time -- two independent literals here and
        in ``build_context`` previously had to be kept in sync by hand,
        exactly the kind of duplication that let this directory's name
        drift out of agreement with itself. Invariant this relies on:
        every ``Manifest`` this codebase constructs lives directly inside
        the state directory (``state_dir / "history.jsonl"``, never
        nested deeper or pointed elsewhere) -- confirmed true of every
        real call site as of this writing; a future caller that breaks
        this invariant would silently corrupt ``state_dir`` too.
        """
        return self.manifest.path.parent

    @property
    def profile_marker(self) -> Path:
        """Marker file recording that this machine was provisioned as work."""
        return self.state_dir / "profile"

    @property
    def is_mac(self) -> bool:
        return self.system == "Darwin"

    @property
    def is_linux(self) -> bool:
        return self.system == "Linux"

    def has_harness(self, name: str) -> bool:
        """Return whether ``name`` was named in ``--harness`` this run."""
        return name in self.opts.harnesses

    def display(self, path: Path) -> str:
        """Render ``path`` with the home directory shortened back to ``~``."""
        return link_inspect.format_path(path, self.home)


def build_context(opts: Options, repo_root: Path | None = None) -> Context:
    """Assemble a :class:`Context` for a real run on this machine."""
    root = repo_root or Path(__file__).resolve().parent
    home = Path.home()
    system = platform.system()
    # The manifest path lives in link_inspect.manifest_path (the auditor
    # resolves the same constant) -- the "agent-toolkit" directory name is
    # load-bearing: both repos' install.py write a symlink-creation manifest
    # under a shared state directory, and orphan-cleanup
    # (install_symlinks' _cleanup_orphaned_links, run on every plain
    # install) deletes any manifest-recorded symlink this repo's own
    # links.toml doesn't produce. A shared state directory means each
    # repo's install treats the OTHER repo's still-wanted symlinks as its
    # own stale orphans and deletes them -- reproduced directly: a fresh
    # machine with the origin repo installed, then agent-toolkit installed
    # on top, loses the origin repo's personal-only scripts (dev_status_sync.py,
    # watchcommit_activity.py, herdr_queue_runner.py,
    # opencode_skills_sync_activity.py) with no warning under --quiet.
    # Giving agent-toolkit its own state directory makes this permanently
    # impossible, not just during a one-time cutover.
    return Context(
        repo_root=root,
        home=home,
        opts=opts,
        manifest=Manifest(manifest_path(home), dry_run=opts.dry_run),
        reporter=Reporter(),
        system=system,
        is_wsl=detect_wsl(system),
    )


# ── argument parsing ──────────────────────────────────────────────────────────


class _Parser(argparse.ArgumentParser):
    """ArgumentParser whose own errors exit 2 with the usage text, like the
    hand-rolled shell parser this replaces."""

    def error(self, message: str) -> NoReturn:
        """Route argparse's own parse failures through the shared exit path."""
        _fail(message, show_usage=True)


def _fail(message: str, *, show_usage: bool = False) -> NoReturn:
    """Print an argument error and exit 2, matching the shell version."""
    print(PALETTE.error(message), file=sys.stderr)
    if show_usage:
        print(USAGE, file=sys.stderr)
    raise SystemExit(2)


HARNESS_BINARIES: dict[str, str] = {
    name: spec.cli for name, spec in harness_spec.HARNESSES.items()
}

HARNESS_INSTALL_HINTS: dict[str, str] = {
    name: spec.install_hint for name, spec in harness_spec.HARNESSES.items()
}


def resolve_harness_binaries(opts: Options) -> tuple[Options, list[str], list[str]]:
    """Check the selected harnesses' CLIs against PATH.

    A harness named explicitly whose CLI is missing is an error, refusing the
    run. Under ``--harness=all`` it is dropped instead, with a note, so one
    uninstalled CLI never blocks the rest. ``--force-harness`` skips the PATH
    check entirely.

    Returns:
        The options with the final harness tuple, refusal errors, and notes.
    """
    notes: list[str] = []
    if opts.harness_all and opts.profile == "work":
        notes.append("skipping opencode: excluded from the work profile")
    if opts.force_harness:
        return opts, [], notes
    errors: list[str] = []
    kept: list[str] = []
    for harness in opts.harnesses:
        bin_name = HARNESS_BINARIES.get(harness)
        if not bin_name or have(bin_name):
            kept.append(harness)
            continue
        hint = HARNESS_INSTALL_HINTS.get(harness, "")
        hint_str = f" (install with: {hint})" if hint else ""
        if opts.harness_all:
            notes.append(f"skipping {harness}: '{bin_name}' not on PATH{hint_str}")
        else:
            errors.append(f"'{bin_name}' CLI binary is not installed on PATH{hint_str}")
    if opts.harness_all and not kept:
        errors.append("no harness CLI found on PATH for --harness=all")
    return (
        replace(opts, harnesses=tuple(kept) if opts.harness_all else opts.harnesses),
        errors,
        notes,
    )


def parse_args(argv: Sequence[str]) -> Options:
    """Parse and validate the command line.

    argparse handles the raw flag shapes; every semantic rule below is
    checked explicitly, in the same order and with the same messages the
    shell version used, because those messages are the documented contract
    (``test/scenarios.sh`` greps for them).

    Args:
        argv: Arguments without the program name.

    Returns:
        The validated options.

    Raises:
        SystemExit: 0 for ``--help``, 2 for any argument error.
    """
    parser = _Parser(add_help=False, allow_abbrev=False)
    cli_common.add_verbosity_args(parser)
    parser.add_argument("--profile", default=DEFAULT_PROFILE)
    # append, not store: --harness=claude --harness=copilot must accumulate
    # both, not silently drop the first on the second flag.
    parser.add_argument(
        "--harness",
        action="append",
        default=[],
        help=(
            "comma-separated harnesses to provision (claude, copilot, opencode, "
            "agy, pi, codex), or all: when installing, every harness whose CLI "
            "is on PATH; with --check-links, every harness"
        ),
    )
    parser.add_argument("--rollback", action="store_true")
    parser.add_argument("--wipe", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--dry-run", dest="dry_run", action="store_true")
    parser.add_argument("--reseed", action="store_true")
    parser.add_argument("--adopt", action="store_true")
    parser.add_argument("--force-harness", dest="force_harness", action="store_true")
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--check-links", dest="check_links", action="store_true")
    # rename-transition: remove after the clean-break renames
    parser.add_argument(
        "--report-legacy-env", dest="report_legacy_env", action="store_true"
    )
    parser.add_argument(
        "--report-uninstalled", dest="report_uninstalled", action="store_true"
    )
    parser.add_argument(
        "--no-report-uninstalled", dest="no_report_uninstalled", action="store_true"
    )
    parser.add_argument("-h", "--help", dest="help", action="store_true")

    args, extras = parser.parse_known_args(list(argv))

    if args.help:
        print(USAGE)
        raise SystemExit(0)

    # Unknown flags are reported before anything else, so an invocation with
    # both a typo'd flag and a bad value names the typo first — the same
    # order the shell version's parse loop produced.
    if extras:
        _fail(f"unknown argument: {extras[0]}", show_usage=True)

    if args.profile not in VALID_PROFILES:
        _fail(f"invalid --profile: {args.profile} (must be personal or work)")

    harness_set = bool(args.harness)
    harnesses: list[str] = []
    for flag_value in args.harness:
        harnesses.extend(flag_value.split(","))

    # An empty --harness= (stray trailing comma, or a copy-paste mistake)
    # gets its own message, checked ahead of the unknown-harness loop below —
    # otherwise it would be reported as an "unknown harness" with a blank name.
    for harness in harnesses:
        if not harness:
            _fail("--harness has an empty value — check for a stray comma")

    # `all` stands alone: checked before the unknown-name loop so all,bogus
    # names the mix, while all,all is still just all.
    harness_all = "all" in harnesses
    if harness_all and any(harness != "all" for harness in harnesses):
        _fail("--harness=all cannot be combined with other harness names")

    for harness in harnesses:
        if harness != "all" and harness not in VALID_HARNESSES:
            _fail(
                f"unknown harness: {harness} "
                "(must be claude, copilot, opencode, agy, pi, and/or codex, or all)"
            )

    # opencode never belongs on a work machine, full stop — not "tightened
    # settings," excluded entirely, the same way watchcommit is. Naming it is
    # refused; `all` just leaves it out.
    if args.profile == "work" and "opencode" in harnesses:
        _fail("--harness=opencode is not allowed with --profile=work")
    if harness_all:
        harnesses = [
            harness
            for harness in VALID_HARNESSES
            if not (args.profile == "work" and harness == "opencode")
        ]

    if args.adopt and args.reseed:
        _fail("--adopt and --reseed cannot be used together")

    # --uninstall is a standalone, undo-everything action, checked first (ahead
    # of --rollback's own alone-check below) so `--rollback --uninstall` names
    # the --uninstall conflict, not the rollback one. Written out literally
    # rather than copied from --rollback's check — --wipe and --no-nvim-pin
    # are deliberately included here for reasons specific to --uninstall that
    # don't apply to --rollback.
    if args.uninstall and (
        args.rollback
        or args.wipe
        or harness_set
        or args.profile != "personal"
        or args.force
        or args.reseed
        or args.adopt
        or args.check_links
    ):
        _fail("--uninstall must be used alone, with no other flags")

    # --check-links is a read-only audit, so unlike --uninstall/--rollback it
    # tolerates the two flags that scope *which* links.toml entries it
    # considers (--harness, --profile). Everything else either mutates the
    # machine or previews a mutation, and would be silently ignored here.
    # Checked ahead of --rollback's own alone-check so
    # `--rollback --check-links` names the audit flag, matching how --uninstall
    # takes precedence above.
    if args.check_links and (
        args.rollback
        or args.wipe
        or args.force
        or args.reseed
        or args.adopt
        or args.dry_run
    ):
        _fail("--check-links must be used alone, apart from --harness and --profile")

    # rename-transition: remove after the clean-break renames
    # --report-legacy-env only reads the environment; any other flag would be
    # silently ignored, so it runs alone (apart from --quiet/--verbose).
    if args.report_legacy_env and (
        args.harness
        or args.profile != DEFAULT_PROFILE
        or args.rollback
        or args.wipe
        or args.force
        or args.dry_run
        or args.reseed
        or args.adopt
        or args.uninstall
        or args.yes
        or args.check_links
        or args.force_harness
    ):
        _fail("--report-legacy-env must be used alone")

    if args.yes and not args.uninstall:
        _fail("--yes can only be used with --uninstall")

    # --rollback is an undo-only action. Rejecting --profile/--force
    # alongside it (not just --harness) keeps them from being silently
    # ignored, which would mislead someone into thinking they rolled back
    # "as work" or similar.
    if args.rollback and (
        harness_set
        or args.profile != "personal"
        or args.force
        or args.reseed
        or args.adopt
    ):
        _fail("--rollback must be used alone, with no other flags")

    if args.wipe and not args.rollback:
        _fail("--wipe can only be used with --rollback")

    if args.report_uninstalled and not args.check_links:
        _fail("--report-uninstalled can only be used with --check-links")

    if args.no_report_uninstalled and not args.check_links:
        _fail("--no-report-uninstalled can only be used with --check-links")

    if args.report_uninstalled and args.no_report_uninstalled:
        _fail(
            "--report-uninstalled and --no-report-uninstalled cannot be used together"
        )

    if (
        not args.rollback
        and not args.uninstall
        and not args.check_links
        and not args.report_legacy_env
        and not harness_set
    ):
        _fail(
            "no --harness specified — pass at least one of: "
            "claude, copilot, opencode, agy, pi, codex, or all",
            show_usage=True,
        )

    # Deduplicate while preserving first-seen order: --harness=claude,claude
    # is a typo, not a request to wire claude twice.
    seen: list[str] = []
    for harness in harnesses:
        if harness not in seen:
            seen.append(harness)

    return Options(
        harnesses=tuple(seen),
        profile=args.profile,
        rollback=args.rollback,
        force=args.force,
        dry_run=args.dry_run,
        wipe=args.wipe,
        reseed=args.reseed,
        adopt=args.adopt,
        uninstall=args.uninstall,
        yes=args.yes,
        check_links=args.check_links,
        report_legacy_env=args.report_legacy_env,
        report_uninstalled=not args.no_report_uninstalled,
        force_uninstalled=args.report_uninstalled,
        quiet=args.quiet,
        verbose=args.verbose,
        force_harness=args.force_harness,
        harness_all=harness_all,
    )


# ── subprocess plumbing ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class CommandResult:
    """Outcome of one external command: whether it succeeded, and its stdout."""

    ok: bool
    stdout: str = ""


def run_command(
    cmd: Sequence[str] | str, *, shell: bool = False, capture: bool = False
) -> CommandResult:
    """Run an external command, returning success rather than raising.

    Every package manager, installer, and service call in this file goes
    through this one wrapper — both so a missing binary degrades to a skip
    instead of a traceback, and so tests can stub the whole external world
    with a single monkeypatch.

    Args:
        cmd: Argument list, or a shell command string when ``shell`` is set.
        shell: Run through ``/bin/sh`` (needed for the ``curl … | sh``
            installers upstream projects publish).
        capture: Capture stdout instead of letting it stream to the terminal,
            and discard stderr. Every capture=True call site here is a
            detection probe (``brew shellenv``, ``systemctl --user
            show-environment``, ``nvim --version``), where a diagnostic on
            stderr is noise the caller already turns into a clean skip
            message — the same reason the shell version redirected these
            with ``&>/dev/null``.

    Returns:
        A :class:`CommandResult`; ``ok`` is False for a non-zero exit, a
        missing executable, or a permission error.
    """
    try:
        proc = subprocess.run(
            cmd,
            shell=shell,
            check=False,
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.DEVNULL if capture else None,
        )
    except OSError:
        return CommandResult(False)
    return CommandResult(proc.returncode == 0, proc.stdout or "")


def have(executable: str) -> bool:
    """Return whether ``executable`` is on PATH."""
    return shutil.which(executable) is not None


# Dry-run preview printing lives in cli_common (shared with settings_seed).
_preview = cli_common.preview


def _header(message: str, *, quiet: bool = False) -> None:
    """Print a section header line."""
    with _io_lock:
        cli_common.qprint(PALETTE.header(message), quiet=quiet)


# ── package inventory probes (uninstall support) ─────────────────────────────


def _capture_package_snapshot(manager: str) -> dict[str, str] | None:
    """Probe the live package/tool inventory for one manager.

    Returns None on a failed/unavailable probe — callers must skip
    recording that transaction entirely rather than record a misleading
    empty snapshot, since nothing downstream can yet distinguish "empty"
    from "probe failed" for transaction data (that distinction matters for
    uninstall-time removal decisions, which are not implemented yet — see
    execute_uninstall's docstring).
    """
    probes: dict[str, tuple[list[str], Callable[[str], dict[str, str]]]] = {
        "apt": (uninstall_state.dpkg_query_command(), uninstall_state.parse_dpkg_query),
        "dnf": (uninstall_state.rpm_qa_command(), uninstall_state.parse_rpm_qa),
        "npm": (
            uninstall_state.npm_ls_global_command(),
            uninstall_state.parse_npm_ls_global,
        ),
        "uv-tool": (
            uninstall_state.uv_tool_list_command(),
            uninstall_state.parse_uv_tool_list,
        ),
    }
    command, parse = probes[manager]
    result = run_command(command, capture=True)
    return parse(result.stdout) if result.ok else None


# ── symlink engine ────────────────────────────────────────────────────────────


# load_links, load_managed_dirs, and the pure link_applies/iter_concrete_links/
# gather_links machinery live in agent-scripts/link_inspect.py now (the
# extracted links.toml-audit module); they are re-exported from this module's
# import block above. Only the Context-coupled wrappers stay here.


def link_applies(spec: LinkSpec, ctx: Context) -> bool:
    """Return whether ``spec`` should be linked for this run's machine/options."""
    return link_inspect.link_applies(
        spec,
        harnesses=ctx.opts.harnesses,
        is_mac=ctx.is_mac,
        is_linux=ctx.is_linux,
        is_wsl=ctx.is_wsl,
        profile=ctx.opts.profile,
    )


def iter_concrete_links(
    spec: LinkSpec, ctx: Context
) -> Iterator[tuple[Path, Path, str]]:
    """Expand one ``links.toml`` row into concrete ``(src, dest, relative_src)`` triples."""
    return link_inspect.iter_concrete_links(
        spec, repo_root=ctx.repo_root, home=ctx.home
    )


def gather_links(
    ctx: Context, specs: Sequence[LinkSpec]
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
    return link_inspect.gather_links(
        specs,
        repo_root=ctx.repo_root,
        home=ctx.home,
        harnesses=ctx.opts.harnesses,
        is_mac=ctx.is_mac,
        is_linux=ctx.is_linux,
        is_wsl=ctx.is_wsl,
        profile=ctx.opts.profile,
    )


def _find_link_collision(
    links: Sequence[tuple[Path, Path, str, bool]],
) -> tuple[Path, str, str] | None:
    """Return ``(dest, first_src, second_src)`` for the first destination two
    distinct applicable sources claim, or None.

    Only applicable (this-run) triples are considered — a row merely gated
    off on this machine has nothing written this run, so it cannot collide
    with anything.
    """
    claimed: dict[Path, str] = {}
    for _src, dest, rel, applicable in links:
        if not applicable:
            continue
        seen = claimed.get(dest)
        if seen is not None and seen != rel:
            return dest, seen, rel
        claimed.setdefault(dest, rel)
    return None


def symlink(ctx: Context, src: Path, dest: Path) -> bool:
    """Link ``dest`` → ``src``, backing up whatever non-symlink is in the way.

    An already-correct symlink is a no-op and is deliberately *not*
    re-recorded in the history: recording it again on every re-run would
    make a later rollback try to remove a link an earlier run created and
    already accounted for.

    Args:
        ctx: The run context.
        src: Absolute path inside the repo.
        dest: Absolute destination path.

    Returns:
        True if the link is in place (or would be, in dry-run), False if the
        step was skipped.
    """
    if ctx.opts.dry_run:
        if dest.is_symlink():
            current = os.readlink(dest)
            if current == str(src):
                _preview(
                    f"{dest} already correctly linked → {src}, no-op",
                    quiet=ctx.opts.quiet,
                )
            else:
                _preview(
                    f"would relink {dest} → {src} (currently → {current})",
                    quiet=ctx.opts.quiet,
                )
        elif dest.exists():
            _preview(
                f"would back up {dest} → {dest}.bak, then link {dest} → {src}",
                quiet=ctx.opts.quiet,
            )
        else:
            _preview(f"would link {dest} → {src}", quiet=ctx.opts.quiet)
        return True

    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        ctx.reporter.skip(f"symlink {dest}", "could not create parent directory")
        return False

    was_link = dest.is_symlink()
    if dest.exists() and not was_link:
        backup = dest.with_name(dest.name + ".bak")
        try:
            if dest.is_dir():
                shutil.move(str(dest), str(backup))
            else:
                # Copy, never move: dest stays continuously present while
                # the backup is made, so a concurrent reader (e.g. a hook
                # runner resolving a script under this path) never sees
                # the file vanish — the following replace below is the
                # only mutation dest ever sees.
                shutil.copy2(dest, backup)
        except (OSError, shutil.Error):
            ctx.reporter.skip(f"symlink {dest}", "could not back up existing file")
            return False
        ctx.manifest.record_backup(dest, backup)
        print(f"  Backing up {dest} → {backup}")

    try:
        # Atomic placement: build the link under a dot-prefixed,
        # entropy-suffixed name in the same directory, then rename it over
        # the dest. rename(2) never follows symlinks in either argument, so
        # this replaces an existing link in one step — including a symlink
        # to a directory, which is replaced rather than descended into —
        # and never leaves dest missing between operations. The old
        # unlink-then-symlink_to dance had exactly the window this closes:
        # during a repoint of ~28 live shared-script links, every
        # active harness session on the machine could observe (and fail
        # hard on) a missing guard_rails.py for the duration.
        # The old comment's `ln -sf`-into-a-directory concern doesn't
        # apply: that was an artifact of unlink-first ordering, not of
        # rename — and fresh creations need no special case either, since
        # rename onto a nonexistent dest is a plain create.
        temp = dest.parent / f".{dest.name}.tmp-{os.getpid()}-{uuid4().hex}"
        try:
            os.symlink(str(src), temp)
            os.replace(temp, dest)
        finally:
            # After a successful replace the temp path no longer exists
            # (it *is* dest now); missing_ok covers that and the
            # failure paths alike.
            temp.unlink(missing_ok=True)
    except OSError:
        ctx.reporter.skip(f"symlink {dest}", "ln failed")
        return False

    if not was_link:
        ctx.manifest.record_symlink(dest, src)
    cli_common.qprint(PALETTE.ok(f"  linked {dest}"), quiet=ctx.opts.quiet)
    return True


def _vscode_wsl_user_dir() -> Path | None:
    """Locate the Windows-side VS Code user directory from WSL.

    Under WSL, VS Code is normally driven from the Windows GUI via the
    Remote-WSL extension, so the real user settings.json lives in the
    Windows user profile, not the WSL filesystem. The profile directory is
    derived from the Windows-side ``code`` shim's own path (inherited onto
    PATH via WSL interop) rather than hardcoding a username.

    Returns:
        The ``.../AppData/Roaming/Code/User`` directory, or None if no
        Windows-side ``code`` CLI is on PATH.
    """
    # Fast path: check PATH directories containing '/mnt/' and 'Code' first
    # to avoid slow full-PATH traversal across dozens of Windows dirs under WSL.
    path_env = os.environ.get("PATH", "")
    code_bin: str | None = None
    for d in path_env.split(":"):
        if "/mnt/" in d and ("VS Code" in d or "Code" in d):
            cand = Path(d) / "code"
            if cand.is_file():
                code_bin = str(cand)
                break
    if not code_bin:
        code_bin = shutil.which("code")
    if not code_bin:
        return None
    parts = Path(code_bin).parts
    if "AppData" not in parts or not code_bin.startswith("/mnt/"):
        return None
    win_user_dir = Path(*parts[: parts.index("AppData")])
    if "Users" not in parts:
        return None
    return win_user_dir / "AppData" / "Roaming" / "Code" / "User"


def install_symlinks(
    ctx: Context, links: Sequence[tuple[Path, Path, str, bool]]
) -> None:
    """Link every applicable expanded ``links.toml`` entry.

    ``links`` is a pre-gathered expansion (see :func:`gather_links`) rather
    than the raw specs, so a ``dir=true`` row's files are already individual
    triples by the time this runs. The WSL VS Code case isn't handled here
    even though it's a symlink candidate everywhere else: see
    ``seed_vscode_settings``.

    An instruction row retargeted between the bare core and the composed file
    (an overlay added or removed since the last run) is recorded again:
    :func:`symlink` records only links it creates, and rollback leaves a link
    alone once its target differs from the recorded one, which would strand
    it dangling at the composed file rollback has just removed.
    """
    _header("==> Symlinking repo files...", quiet=ctx.opts.quiet)

    for src, dest, rel, applicable in links:
        if not applicable:
            continue
        retarget = (
            rel == link_inspect.PERSONAL_OVERLAY_SRC_REL
            and dest.is_symlink()
            and os.readlink(dest) != str(src)
        )
        if symlink(ctx, src, dest) and retarget and not ctx.opts.dry_run:
            ctx.manifest.record_symlink(dest, src)


# ── copy-once seeds and drift detection ───────────────────────────────────────


def _replace_stale_vscode_symlink(ctx: Context, dest: Path) -> None:
    """Remove a stale WSL-only VS Code symlink so ``seed_file`` copies for real.

    A symlink WSL creates on a DrvFs path uses a private WSL-only reparse
    tag that native Windows processes — including VS Code itself — can't
    resolve. ``dest.is_file()`` still reports True for the dead link (it
    resolves fine from WSL), so without this, ``seed_file``'s "already
    seeded" check would treat a machine stuck in the broken symlink state
    as done and never migrate it to a real copy.
    """
    if not dest.is_symlink():
        return
    if ctx.opts.dry_run:
        _preview(
            f"would remove stale WSL symlink at {ctx.display(dest)} and copy instead",
            quiet=ctx.opts.quiet,
        )
        return
    dest.unlink()


def seed_vscode_settings(ctx: Context) -> list[tuple[str, tuple[str, str]]]:
    """Seed the Windows-side VS Code settings.json and keybindings.json under WSL.

    These can't be symlinked (see ``install_symlinks``'s docstring): a
    WSL-side symlink onto a DrvFs path is unreadable by native Windows
    processes, so they're copy-once seeds like Claude Code's settings.json
    and opencode's opencode.jsonc, just forced by an OS limitation instead
    of a live-rewrite one.

    Returns:
        ``[(display path, (seed filename, drift description)), ...]``, one
        entry per file, or ``[]`` when not applicable (not WSL, or WSL
        without a Windows-side ``code`` CLI on PATH).
    """
    if not ctx.is_wsl:
        return []
    user_dir = _vscode_wsl_user_dir()
    if user_dir is None:
        ctx.reporter.skip(
            "VS Code settings",
            "WSL detected but no Windows-side 'code' CLI found on PATH",
        )
        return []
    results: list[tuple[str, tuple[str, str]]] = []
    for name in ("settings.json", "keybindings.json"):
        seed = ctx.repo_root / "vscode" / name
        dest = user_dir / name
        if not ctx.opts.adopt:
            _replace_stale_vscode_symlink(ctx, dest)
        drift = seed_file(
            ctx,
            seed,
            dest,
            skip_label=f"{name} seed",
            drift=describe_vscode_drift,
            adopt_drift=settings_seed._describe_vscode_text,
            run_command=run_command,
        )
        results.append((ctx.display(dest), (name, drift)))
    return results


def seed_claude_settings(ctx: Context) -> tuple[str, str]:
    """Seed ~/.claude/settings.json, if Claude Code was selected.

    Returns:
        ``(seed filename, drift description)``; both empty when the harness
        wasn't selected.
    """
    if not ctx.has_harness("claude"):
        return "", ""
    name = "settings.work.json" if ctx.opts.profile == "work" else "settings.json"
    seed = ctx.repo_root / "claude" / name
    dest = ctx.home / ".claude" / "settings.json"
    drift = seed_file(
        ctx,
        seed,
        dest,
        skip_label="settings.json seed",
        drift=lambda seed_path, live_path: describe_settings_drift(
            seed_path, live_path, home=ctx.home
        ),
        adopt_drift=lambda seed_text, live_text: settings_seed._describe_settings_text(
            seed_text, live_text, home=ctx.home
        ),
        hook_layout="settings",
        hook_guard=lambda path: setup_check._hook_registered("claude", path),
        run_command=run_command,
    )
    return name, drift


def _agy_hooks_paths(ctx: Context) -> tuple[Path, Path]:
    """Return ``(repo seed, live destination)`` for agy's hook config."""
    return ctx.repo_root / "agy" / "hooks.json", (
        ctx.home / ".gemini" / "config" / "hooks.json"
    )


def migrate_herdr_hook_ownership(ctx: Context) -> None:
    """Move already-installed machines to herdr-owned hook wiring, once.

    Two independent, idempotent edits, both about live files this toolkit used
    to write: agy's hooks config stops being a symlink into the checkout (so a
    third-party installer writes a live copy, never a tracked file), and the
    toolkit's retired herdr seed command is removed from claude's live settings
    by exact-string match (it duplicated herdr's own entry).
    """
    if ctx.opts.adopt:
        return
    _migrate_agy_hooks_link(ctx)
    _prune_retired_claude_hooks(ctx)


def _migrate_agy_hooks_link(ctx: Context) -> None:
    """Replace an owned ``~/.gemini/config/hooks.json`` symlink with a live
    copy. Returns on any link this toolkit does not own — that refusal only
    ever skips the agy migration, never the independent claude prune."""
    seed, dest = _agy_hooks_paths(ctx)
    if link_inspect.is_symlink(dest):
        recorded = [
            str(entry.get("src", ""))
            for entry in ctx.manifest.entries()
            if entry.get("kind") == "symlink-created"
            and Path(str(entry.get("dest", ""))) == dest
        ]
        owned = any(link_inspect.is_orphan_owned(dest, src) for src in recorded)
        if not owned and not recorded:
            # No history on this machine: the link is ours only if it still
            # resolves to this repo's own seed (relative to its own directory).
            try:
                target = Path(os.readlink(dest))
            except OSError:
                return
            if not target.is_absolute():
                target = dest.parent / target
            owned = target.resolve() == seed.resolve()
        if not owned:
            return  # another tool's link — never touched
    if link_inspect.is_symlink(dest) and ctx.opts.dry_run:
        _preview(
            f"would replace symlink {ctx.display(dest)} with a live copy of {seed.name}",
            quiet=ctx.opts.quiet,
        )
    elif link_inspect.is_symlink(dest):
        try:
            payload = dest.read_text(encoding="utf-8")
        except OSError:
            payload = seed.read_text(encoding="utf-8")  # dangling: ours, rebuild it
        try:
            cli_common.atomic_write_text(
                dest,
                payload,
                mode=stat.S_IMODE(seed.stat().st_mode),
                follow_symlinks=False,
            )
        except OSError:
            ctx.reporter.skip("agy hooks symlink migration", "could not write the copy")
        else:
            ctx.manifest.remove_symlink_entries({dest})
            ctx.manifest.record_copy(dest)
            cli_common.qprint(
                cli_common.PALETTE.ok(
                    f"  replaced {ctx.display(dest)} symlink with a live copy"
                ),
                quiet=ctx.opts.quiet,
            )


def _prune_retired_claude_hooks(ctx: Context) -> None:
    """Drop this toolkit's retired herdr seed command from claude's live
    settings, by exact-string match on ``RETIRED_HOOK_COMMANDS``."""
    claude_live = ctx.home / ".claude" / "settings.json"
    if not ctx.has_harness("claude") or not claude_live.is_file():
        return
    try:
        data = json.loads(claude_live.read_text(encoding="utf-8"))
        if not isinstance(data["hooks"], dict):
            return
    except (OSError, ValueError, KeyError, TypeError):
        return
    pruned = settings_seed.filter_hook_entries(
        data,
        layout="settings",
        matches=lambda entry: (
            isinstance(entry, dict)
            and entry.get("command") in harness_spec.RETIRED_HOOK_COMMANDS
        ),
    )
    if pruned == data:
        return
    if ctx.opts.dry_run:
        _preview(
            f"would prune this toolkit's retired herdr hook entry from "
            f"{ctx.display(claude_live)} (herdr owns it now)",
            quiet=ctx.opts.quiet,
        )
        return
    data = pruned
    backup = claude_live.with_name(claude_live.name + ".bak")
    if not backup.exists() and not ctx.manifest.has_backup(claude_live):
        shutil.copy2(claude_live, backup)
        ctx.manifest.record_backup(claude_live, backup)
    cli_common.atomic_write_text(
        claude_live,
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        mode=stat.S_IMODE(claude_live.stat().st_mode),
    )
    cli_common.qprint(
        cli_common.PALETTE.ok(
            f"  pruned this toolkit's retired herdr hook entry from "
            f"{ctx.display(claude_live)} (herdr owns it now — "
            "`herdr integration install claude`)"
        ),
        quiet=ctx.opts.quiet,
    )


def seed_agy_hooks(ctx: Context) -> tuple[str, str]:
    """Seed ~/.gemini/config/hooks.json (agy), if agy was selected.

    A copy-once seed like Claude Code's settings.json, for the same reason:
    herdr's integration installer rewrites the live file, and a symlink would
    make it rewrite the tracked repo copy instead.

    Returns:
        ``(seed filename, drift description)``; both empty when the harness
        wasn't selected or our own symlink is still awaiting migration.
    """
    if not ctx.has_harness("agy"):
        return "", ""
    _seed, dest = _agy_hooks_paths(ctx)
    if link_inspect.is_symlink(dest):
        return "", ""
    return "hooks.json", seed_file(
        ctx,
        _agy_hooks_paths(ctx)[0],
        dest,
        skip_label="agy hooks.json seed",
        drift=lambda seed_path, live_path: settings_seed.describe_agy_hooks_drift(
            seed_path, live_path, home=ctx.home
        ),
        adopt_drift=lambda seed_text, live_text: settings_seed._describe_agy_hooks_text(
            seed_text, live_text, home=ctx.home
        ),
        hook_layout="agy",
        hook_guard=lambda path: setup_check._hook_registered("agy", path),
        run_command=run_command,
    )


def seed_pi_settings(ctx: Context) -> tuple[str, str]:
    """Seed ~/.pi/agent/settings.json, if Pi was selected.

    Structurally like Claude Code's settings.json (just a ``skills`` array,
    no bash permission allowlist to watch for a live bypass on — that lives
    in ``permission-gate.ts``, a plain symlink, not this seeding subsystem),
    so this mirrors ``seed_claude_settings``'s simpler copy-once-and-report-
    drift shape rather than ``seed_opencode_config``'s allowlist-bypass
    detection. See ``pi/CLAUDE_CODE_PARITY.md`` §3 and §7.

    Returns:
        ``(seed filename, drift description)``; both empty when the harness
        wasn't selected.
    """
    if not ctx.has_harness("pi"):
        return "", ""
    name = "settings.json"
    seed = ctx.repo_root / "pi" / name
    dest = ctx.home / ".pi" / "agent" / "settings.json"
    return name, seed_file(
        ctx,
        seed,
        dest,
        skip_label="pi settings.json seed",
        drift=describe_settings_drift,
        adopt_drift=settings_seed._describe_settings_text,
        run_command=run_command,
    )


def sync_codex_rules(ctx: Context) -> bool:
    """Write ``~/.codex/rules/agent-toolkit.rules`` from the generated seed.

    Like ``sync_codex_skills`` and for the same two reasons: Codex's rule
    scanner ignores a *symlinked* ``.rules`` file (confirmed live on
    0.174.0), and nothing in this file is meant for a user to hand-customize —
    it is compiled from ``permission_matrix.py``. So this overwrites a stale
    copy back into sync on every run instead of the copy-once-and-report
    semantics of ``settings_seed.seed_file``; Codex never writes this file
    (its own approvals go to ``default.rules``), so there is nothing to
    preserve. ``os.replace`` never follows a symlink target, so a destination
    left as a symlink ends as a real file and the linked file is untouched.

    The writes are home-expanded: a command containing ``~`` is not split by
    Codex and can never match a rule, so the live copy carries absolute paths
    while the tracked seed stays machine-independent.

    Returns:
        Whether this run wrote the file (created or updated); ``False`` when
        Codex wasn't selected, the copy was already current, or the seed could
        not be rendered (reported as a skipped step).
    """
    if not ctx.has_harness("codex"):
        return False
    seed = ctx.repo_root / "codex" / "rules" / "agent-toolkit.rules"
    if not seed.is_file():
        ctx.reporter.skip(
            "codex rules", "repo seed codex/rules/agent-toolkit.rules is missing"
        )
        return False
    try:
        content = gen_permissions.expand_codex_paths(
            seed.read_text(encoding="utf-8"), ctx.home
        )
    except (OSError, ValueError):
        ctx.reporter.skip(
            "codex rules",
            "repo seed is unreadable or its pattern list does not parse — "
            "regenerate it with gen_permissions.py",
        )
        return False
    dest = ctx.home / ".codex" / "rules" / "agent-toolkit.rules"
    want = content.encode("utf-8")
    try:
        current = (
            dest.read_bytes() if dest.is_file() and not dest.is_symlink() else None
        )
    except OSError:
        # Unreadable (a stray mode) means it cannot be current: rewrite it.
        current = None
    if current == want:
        return False
    if ctx.opts.dry_run:
        _preview(
            f"would sync {ctx.display(dest)} ← {ctx.display(seed)}",
            quiet=ctx.opts.quiet,
        )
        return True
    try:
        # atomic_write_bytes creates the parent directory. follow_symlinks=False:
        # a symlink here is ignored by Codex, so the write replaces the directory
        # entry itself and leaves whatever it pointed at untouched.
        cli_common.atomic_write_bytes(dest, want, mode=0o644, follow_symlinks=False)
    except OSError:
        ctx.reporter.skip("codex rules", "copy failed")
        return False
    ctx.manifest.record_copy(dest)
    cli_common.qprint(PALETTE.ok(f"  synced {ctx.display(dest)}"), quiet=ctx.opts.quiet)
    return True


def compose_personal_instructions(
    ctx: Context, links: Sequence[tuple[Path, Path, str, bool]]
) -> bool:
    """Write the composed instructions file when a personal overlay exists.

    ``<toolkit-root>/personal-instructions.md`` is the user's own layer on
    top of ``claude/CORE_INSTRUCTIONS.md``; every harness loads exactly one
    global instructions file, so the two are joined into
    ``<toolkit-root>/generated/CORE_INSTRUCTIONS.md``, which the instruction
    destinations then link (``link_inspect.instructions_source``). Rewritten
    only when the live file matches its recorded toolkit digest or is missing;
    external drift is reported and left in place. The overlay itself is only
    ever read. Must run before :func:`install_symlinks`, and only
    composes when an applicable row in ``links`` links the instructions, so
    no run writes a file nothing links.

    Returns:
        Whether the instruction destinations may be linked this run.
        ``False`` only when an overlay exists but could not be composed
        (reported as a skipped step, so the run exits 1): the caller then
        leaves those links as they are rather than repoint them at a file
        that was not written or silently fall back to the bare core.
    """
    try:
        overlay = link_inspect.personal_instructions_path(ctx.home)
        dest = link_inspect.composed_instructions_path(ctx.home)
    except ValueError as exc:
        ctx.reporter.skip("personal instructions", str(exc))
        return False
    rel = link_inspect.PERSONAL_OVERLAY_SRC_REL
    if not os.path.lexists(overlay) or not any(
        applicable and row_rel == rel for _src, _dest, row_rel, applicable in links
    ):
        return True
    core = ctx.repo_root / link_inspect.PERSONAL_OVERLAY_SRC_REL
    try:
        want = link_inspect.compose_instructions(
            core.read_text(encoding="utf-8"), overlay.read_text(encoding="utf-8")
        ).encode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        ctx.reporter.skip("personal instructions", f"could not read input: {exc}")
        return False

    want_sha = hashlib.sha256(want).hexdigest()
    live_state, current, live_error = link_inspect.read_regular_file(dest)
    if live_state == "error":
        ctx.reporter.skip(
            "personal instructions",
            f"could not read composed file {ctx.display(dest)}: {live_error}",
        )
        return False

    baseline = link_inspect.inspect_composed_copy_manifest(ctx.manifest.path, dest)
    if baseline.state == "manifest-error":
        ctx.reporter.skip(
            "personal instructions",
            f"could not verify composed-file manifest for {ctx.display(dest)}: "
            f"{baseline.error_text}",
        )
        return False

    if current == want:
        if baseline.state == "digest" and baseline.sha256 == want_sha:
            return True
        if not ctx.opts.dry_run:
            try:
                ctx.manifest.record_copy(dest, sha256=want_sha)
            except (OSError, ValueError) as exc:
                ctx.reporter.skip(
                    "personal instructions",
                    f"could not record composed-file digest for "
                    f"{ctx.display(dest)}: {exc}",
                )
                return False
        return True

    if current is not None:
        live_sha = hashlib.sha256(current).hexdigest()
        if baseline.state == "digest" and live_sha == baseline.sha256:
            pass
        else:
            ctx.reporter.skip(
                "personal instructions",
                f"composed instructions drift in {ctx.display(dest)}; move only "
                f"the external text into {ctx.display(overlay)}, remove "
                f"{ctx.display(dest)}, then rerun",
            )
            return False

    if ctx.opts.dry_run:
        _preview(
            f"would compose {ctx.display(dest)} ← {ctx.display(core)} + "
            f"{ctx.display(overlay)}",
            quiet=ctx.opts.quiet,
        )
        return True
    try:
        cli_common.atomic_write_bytes(dest, want, mode=0o644, follow_symlinks=False)
    except OSError:
        ctx.reporter.skip("personal instructions", "write failed")
        return False
    try:
        ctx.manifest.record_copy(dest, sha256=want_sha)
    except (OSError, ValueError) as exc:
        ctx.reporter.skip(
            "personal instructions",
            f"could not record composed-file digest for {ctx.display(dest)}: {exc}",
        )
        return False
    cli_common.qprint(
        PALETTE.ok(f"  composed {ctx.display(dest)}"), quiet=ctx.opts.quiet
    )
    return True


def seed_opencode_config(ctx: Context) -> tuple[str, str]:
    """Seed ~/.config/opencode/opencode.jsonc, if opencode was selected.

    opencode is never installed on a work machine at all — parse_args
    rejects --profile=work combined with --harness=opencode outright — so
    there is only one variant of this seed file.

    Returns:
        ``(seed filename, drift description)``; both empty when the harness
        wasn't selected.
    """
    if not ctx.has_harness("opencode"):
        return "", ""
    name = "opencode.jsonc"
    seed = ctx.repo_root / "opencode" / name
    dest = ctx.home / ".config" / "opencode" / "opencode.jsonc"
    return name, seed_file(
        ctx,
        seed,
        dest,
        skip_label="opencode.jsonc seed",
        drift=describe_opencode_drift,
        adopt_drift=lambda seed_text, live_text: settings_seed._describe_opencode_text(
            seed_text, live_text, adopt=True
        ),
        adopt_blocker=settings_seed._opencode_adopt_blocker,
        run_command=run_command,
    )


# The v2 successor of v1 tui.json's "session_toggle_generic_tool_output":
# "ctrl+o" binding. Verified against opencode 2.4.4 in an isolated TUI --
# cycling the transcript between "+ 1 command" and the expanded
# "$ <command> / output" rendering. Bound explicitly it also overrides v2's
# new default of ctrl+o for open.menu.
OPENCODE_CLI_KEYBIND: tuple[str, str] = ("session.verbosity.cycle", "ctrl+o")

# Per-file TUI plugin paths from the pre-v2 layout, left behind in cli.json
# by v2's tui.json migration. v2 skips them with a warning on every start
# ("configured local paths must name directories"); the ported plugins are
# auto-discovered from plugins/<name>/tui.ts and need no cli.json entry.
OPENCODE_STALE_CLI_PLUGIN_ENTRIES: tuple[str, ...] = (
    "./tui/permission-gate.ts",
    "./tui/trust-session.ts",
    "./tui/model-picker.ts",
)


def merge_opencode_cli_config(ctx: Context) -> None:
    """Manage the agent-toolkit keybind inside the user's ``cli.json``.

    opencode v2 ignores ``tui.json`` whenever a migrated ``cli.json``
    exists (and a fresh ``tui.json`` is migrated into a ``cli.json`` that
    drops its keybinds entirely), so the repo cannot ship the TUI keybind
    as a file the way v1 did. Instead the installer merges one managed
    entry into ``~/.config/opencode/cli.json``:

    - ``keybinds["session.verbosity.cycle"] = "ctrl+o"`` -- set only when
      the user has not bound that command themselves; a deliberate user
      binding (including ``"none"``/``false``) always wins.
    - the stale ``./tui/*.ts`` plugin entries above are removed from
      ``plugins``; everything else -- theme, session, diffs, other plugin
      entries -- is preserved byte-for-byte in its original order.

    The file is a user-owned config, not a repo seed: a missing file is
    created (mode 0600, matching opencode's own), an unparseable one is
    skipped loudly rather than clobbered, and the write is atomic
    (temp file + ``os.replace``). Uninstall leaves the file alone for the
    same reason -- the merge never owns more than the one keybind.
    """
    if not ctx.has_harness("opencode"):
        return
    dest = ctx.home / ".config" / "opencode" / "cli.json"
    if not dest.exists():
        doc: dict[str, object] = {
            "$schema": "https://opencode.ai/v2/cli.json",
            "keybinds": {OPENCODE_CLI_KEYBIND[0]: OPENCODE_CLI_KEYBIND[1]},
        }
        if ctx.opts.dry_run:
            _preview(
                f"would create {ctx.display(dest)} with the managed "
                f"{OPENCODE_CLI_KEYBIND[0]} keybind",
                quiet=ctx.opts.quiet,
            )
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        cli_common.atomic_write_text(dest, json.dumps(doc, indent=2) + "\n", mode=0o600)
        cli_common.qprint(
            PALETTE.ok(
                f"  created {ctx.display(dest)} with the managed "
                f"{OPENCODE_CLI_KEYBIND[0]} keybind"
            ),
            quiet=ctx.opts.quiet,
        )
        return

    try:
        parsed: object = json.loads(dest.read_text(encoding="utf-8"))
    except ValueError:
        ctx.reporter.skip(
            "cli.json keybind merge",
            f"{ctx.display(dest)} is not valid JSON; left untouched",
        )
        return
    if not isinstance(parsed, dict):
        ctx.reporter.skip(
            "cli.json keybind merge",
            f"{ctx.display(dest)} is not a JSON object; left untouched",
        )
        return
    doc = parsed

    changes: list[str] = []
    plugins = doc.get("plugins")
    if isinstance(plugins, list):
        kept = [
            entry
            for entry in plugins
            if not (
                isinstance(entry, str) and entry in OPENCODE_STALE_CLI_PLUGIN_ENTRIES
            )
        ]
        if kept != plugins:
            doc["plugins"] = kept
            changes.append("removed stale ./tui/*.ts plugin entries")

    keybinds = doc.get("keybinds")
    if not isinstance(keybinds, dict):
        keybinds = {}
        doc["keybinds"] = keybinds
    if OPENCODE_CLI_KEYBIND[0] not in keybinds:
        keybinds[OPENCODE_CLI_KEYBIND[0]] = OPENCODE_CLI_KEYBIND[1]
        changes.append(f"bound {OPENCODE_CLI_KEYBIND[0]} to {OPENCODE_CLI_KEYBIND[1]}")

    if not changes:
        return
    if ctx.opts.dry_run:
        for change in changes:
            _preview(
                f"would update {ctx.display(dest)}: {change}", quiet=ctx.opts.quiet
            )
        return
    # The shared writer preserves the file's own permissions (its default
    # mode behavior) and resolves a symlinked dest to its target, so the
    # merge never re-chowns a user config to the installer's defaults.
    cli_common.atomic_write_text(dest, json.dumps(doc, indent=2) + "\n")
    for change in changes:
        cli_common.qprint(
            PALETTE.ok(f"  {ctx.display(dest)}: {change}"),
            quiet=ctx.opts.quiet,
        )


def sync_codex_skills(ctx: Context) -> list[str]:
    """Copy each ``codex/skills/<name>/SKILL.md`` into ``~/.codex/skills/<name>/``.

    Every other harness's skills are plain ``[[link]]`` symlink rows in
    links.toml. Codex's can't be: its skill scanner does not follow
    symlinks for USER-scope discovery -- confirmed live (2026-09-08,
    atk-codex-skill-copy-fix) by swapping one skill's symlink for a real
    file copy at the identical path. The copy appeared in ``codex exec``'s
    skill list immediately; the symlink was invisible to both
    ``$skill-name`` and implicit matching, even after a full session
    restart.

    This mirrors the ``seed_*`` functions' shape above but not their
    copy-once-and-report-drift semantics: nothing here is meant for a user
    to hand-customize (same policy as every symlinked skill on every other
    harness), so unlike settings.json this unconditionally overwrites a
    stale copy back into sync on every run, rather than merely reporting
    the drift. A destination that is still the old (pre-fix) symlink is
    replaced the same way -- ``os.replace`` never follows a symlink target,
    so this always ends with a real file, never a symlink left in place.

    Known gap: unlike the ``[[link]]``-driven symlinks, a skill retired
    from ``codex/skills/`` later leaves its old ``~/.codex/skills/<name>/``
    copy behind with no automatic orphan-cleanup (that mechanism only
    tracks manifest-recorded symlinks) -- remove a retired skill's
    directory by hand if this list ever shrinks.

    Returns:
        Names of skills this run actually wrote (created or updated);
        empty when Codex wasn't selected or every copy was already current.
    """
    if not ctx.has_harness("codex"):
        return []
    src_root = ctx.repo_root / "codex" / "skills"
    if not src_root.is_dir():
        return []
    updated: list[str] = []
    for skill_dir in sorted(p for p in src_root.iterdir() if p.is_dir()):
        src = skill_dir / "SKILL.md"
        if not src.is_file():
            continue
        name = skill_dir.name
        dest = ctx.home / ".codex" / "skills" / name / "SKILL.md"
        src_bytes = src.read_bytes()
        if dest.is_file() and not dest.is_symlink() and dest.read_bytes() == src_bytes:
            continue
        if ctx.opts.dry_run:
            _preview(
                f"would sync {ctx.display(dest)} ← {ctx.display(src)}",
                quiet=ctx.opts.quiet,
            )
            updated.append(name)
            continue
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            ctx.reporter.skip(
                f"codex skill {name}", "could not create parent directory"
            )
            continue
        try:
            # follow_symlinks=False: a destination still holding the old
            # (pre-fix) symlink must end up a real file, never a symlink left
            # in place — so the write replaces the directory entry itself.
            # mode=0o644 matches what the old temp file + rename produced under
            # the usual umask, so the installed skill's mode does not change.
            cli_common.atomic_write_bytes(
                dest, src_bytes, mode=0o644, follow_symlinks=False
            )
        except OSError:
            ctx.reporter.skip(f"codex skill {name}", "copy failed")
            continue
        ctx.manifest.record_copy(dest)
        cli_common.qprint(
            PALETTE.ok(f"  synced {ctx.display(dest)}"), quiet=ctx.opts.quiet
        )
        updated.append(name)
    return updated


# ── services ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ManagedService:
    """One systemd --user service this installer enables/disables/tracks.

    ``name`` feeds ``uninstall_state.service_key("systemd", name)`` for baseline and
    ledger lookups; ``unit`` is the literal systemctl unit name used in
    every systemctl-facing command. These are deliberately two different
    strings, not one — see the uninstall preflight/execute call sites below.
    """

    name: str
    unit: str


MANAGED_SERVICES: list[ManagedService] = []


def _probe_systemctl_word(word: str, cmd: list[str]) -> bool | None:
    """Run a ``systemctl --user is-<x>``-style probe by matching its stdout word.

    Exit code alone can't distinguish "answered no" from "couldn't run" —
    ``systemctl --user is-enabled`` exits non-zero for a genuinely disabled
    unit too. True/False for a real answer; None (unavailable/unanswerable)
    only when there's no recognizable word at all.
    """
    if not have("systemctl"):
        return None
    text = run_command(cmd, capture=True).stdout.strip()
    if text == word:
        return True
    if text:
        return False
    return None


def _probe_linger(user: str) -> bool | None:
    if not have("loginctl") or not user:
        return None
    text = run_command(
        ["loginctl", "show-user", user, "--property=Linger"], capture=True
    ).stdout.strip()
    if text == "Linger=yes":
        return True
    if text == "Linger=no":
        return False
    return None


def _capture_live_service(ctx: Context, service: ManagedService) -> dict[str, object]:
    """Fresh is-enabled/is-active/linger probe, for capture or classification."""
    enabled = _probe_systemctl_word(
        "enabled", ["systemctl", "--user", "is-enabled", service.unit]
    )
    active = _probe_systemctl_word(
        "active", ["systemctl", "--user", "is-active", service.unit]
    )
    linger = _probe_linger(_current_user())
    return uninstall_state.build_service_record(
        enabled=enabled, active=active, linger=linger
    )


def capture_service_baseline(ctx: Context) -> None:
    """Capture every managed service's service/linger state, immediately
    before :func:`enable_managed_services` runs — capturing any later would
    record the post-install enabled state as baseline and uninstall would
    never disable anything.
    """
    if (
        not ctx.is_linux
        or ctx.opts.dry_run
        or ctx.opts.profile == "work"
        or ctx.uninstall_baseline is None
    ):
        return
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    layer = {
        uninstall_state.service_key("systemd", service.name): _capture_live_service(
            ctx, service
        )
        for service in MANAGED_SERVICES
    }
    ctx.uninstall_baseline.add_layer(stamp, layer)


def _enable_service(ctx: Context, service: ManagedService) -> None:
    """Enable and start one managed systemd --user unit (Linux, non-work)."""
    if (
        not have("systemctl")
        or not run_command(["systemctl", "--user", "show-environment"], capture=True).ok
    ):
        ctx.reporter.skip(
            f"{service.name} service",
            "systemd --user unavailable (enable systemd in /etc/wsl.conf?)",
        )
        return
    if ctx.opts.dry_run:
        _preview(
            f"would enable+start {service.name} systemd user service, "
            f"enable-linger for {_current_user()}",
            quiet=ctx.opts.quiet,
        )
        return
    _header(
        f"==> Enabling {service.name} systemd user service...", quiet=ctx.opts.quiet
    )
    run_command(["systemctl", "--user", "daemon-reload"])
    if run_command(["systemctl", "--user", "enable", "--now", service.unit]).ok:
        # Without lingering, the service dies when the last WSL/SSH session
        # closes — enable-linger keeps the user manager (and this unit) up.
        if not run_command(
            ["loginctl", "enable-linger", _current_user()], capture=True
        ).ok:
            cli_common.qprint(
                "  note: loginctl enable-linger failed — "
                "service won't survive full logout",
                quiet=ctx.opts.quiet,
            )
    else:
        ctx.reporter.skip(
            f"{service.name} service", "systemctl --user enable --now failed"
        )


def enable_managed_services(ctx: Context) -> None:
    """Enable and start every managed systemd --user unit (Linux, non-work)."""
    if not ctx.is_linux or ctx.opts.profile == "work":
        return
    for service in MANAGED_SERVICES:
        _enable_service(ctx, service)


GLOBAL_GIT_HOOKS_PATH_KEY = "core.hooksPath"


def _global_git_hooks_path() -> str | None:
    """Read the current global ``core.hooksPath``, or None if unset."""
    result = run_command(
        ["git", "config", "--global", "--get", GLOBAL_GIT_HOOKS_PATH_KEY], capture=True
    )
    value = result.stdout.strip() if result.ok else ""
    return value or None


def _managed_git_hooks_path(ctx: Context) -> str:
    """The value :func:`install_global_git_hooks_path` sets/expects."""
    return str(ctx.repo_root / "githooks-global")


def capture_git_hooks_path_baseline(ctx: Context) -> None:
    """Capture the pre-existing global ``core.hooksPath``, immediately
    before :func:`install_global_git_hooks_path` runs -- capturing any later
    would record the origin repo's own already-set value as if it were the
    original, which would make uninstall "restore" that repo's own path
    instead of the true pre-install value. ``Baseline.add_layer``'s own is-unrecorded rule
    already makes this capture-once by construction: a second install run
    finds the key already recorded in layer 1 and skips it, the same way
    :func:`capture_service_baseline` relies on for services -- a scalar
    config value needs no extra guard beyond that.
    """
    if ctx.opts.dry_run or ctx.opts.profile == "work" or ctx.uninstall_baseline is None:
        return
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    layer = {
        uninstall_state.gitconfig_key(
            GLOBAL_GIT_HOOKS_PATH_KEY
        ): uninstall_state.build_gitconfig_record(_global_git_hooks_path())
    }
    ctx.uninstall_baseline.add_layer(stamp, layer)


def install_global_git_hooks_path(ctx: Context) -> None:
    """Point global ``core.hooksPath`` at ``githooks-global/``, so every repo
    without its own local override picks up the no-commit-on-main hook.

    Skipped entirely on a work-profile machine (spec constraint: this must
    not apply to every repo on a work machine). This repo's own
    local ``githooks/pre-commit`` hook is unaffected either way -- git's
    config precedence lets a repo-local ``core.hooksPath`` override the
    global value, so the local hook (which gets the same branch check added
    directly) keeps running regardless of whether this global install ran.
    """
    if ctx.opts.profile == "work":
        return
    target = _managed_git_hooks_path(ctx)
    if ctx.opts.dry_run:
        _preview(
            f"would set global git core.hooksPath to {target}", quiet=ctx.opts.quiet
        )
        return
    if _global_git_hooks_path() == target:
        return  # already set -- idempotent
    _header("==> Setting global git core.hooksPath...", quiet=ctx.opts.quiet)
    if not run_command(
        ["git", "config", "--global", GLOBAL_GIT_HOOKS_PATH_KEY, target]
    ).ok:
        ctx.reporter.skip("global git core.hooksPath", "git config --global failed")


def _current_user() -> str:
    """Return the invoking user's name, for loginctl."""
    return os.environ.get("USER") or os.environ.get("LOGNAME") or ""


# ── uninstall execution (extracted to uninstall_exec.py) ────────────────────

# The --uninstall execution machinery — baseline capture, preflight
# reporting, the confirmation contract, the per-category phases, the
# ledger retry loop, and state finalization — lives in uninstall_exec.py
# now. install.py keeps thin binding wrappers (exact pre-extraction
# signatures) so its CLI, tests, and external callers are unchanged.
# Dependencies are resolved at call time so test monkeypatching of
# install.run_command / have / _vscode_wsl_user_dir and later mutation
# of MANAGED_SERVICES keep working.


def _uninstall_deps() -> uninstall_exec.Deps:
    """Bundle install-provided dependencies for uninstall_exec, resolved live."""
    return uninstall_exec.Deps(
        run_command=run_command,
        have=have,
        link_applies=link_applies,
        expand_dest=expand_dest,
        capture_live_service=_capture_live_service,
        capture_package_snapshot=_capture_package_snapshot,
        current_user=_current_user,
        global_git_hooks_path=_global_git_hooks_path,
        header=_header,
        managed_git_hooks_path=_managed_git_hooks_path,
        vscode_wsl_user_dir=_vscode_wsl_user_dir,
        composed_instructions_path=link_inspect.composed_instructions_path,
        personal_instructions_path=link_inspect.personal_instructions_path,
        instructions_src_rel=link_inspect.PERSONAL_OVERLAY_SRC_REL,
        palette=PALETTE,
        managed_services=MANAGED_SERVICES,
        GLOBAL_GIT_HOOKS_PATH_KEY=GLOBAL_GIT_HOOKS_PATH_KEY,
    )


def capture_uninstall_baseline(
    ctx: Context,
    specs: Sequence[LinkSpec],
    extra_dests: Sequence[Path] = (),
    protected_dirs: Sequence[Path] = (),
) -> None:
    """Thin shim — implementation in uninstall_exec."""
    uninstall_exec.capture_uninstall_baseline(
        _uninstall_deps(), ctx, specs, extra_dests, protected_dirs
    )


def build_preflight_report(
    ctx: Context,
) -> dict[str, uninstall_state.Classification] | None:
    """Thin shim — implementation in uninstall_exec."""
    return uninstall_exec.build_preflight_report(_uninstall_deps(), ctx)


def build_package_preflight(
    ctx: Context,
) -> list[uninstall_state.PackageClassification] | None:
    """Thin shim — implementation in uninstall_exec."""
    return uninstall_exec.build_package_preflight(_uninstall_deps(), ctx)


def execute_service_phase(
    ctx: Context,
    baseline: uninstall_state.Baseline,
    ledger: uninstall_state.UninstallLedger,
) -> None:
    """Thin shim — implementation in uninstall_exec."""
    uninstall_exec.execute_service_phase(_uninstall_deps(), ctx, baseline, ledger)


def execute_gitconfig_phase(
    ctx: Context,
    baseline: uninstall_state.Baseline,
    ledger: uninstall_state.UninstallLedger,
) -> None:
    """Thin shim — implementation in uninstall_exec."""
    uninstall_exec.execute_gitconfig_phase(_uninstall_deps(), ctx, baseline, ledger)


def execute_file_symlink_phase(
    ctx: Context,
    baseline: uninstall_state.Baseline,
    report: dict[str, uninstall_state.Classification],
    ledger: uninstall_state.UninstallLedger,
) -> None:
    """Thin shim — implementation in uninstall_exec."""
    uninstall_exec.execute_file_symlink_phase(
        _uninstall_deps(), ctx, baseline, report, ledger
    )


def execute_directory_phase(
    ctx: Context,
    baseline: uninstall_state.Baseline,
    report: dict[str, uninstall_state.Classification],
    ledger: uninstall_state.UninstallLedger,
) -> None:
    """Thin shim — implementation in uninstall_exec."""
    uninstall_exec.execute_directory_phase(
        _uninstall_deps(), ctx, baseline, report, ledger
    )


def execute_runtime_phase(
    ctx: Context,
    report: dict[str, uninstall_state.Classification],
    ledger: uninstall_state.UninstallLedger,
) -> None:
    """Thin shim — implementation in uninstall_exec."""
    uninstall_exec.execute_runtime_phase(_uninstall_deps(), ctx, report, ledger)


def live_package_snapshots(
    baseline: uninstall_state.Baseline,
) -> dict[str, dict[str, str] | None]:
    """Thin shim — implementation in uninstall_exec."""
    return uninstall_exec.live_package_snapshots(_uninstall_deps(), baseline)


def execute_package_phase(
    ctx: Context,
    baseline: uninstall_state.Baseline,
    ledger: uninstall_state.UninstallLedger,
) -> bool:
    """Thin shim — implementation in uninstall_exec."""
    return uninstall_exec.execute_package_phase(
        _uninstall_deps(), ctx, baseline, ledger
    )


def execute_uninstall(
    ctx: Context,
    baseline: uninstall_state.Baseline,
    report: dict[str, uninstall_state.Classification],
) -> uninstall_state.UninstallLedger:
    """Thin shim — implementation in uninstall_exec."""
    return uninstall_exec.execute_uninstall(_uninstall_deps(), ctx, baseline, report)


def do_uninstall(ctx: Context) -> int:
    """Thin shim — implementation in uninstall_exec."""
    return uninstall_exec.do_uninstall(_uninstall_deps(), ctx)


def _uninstall_state_paths(state_dir: Path) -> list[Path]:
    """Thin shim — implementation in uninstall_exec."""
    return uninstall_exec._uninstall_state_paths(_uninstall_deps(), state_dir)


def _delete_uninstall_state(ctx: Context) -> None:
    """Thin shim — implementation in uninstall_exec."""
    uninstall_exec._delete_uninstall_state(_uninstall_deps(), ctx)


def _execute_remove_file(path: Path) -> str:
    """Thin shim — implementation in uninstall_exec."""
    return uninstall_exec._execute_remove_file(_uninstall_deps(), path)


def _vscode_guard_preflight_annotations(
    ctx: Context, report: dict[str, uninstall_state.Classification]
) -> dict[str, str]:
    """Thin shim — implementation in uninstall_exec."""
    return uninstall_exec._vscode_guard_preflight_annotations(
        _uninstall_deps(), ctx, report
    )


# ── profile marker ────────────────────────────────────────────────────────────


def write_profile_marker(ctx: Context) -> None:
    """Mark this machine as work-provisioned, so later plain runs are guarded.

    Recorded as a copied file so a rollback removes it, resetting the guard
    along with everything else that run put in place.
    """
    if ctx.opts.profile != "work" or ctx.profile_marker.is_file():
        return
    if ctx.opts.dry_run:
        _preview(
            f"would write profile marker: {ctx.profile_marker}", quiet=ctx.opts.quiet
        )
        return
    ctx.profile_marker.parent.mkdir(parents=True, exist_ok=True)
    ctx.profile_marker.write_text("work\n")
    ctx.manifest.record_copy(ctx.profile_marker)


def work_guard_blocks(ctx: Context) -> bool:
    """Return whether a plain personal run must be refused on this machine."""
    if ctx.opts.profile != "personal" or ctx.opts.force:
        return False
    try:
        return ctx.profile_marker.read_text().strip() == "work"
    except OSError:
        return False


# ── rollback ──────────────────────────────────────────────────────────────────


def do_rollback(ctx: Context) -> int:
    """Reverse every file mutation recorded across every past run.

    Walks the history newest-to-oldest so a path mutated by several runs
    ends up back at its oldest recorded state (the original pre-install
    file, not an intermediate one). Nothing here aborts: anything that
    doesn't match what was recorded is reported and the walk continues.

    Under ``--wipe``, backups are deleted instead of restored, and untracked
    state the installer creates but never records in the manifest (Neovim's
    XDG state dirs, every Linux systemd unit in ``MANAGED_SERVICES``) is
    swept too — even when no manifest exists at all, e.g. a second
    ``--wipe`` run after the first already consumed it.

    Mutually exclusive with ``--uninstall`` (exit 2 while one is live): that
    run's baseline and manifest are what this walk reverts and reads, so the
    lock is taken before the ``--wipe`` sweep and before the manifest read.
    A dry run mutates nothing and takes no lock.

    Returns:
        Exit status — 1 if any step was skipped, 2 if refused, else 0.
    """
    skips = Reporter()
    swept = False

    locked = False
    created = False
    stale = None
    lockable = not ctx.opts.dry_run

    try:
        if lockable:
            # Ownership is decided by an atomic mkdir rather than a pre-check,
            # so the directory is only ever removed by the run that created it.
            try:
                ctx.state_dir.mkdir(parents=True)
            except FileExistsError:
                pass
            else:
                created = True
        if lockable:
            locked, stale = uninstall_state.acquire_uninstall_lock(ctx.state_dir)
            if not locked:
                print(
                    PALETTE.error(
                        "another --uninstall or --rollback is already running — "
                        "refusing --rollback while it holds the lock"
                    ),
                    file=sys.stderr,
                )
                return 2

        if stale is not None:
            print(
                PALETTE.warn(
                    f"reclaimed a stale uninstall lock (was held by pid {stale.pid})"
                )
            )

        if ctx.opts.wipe:
            swept = _wipe_managed_services(ctx, skips) or swept
            swept = _wipe_neovim_dirs(ctx, skips) or swept

        manifest = ctx.manifest
        if not manifest.path.is_file():
            if swept:
                cli_common.qprint(
                    PALETTE.header(
                        "Wipe swept untracked state — no recorded history to reverse."
                    ),
                    quiet=ctx.opts.quiet,
                )
                return _report_skips_and_exit(skips)
            print(
                PALETTE.error(f"no manifest at {manifest.path} — nothing to roll back"),
                file=sys.stderr,
            )
            return 1

        entries = manifest.entries()
        run_count = sum(1 for entry in entries if entry.get("kind") == "run")
        verb = "Would roll back" if ctx.opts.dry_run else "Rolling back"
        header_msg = f"==> {verb} {run_count} recorded run(s) from {manifest.path}"
        if ctx.opts.wipe:
            header_msg += (
                " — wipe mode: original configs discarded, not restored; "
                "untracked Neovim/managed-service state swept"
            )
        _header(header_msg, quiet=ctx.opts.quiet)

        # Which backup paths this pass has already restored (or, under --wipe,
        # deleted). An older duplicate file-backed-up entry for the same path
        # (recorded across an earlier backup/rollback/reinstall cycle) is then
        # recognized as already handled rather than misreported as a missing
        # backup.
        restored: set[Path] = set()
        # Which dest paths a file-backed-up entry has already restored (non-wipe
        # path only), processed newest-to-oldest in this same pass. Lets a plain
        # file-copied entry for the same dest — e.g. the original bootstrap copy
        # that predates any --reseed of it — recognize its target was already
        # correctly restored by a later (already-processed) entry, instead of
        # unconditionally deleting it a second time.
        restored_dests: set[Path] = set()

        for entry in reversed(entries):
            match entry.get("kind"):
                case "symlink-created":
                    _rollback_symlink(ctx, entry, skips)
                case "file-copied":
                    _rollback_copy(ctx, entry, restored_dests)
                case "file-backed-up":
                    _rollback_backup(ctx, entry, skips, restored, restored_dests)
                case "package-installed":
                    cli_common.qprint(
                        f"  package left installed (profile-independent): "
                        f"{entry.get('name', '')}",
                        quiet=ctx.opts.quiet,
                    )
                case "run":
                    cli_common.qprint(
                        f"  (run was: {entry.get('timestamp', '')}, "
                        f"profile: {entry.get('profile', '')})",
                        quiet=ctx.opts.quiet,
                    )

        if ctx.opts.dry_run:
            if ctx.opts.wipe:
                excluded = {manifest.path, *_uninstall_state_paths(ctx.state_dir)}
                remaining = (
                    [p for p in ctx.state_dir.iterdir() if p not in excluded]
                    if ctx.state_dir.is_dir()
                    else []
                )
                if not remaining:
                    _preview(
                        f"would remove empty state directory {ctx.state_dir}",
                        quiet=ctx.opts.quiet,
                    )
            print(
                "Dry run complete — nothing was changed. "
                "Re-run without --dry-run to roll back for real."
            )
            return _report_skips_and_exit(skips)

        manifest.path.unlink(missing_ok=True)
        _delete_uninstall_state(ctx)
    finally:
        if locked:
            uninstall_state.release_uninstall_lock(ctx.state_dir)
        if created:
            with contextlib.suppress(OSError):
                ctx.state_dir.rmdir()

    if ctx.opts.wipe:
        # rmdir itself refuses a non-empty (or already removed) directory, so
        # this needs no emptiness pre-check — and a concurrent run taking the
        # lock again between our release and here must not raise.
        with contextlib.suppress(OSError):
            ctx.state_dir.rmdir()
    msg = (
        "Rollback complete — configuration wiped to a blank slate."
        if ctx.opts.wipe
        else "Rollback complete. Re-run ./install.sh with the intended profile."
    )
    print(PALETTE.header(msg))

    return _report_skips_and_exit(skips)


def _report_skips_and_exit(skips: Reporter) -> int:
    """Print the rollback skip tally, if any, and return the matching exit code."""
    if skips.skipped:
        print(
            PALETTE.warn(
                f"⚠ {len(skips.skipped)} rollback step(s) did not apply cleanly "
                "(see SKIPPED lines above)"
            )
        )
        return 1
    return 0


def _wipe_service(ctx: Context, skips: Reporter, service: ManagedService) -> bool:
    """Disable+stop one managed Linux systemd --user unit, under --wipe.

    Gated on live filesystem state, not manifest entries — simpler than
    scanning history, and it's what makes this work even when no manifest
    exists at all.

    Returns:
        Whether the unit symlink existed at the start — that's what
        "swept something" means here, true regardless of whether the probe
        or the disable call then succeed.
    """
    if not (ctx.opts.wipe and ctx.is_linux):
        return False
    unit_path = ctx.home / ".config" / "systemd" / "user" / service.unit
    if not unit_path.is_symlink():
        return False

    if (
        not have("systemctl")
        or not run_command(["systemctl", "--user", "show-environment"], capture=True).ok
    ):
        skips.note(
            f"{unit_path} exists but systemd --user is unavailable — "
            f"could not disable the {service.name} service"
        )
        return True

    if ctx.opts.dry_run:
        _preview(
            f"would disable+stop the {service.name} systemd user service (wipe)",
            quiet=ctx.opts.quiet,
        )
        return True

    if run_command(["systemctl", "--user", "disable", "--now", service.unit]).ok:
        cli_common.qprint(
            f"  disabled+stopped {service.name} systemd user service",
            quiet=ctx.opts.quiet,
        )
    else:
        skips.note(f"could not disable+stop the {service.name} systemd user service")
    return True


def _wipe_managed_services(ctx: Context, skips: Reporter) -> bool:
    """Disable+stop every managed Linux systemd --user unit, under --wipe."""
    swept = False
    for service in MANAGED_SERVICES:
        swept = _wipe_service(ctx, skips, service) or swept
    return swept


def _wipe_neovim_dirs(ctx: Context, skips: Reporter) -> bool:
    """Sweep Neovim's untracked XDG state directories, under --wipe.

    WARNING: these are Neovim's own data/state/cache dirs (where lazy.nvim
    installs plugins, shada, swap files live) — NOT the same thing as
    Neovim's *vendor* runtime tree (share/nvim/runtime: vim.uri, syntax.vim,
    spellfiles). A self-contained Neovim install must never place that tree
    inside ~/.local/share/nvim, since this function `shutil.rmtree`s that
    whole directory. This confusion caused a real incident: a Neovim binary
    installed with its runtime nested here got wiped, leaving a binary that
    couldn't resolve `require('vim.uri')`. A self-contained install goes in
    ~/.local/opt/neovim instead — outside this sweep's reach.

    Returns:
        Whether any of the three currently exist — "swept something" is
        based on pre-sweep state, not on whether removal (or its preview)
        then succeeds.
    """
    if not ctx.opts.wipe:
        return False
    dirs = (
        ctx.home / ".local" / "share" / "nvim",
        ctx.home / ".local" / "state" / "nvim",
        ctx.home / ".cache" / "nvim",
    )
    found = False
    for path in dirs:
        if not path.exists():
            continue
        found = True
        if ctx.opts.dry_run:
            _preview(f"would remove {path} (wipe)", quiet=ctx.opts.quiet)
            continue
        try:
            shutil.rmtree(path)
        except OSError as exc:
            skips.note(f"could not remove {path}: {exc}")
            continue
        cli_common.qprint(f"  removed {path}", quiet=ctx.opts.quiet)
    return found


def _rollback_symlink(ctx: Context, entry: dict[str, object], skips: Reporter) -> None:
    """Undo one ``symlink-created`` entry, unless something else claimed the path."""
    dest = Path(str(entry.get("dest", "")))
    recorded_src = str(entry.get("src", ""))
    if not dest.is_symlink():
        return
    current = os.readlink(dest)
    if recorded_src and current != recorded_src:
        skips.note(
            f"symlink {dest} now points to {current}, not {recorded_src} — "
            "something else has claimed this path, leaving it alone"
        )
        return
    if ctx.opts.dry_run:
        _preview(f"would remove symlink {dest}", quiet=ctx.opts.quiet)
        return
    try:
        dest.unlink()
    except OSError as exc:
        skips.note(f"could not remove symlink {dest}: {exc}")
        return
    cli_common.qprint(f"  removed symlink {dest}", quiet=ctx.opts.quiet)


def _rollback_copy(
    ctx: Context, entry: dict[str, object], restored_dests: set[Path]
) -> None:
    """Undo one ``file-copied`` entry.

    Skipped when ``dest`` is in ``restored_dests``: a newer (already
    processed, since this walk runs newest-to-oldest) ``file-backed-up``
    entry for the same path already correctly restored it this pass, so
    unlinking here would delete that restored original rather than an
    installer-managed copy — see ``do_rollback``'s comment on
    ``restored_dests``.
    """
    dest = Path(str(entry.get("dest", "")))
    if dest in restored_dests:
        cli_common.qprint(
            f"  {dest} left in place (already restored by a later entry)",
            quiet=ctx.opts.quiet,
        )
        return
    if not dest.is_file():
        return
    if ctx.opts.dry_run:
        _preview(f"would remove {dest}", quiet=ctx.opts.quiet)
        return
    dest.unlink()
    cli_common.qprint(f"  removed {dest}", quiet=ctx.opts.quiet)


def _rollback_backup(
    ctx: Context,
    entry: dict[str, object],
    skips: Reporter,
    restored: set[Path],
    restored_dests: set[Path],
) -> None:
    """Restore one ``file-backed-up`` entry from its ``.bak`` path.

    Under --wipe, the backup is deleted instead of restored — the original
    pre-install file is discarded, not brought back.
    """
    dest = Path(str(entry.get("dest", "")))
    backup = Path(str(entry.get("backup", "")))
    if backup.exists():
        if ctx.opts.dry_run:
            if ctx.opts.wipe:
                _preview(
                    f"would delete backup {backup} (wipe — {dest} will not be restored)",
                    quiet=ctx.opts.quiet,
                )
            else:
                _preview(f"would restore {dest} from {backup}", quiet=ctx.opts.quiet)
            return
        if ctx.opts.wipe:
            try:
                backup.unlink()
            except OSError as exc:
                skips.note(f"could not delete backup {backup}: {exc}")
                return
            cli_common.qprint(
                f"  deleted backup {backup} — original {dest} not restored (wipe)",
                quiet=ctx.opts.quiet,
            )
            restored.add(backup)
            return
        try:
            shutil.move(str(backup), str(dest))
        except (OSError, shutil.Error) as exc:
            skips.note(f"could not restore {dest} from {backup}: {exc}")
            return
        cli_common.qprint(f"  restored {dest} from {backup}", quiet=ctx.opts.quiet)
        restored.add(backup)
        restored_dests.add(dest)
        return
    if backup not in restored:
        wording = (
            "already wiped, or removed outside install.sh"
            if ctx.opts.wipe
            else "already restored, or removed outside install.sh"
        )
        skips.note(f"backup {backup} for {dest} not found — {wording}")


# ── summary ───────────────────────────────────────────────────────────────────


def print_summary(
    ctx: Context,
    settings: tuple[str, str],
    opencode: tuple[str, str],
    vscode: Sequence[tuple[str, tuple[str, str]]] = (),
    pi_settings: tuple[str, str] = ("", ""),
    agy_hooks: tuple[str, str] = ("", ""),
) -> None:
    """Print the loud end-of-run summary: skips, drift, and next steps."""
    dry = ctx.opts.dry_run
    print()
    label = "Dry run summary" if dry else "Install summary"
    print(PALETTE.header(f"════════ {label} — profile: {ctx.opts.profile} ════════"))

    if ctx.reporter.skipped:
        print(PALETTE.warn(f"⚠ {len(ctx.reporter.skipped)} step(s) DID NOT run:"))
        for item in ctx.reporter.skipped:
            print(PALETTE.error(f"  ✗ {item}"))
    elif dry:
        print(PALETTE.ok("✓ all steps previewed cleanly (no real detection failures)"))
    else:
        print(PALETTE.ok("✓ all steps completed"))

    for path, (seed_name, drift) in (
        ("~/.claude/settings.json", settings),
        ("~/.config/opencode/opencode.jsonc", opencode),
        ("~/.pi/agent/settings.json", pi_settings),
        ("~/.gemini/config/hooks.json", agy_hooks),
        *vscode,
    ):
        if drift:
            print(PALETTE.warn(f"⚠ {path} drifted from {seed_name}: {drift}"))
            if ctx.opts.adopt:
                print(
                    "  (adoption was not completed — resolve the reported block, "
                    "then rerun --adopt)"
                )
            else:
                print(
                    "  (copy-once by design — re-run with --reseed to overwrite, "
                    "or port changes manually)"
                )

    if dry:
        print("  dry run — nothing was changed; re-run without --dry-run to apply")
    else:
        print(
            f"  rollback available: ./install.sh --rollback "
            f"(history: {ctx.manifest.path})"
        )
        if ctx.opts.adopt:
            print(
                "  adopted repo seeds are unstaged changes — commit them before rerunning"
            )

    if dry:
        return

    dirs = ", ".join(f"{name}/" for name in harness_spec.HARNESSES)
    selected = ", ".join(
        harness_spec.HARNESSES[h].display_name for h in ctx.opts.harnesses
    )
    print(
        f"Harness files selected this run: {selected} — the repo's per-harness "
        f"directories ({dirs}) are shared source for all "
        f"{len(harness_spec.HARNESSES)}, not a report of what is set up in your home"
    )

    print()
    print("Manual steps:")
    if ctx.is_mac:
        print("  - Log out and back in for Caps Lock → Escape to take effect")
        print("  - Open Karabiner-Elements → grant Input Monitoring + Accessibility")
        print("  - Open Rectangle → grant Accessibility permission")
    # No claude-login line here: watchcommit — the consumer that line was
    # written for — is origin-repo-only (empty MANAGED_SERVICES above, and
    # this repo carries no watchcommit loader at all), so agent-toolkit's
    # install has nothing that auto-consumes claude credentials. Any other
    # repo whose install needs a login step prints its own manual step.
    if ctx.opts.profile == "work":
        print("  - ~/.secrets is sourced if present — for work-issued tokens only;")
        print("    do NOT put a personal ANTHROPIC_API_KEY on this machine")
    print("  - Add this line to ~/.zshrc or ~/.bashrc if it is not there yet:")
    print(f"      {setup_check.SHELL_LINE}")
    print("  - Open a new terminal and check that the install works:")
    print("      python3 ~/.agent-toolkit/scripts/setup_check.py")


# ── links.toml audit ──────────────────────────────────────────────────────────

# The inspection/classification logic itself — bucket constants, path
# classifiers, orphan detection, drift finding — lives in
# agent-scripts/link_inspect.py now; this module re-exports every moved name
# (see the import block at the top) and keeps only the Context-coupled
# adapters, the repair/deletion execution (_cleanup_orphaned_links), and the
# do_check_links entrypoint.


def _check_applicable_links(
    ctx: Context,
    links: Sequence[tuple[Path, Path, str, bool]],
    *,
    report_uninstalled: bool = False,
    specs: Sequence[LinkSpec] | None = None,
    force_uninstalled: bool = False,
) -> tuple[dict[str, list[str]], dict[Path, int]]:
    """Adapter for link_inspect.check_applicable_links; see it for detail."""
    typed, foreign = link_inspect.check_applicable_links(
        links,
        repo_root=ctx.repo_root,
        manifest_entries=ctx.manifest.entries(),
        report_uninstalled=report_uninstalled,
        home=ctx.home,
        specs=specs,
        force_uninstalled=force_uninstalled,
    )
    return link_inspect.render_findings(
        typed, ctx.display, repo_root=ctx.repo_root
    ), foreign


def _find_orphaned_links(
    ctx: Context, links: Sequence[tuple[Path, Path, str, bool]]
) -> list[Path]:
    """Adapter for link_inspect.find_orphaned_links; see it for detail."""
    return link_inspect.find_orphaned_links(
        links,
        manifest_entries=ctx.manifest.entries(),
        home=ctx.home,
        repo_root=ctx.repo_root,
    )


def _check_orphaned_links(
    ctx: Context,
    links: Sequence[tuple[Path, Path, str, bool]],
    findings: dict[str, list[str]],
) -> None:
    """Add manifest-recorded symlinks that links.toml no longer produces."""
    typed = link_inspect.check_orphaned_links(
        links, manifest_entries=ctx.manifest.entries(), home=ctx.home
    )
    for kind, lines in link_inspect.render_findings(typed, ctx.display).items():
        findings[kind].extend(lines)


def _live_backup_paths(ctx: Context) -> set[Path]:
    """Adapter for link_inspect.live_backup_paths; see it for detail."""
    return link_inspect.live_backup_paths(ctx.manifest.entries())


def _dir_applies(
    dir_spec: ManagedDirSpec, specs: Sequence[LinkSpec], ctx: Context
) -> bool:
    """Return whether a declared directory is in scope for this run.

    A declared directory inherits its harness, platform, WSL, and profile
    scoping from the ``[[link]]`` rows whose destinations fall inside it,
    rather than carrying gating fields of its own. Reusing
    :func:`link_applies` picks up all four for free. A directory no row targets
    is audited unconditionally, since there is no evidence to gate on.
    """
    directory = expand_dest(dir_spec.dest, ctx.home)
    related = [
        spec
        for spec in specs
        if expand_dest(spec.dest, ctx.home).is_relative_to(directory)
    ]
    if not related:
        return True
    return any(link_applies(spec, ctx) for spec in related)


def _check_unmanaged_files(
    ctx: Context,
    specs: Sequence[LinkSpec],
    links: Sequence[tuple[Path, Path, str, bool]],
    managed_dirs: Sequence[ManagedDirSpec],
    findings: dict[str, list[str]],
) -> int:
    """Adapter for link_inspect.check_unmanaged_files; see it for detail."""
    typed, audited = link_inspect.check_unmanaged_files(
        managed_dirs,
        links,
        home=ctx.home,
        dir_applies=lambda dir_spec: _dir_applies(dir_spec, specs, ctx),
        manifest_entries=ctx.manifest.entries(),
    )
    for kind, lines in link_inspect.render_findings(typed, ctx.display).items():
        findings[kind].extend(lines)
    return audited


def _cleanup_orphaned_links(
    ctx: Context,
    links: Sequence[tuple[Path, Path, str, bool]],
    *,
    preserve: set[Path] | None = None,
) -> None:
    """Remove every orphaned symlink this run finds, plus its manifest entry.

    Runs on every plain install, not just ``--check-links``. Scoped
    strictly to the ORPHANED bucket — a broken-source, wrong-target, or
    not-a-symlink destination indicates something actually inconsistent,
    not "nothing wants this anymore," and stays human-reviewed via
    ``--check-links``. Removing an orphaned symlink only deletes the
    pointer, never real content, so this is safe to do without asking.
    """
    orphans = _find_orphaned_links(ctx, links)
    if preserve:
        orphans = [dest for dest in orphans if dest not in preserve]
    if not orphans:
        return

    if ctx.opts.dry_run:
        for dest in orphans:
            _preview(
                f"would remove orphaned symlink: {ctx.display(dest)}",
                quiet=ctx.opts.quiet,
            )
        return

    # Re-check ownership immediately before each unlink: another installer
    # may have repointed the destination since detection. A race in the
    # instant between this check and the unlink remains; it predates the
    # moved-checkout rule and is accepted.
    recorded_srcs: dict[Path, list[str]] = {}
    for e in ctx.manifest.entries():
        if e.get("kind") == "symlink-created":
            recorded_srcs.setdefault(Path(str(e.get("dest", ""))), []).append(
                str(e.get("src", ""))
            )
    known = {dest for _src, dest, _rel, _app in links}
    filesystem_orphans = set(link_inspect.dead_links_into(ctx.repo_root, known))
    removed: list[Path] = []
    for dest in orphans:
        recorded = any(
            link_inspect.is_orphan_owned(dest, s) for s in recorded_srcs.get(dest, [])
        )
        if not recorded and dest not in filesystem_orphans:
            continue
        try:
            dest.unlink()
        except OSError:
            continue
        removed.append(dest)
        cli_common.qprint(
            PALETTE.ok(f"  removed orphaned symlink: {ctx.display(dest)}"),
            quiet=ctx.opts.quiet,
        )
        with contextlib.suppress(OSError):
            dest.parent.rmdir()

    if removed:
        try:
            ctx.manifest.remove_symlink_entries(set(removed))
        except OSError:
            ctx.reporter.skip(
                "orphan cleanup manifest update",
                "could not rewrite the history file — the symlinks were "
                "still removed, but a future --rollback may reference them",
            )


def do_check_links(ctx: Context) -> int:
    """Audit the live symlinks against ``links.toml`` and report, changing nothing.

    Fills the gap between the two existing consistency checks: ``--rollback``
    only inspects what the history recorded and only asks whether the target
    string still matches, while ``--uninstall`` compares against an install-time
    baseline. Neither notices that a link's repo-side source was deleted or
    renamed, and a plain re-run does neither — ``symlink`` never checks
    ``src.exists()`` before creating the link, and stops visiting a
    destination the moment its links.toml entry goes away (orphan cleanup
    now removes dead ones).

    Links pointing at the same file in a *different* checkout of this repo
    are reported as an informational note rather than as findings, and do
    not affect the exit code: this repo mandates worktree-first
    development, so auditing from a worktree while the machine is wired to
    the main checkout is routine, and burying the real findings under one
    line per entry would make the tool useless exactly when it is most
    likely to be reached for.

    ``unmanaged`` additionally audits every directory ``links.toml`` declares
    exclusive through a ``[[managed_dir]]`` row, reporting any file there that
    no link produces. Those rows carry no gating fields of their own: each
    directory inherits its scope from the ``[[link]]`` rows inside it, so
    widening ``--harness`` only ever brings more directories into scope and
    never reclassifies a file within one. The older justification for that not
    producing false positives — that every bucket requires a destination
    already on disk — stopped being true when this bucket arrived, since it
    reads directory contents instead.

    Returns:
        Exit status — 0 if every bucket is empty, 1 if anything was found.
    """
    # With no --harness, audit every harness's entries. Widening cannot
    # invent findings: each bucket below requires a destination that already
    # exists on disk, which an unprovisioned harness's entry never has.
    if not ctx.opts.harnesses:
        ctx = replace(ctx, opts=replace(ctx.opts, harnesses=VALID_HARNESSES))

    specs = load_links(ctx.repo_root / "links.toml")
    managed_dirs = load_managed_dirs(ctx.repo_root / "links.toml")
    # The audit computation itself lives in link_inspect, shared with the
    # drift hook; only the printing below stays here.
    result = link_inspect.collect_link_findings(
        repo_root=ctx.repo_root,
        home=ctx.home,
        harnesses=ctx.opts.harnesses,
        is_mac=ctx.is_mac,
        is_linux=ctx.is_linux,
        is_wsl=ctx.is_wsl,
        profile=ctx.opts.profile,
        manifest_file=ctx.manifest.path,
        report_uninstalled=ctx.opts.report_uninstalled,
        force_uninstalled=ctx.opts.force_uninstalled,
        specs=specs,
        managed_dirs=managed_dirs,
    )
    findings = link_inspect.render_findings(
        result.findings, ctx.display, repo_root=ctx.repo_root
    )
    foreign, dirs_audited = result.foreign, result.dirs_audited

    _header("==> links.toml audit (read-only)", quiet=ctx.opts.quiet)
    for root, count in sorted(foreign.items()):
        print(
            PALETTE.dim(
                f"  note: {count} link(s) point into {root} rather than this "
                f"checkout ({ctx.repo_root}) — you are running from a worktree, "
                "so those entries were not audited. Re-run --check-links from "
                "that checkout to include them."
            )
        )

    total = sum(len(lines) for lines in findings.values())
    if not total:
        audited = len(specs) - sum(foreign.values())
        print(
            PALETTE.ok(
                f"  {audited} of {len(specs)} entries checked — every applicable "
                "link is present, correct, and backed by a file that exists."
            )
        )
        if dirs_audited:
            noun = "directory" if dirs_audited == 1 else "directories"
            print(
                PALETTE.ok(
                    f"  {dirs_audited} declared exclusive {noun} checked — "
                    "nothing foreign in any of them."
                )
            )
        return 0

    for bucket in CHECK_BUCKETS:
        lines = findings[bucket]
        if not lines:
            continue
        print(PALETTE.header(f"  {bucket} ({len(lines)}):"))
        for line in sorted(lines):
            print(PALETTE.warn(f"    {line}"))

    print(PALETTE.warn(f"⚠ {total} link problem(s) found — nothing was changed."))
    return 1


# ── rename-transition data upgrade ────────────────────────────────────────────
# rename-transition: remove after the clean-break renames

# Link problems that mean live code may not be this checkout's code: a link
# into another (possibly stale) checkout path, one whose source is gone, or a
# real file (an old copy) sitting where a link belongs.
_TRANSFORM_BLOCKING_BUCKETS = frozenset(
    {
        link_inspect.CHECK_BUCKET_WRONG_TARGET,
        link_inspect.CHECK_BUCKET_BROKEN_SOURCE,
        link_inspect.CHECK_BUCKET_NOT_A_SYMLINK,
    }
)


def _transform_link_blockers(ctx: Context) -> list[str]:
    """Reasons it is unsafe to upgrade store data now; empty when it is safe.

    Covers the audit's blocking findings and also its ``foreign`` links (into
    another checkout of this repo), which ``--check-links`` treats as a note:
    right after a relink every link should point at this checkout, so one
    that does not is code this install failed to place.
    """
    result = link_inspect.collect_link_findings(
        repo_root=ctx.repo_root,
        home=ctx.home,
        harnesses=ctx.opts.harnesses,
        is_mac=ctx.is_mac,
        is_linux=ctx.is_linux,
        is_wsl=ctx.is_wsl,
        profile=ctx.opts.profile,
        manifest_file=ctx.manifest.path,
        report_uninstalled=False,
    )
    reasons = [
        f"{f.kind}: {ctx.display(f.path)}"
        for f in result.findings
        if f.kind in _TRANSFORM_BLOCKING_BUCKETS
    ]
    reasons += [
        f"{count} link(s) still point into another checkout ({root})"
        for root, count in sorted(result.foreign.items())
    ]
    return reasons


def run_data_transforms(ctx: Context) -> None:
    """Upgrade persisted store data for a clean-break rename release.

    Runs after linking and only when the link audit is clean: installed
    scripts are symlinks into the checkout, so the code already switched at
    ``git pull``, and the real stale-code risk is a link into an old checkout
    path or a dangling one. New readers accept both the old and the new
    version for the transition release, so a skipped or failed content
    upgrade leaves a working machine; a skipped store-directory move leaves
    that store's CLI refusing until a re-run of install.sh moves it.
    Re-running install.sh finishes either. Store rewrites and moves are not
    recorded in the install history and ``--rollback`` does not undo them
    (roll forward instead). With no pending move or transform this prints
    nothing and changes nothing.
    """
    import rename_transition

    try:
        if ctx.opts.dry_run:
            for line in rename_transition.run_transforms(ctx.home, dry_run=True):
                print(PALETTE.dim(f"  [dry-run] {line}"))
            return
        if not rename_transition.pending_transforms(ctx.home):
            return
        blockers = _transform_link_blockers(ctx)
        if blockers:
            ctx.reporter.skip(
                "data upgrade",
                f"{len(blockers)} link problem(s) ({'; '.join(blockers)}) — fix "
                "them (install.sh --check-links shows details) and re-run "
                "install.sh",
            )
            return
        applied = rename_transition.run_transforms(ctx.home, dry_run=False)
    except rename_transition.TransformError as exc:
        ctx.reporter.skip(
            "data upgrade",
            f"{exc} — files already upgraded stay upgraded; fix it and re-run "
            "install.sh",
        )
        return
    if not applied:  # another installer finished the work first
        return
    _header("==> Upgrading stored data", quiet=ctx.opts.quiet)
    for line in applied:
        print(PALETTE.ok(f"  {line}"))
    print(
        PALETTE.warn(
            "  restart any open agent sessions so they stop running the old code"
        )
    )


# ── entry point ───────────────────────────────────────────────────────────────


def _root_alias_plan(ctx: Context) -> tuple[Path, Path] | None:
    """Return ``(target, alias)`` when the override relocates the toolkit.

    Resolve the configured path's ancestors but not its terminal entry, so an
    existing alias at the default path is not mistaken for an override, while
    an already-correct alias still takes the override path (baseline capture,
    mkdir, no-op placement).
    """
    configured = agent_toolkit_paths.toolkit_root(ctx.home)
    configured = Path(os.path.realpath(configured.parent)) / configured.name
    alias = Path(os.path.realpath(ctx.home)) / ".agent-toolkit"
    if configured == alias:
        return None
    return Path(os.path.realpath(configured)), alias


def _root_alias_conflict(ctx: Context, target: Path, alias: Path) -> str | None:
    """Why the root alias cannot be placed, or ``None`` when it can."""
    # Validate the target and its relation to the *lexical* alias before
    # accepting an already-correct link, or a link pointing at the home / a
    # nested path would bypass every refusal.
    if target.exists() and not target.is_dir():
        return "the override target already exists and is not a directory"
    if target.is_relative_to(alias) or alias.is_relative_to(target):
        return "the override must neither sit inside nor contain ~/.agent-toolkit"
    if alias.is_symlink():
        if Path(os.path.realpath(alias)) == target:
            return None
        return "~/.agent-toolkit is a symlink to a different location"
    if alias.exists():
        return "~/.agent-toolkit is occupied by a real directory or file"
    return None


def run_install(ctx: Context, specs: Sequence[LinkSpec]) -> int:
    """Run every install step in order and return the process exit status.

    Refuses to start — before anything is mutated — if two distinct
    sources would claim the same destination (design point 3 of the
    Fidelity local-skill-fork plan): a structural inconsistency in
    links.toml itself, not a step that failed at runtime, so this is the
    one place install.py's "nothing aborts the run" rule doesn't apply —
    it never entered the run to begin with, same as a malformed
    links.toml already refuses in ``main`` before reaching here.

    A relocated toolkit has a second refusal path: when ``~/.agent-toolkit``
    is occupied by a different tree, this returns 2 before any baseline,
    history or filesystem change. Placement failures also return 2, after
    baseline capture but before any dependent write. The alias is placed
    after baseline capture so uninstall records and removes it rather than
    treating it as unchanged.
    """
    try:
        alias_plan = _root_alias_plan(ctx)
    except agent_toolkit_paths.LayoutError as exc:
        print(PALETTE.error(f"  {exc}"), file=sys.stderr)
        return 2
    if alias_plan is not None:
        target, alias = alias_plan
        conflict = _root_alias_conflict(ctx, target, alias)
        if conflict is not None:
            print(
                PALETTE.error(
                    f"  {conflict}; move the existing tree manually: "
                    f"mv {ctx.display(alias)} {ctx.display(target)} then re-run install"
                ),
                file=sys.stderr,
            )
            return 2

    links = gather_links(ctx, specs)
    collision = _find_link_collision(links)
    if collision is not None:
        dest, first, second = collision
        print(
            PALETTE.error(
                f"{ctx.display(dest)} would be linked by both {first!r} and "
                f"{second!r} — rename one of them and re-run"
            ),
            file=sys.stderr,
        )
        return 2

    capture_uninstall_baseline(
        ctx,
        specs,
        extra_dests=() if alias_plan is None else (alias_plan[1],),
        protected_dirs=() if alias_plan is None else (alias_plan[0],),
    )
    ctx.manifest.init_run(ctx.opts.profile, quiet=ctx.opts.quiet)
    if ctx.opts.dry_run:
        _header(
            f"==> DRY RUN — no changes will be made. Profile: {ctx.opts.profile}",
            quiet=ctx.opts.quiet,
        )
    else:
        _header(
            f"==> Installing with profile: {ctx.opts.profile}", quiet=ctx.opts.quiet
        )

    if alias_plan is not None:
        target, alias = alias_plan
        if not ctx.opts.dry_run:
            try:
                target.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                print(
                    PALETTE.error(f"  could not create override target: {exc}"),
                    file=sys.stderr,
                )
                return 2
        already_linked = alias.is_symlink() and Path(os.path.realpath(alias)) == target
        if not already_linked and not symlink(ctx, target, alias):
            print(
                PALETTE.error(f"  could not link {ctx.display(alias)}"),
                file=sys.stderr,
            )
            return 2

    if compose_personal_instructions(ctx, links):
        install_symlinks(ctx, links)
        preserve: set[Path] | None = None
    else:
        rel = link_inspect.PERSONAL_OVERLAY_SRC_REL
        install_symlinks(ctx, [link for link in links if link[2] != rel])
        preserve = {
            dest for _src, dest, row_rel, _applicable in links if row_rel == rel
        }
        composed = link_inspect.composed_instructions_path(ctx.home)
        core = ctx.repo_root / rel
    migrate_herdr_hook_ownership(ctx)
    try:
        if preserve is not None:
            for entry in ctx.manifest.entries():
                if entry.get("kind") != "symlink-created":
                    continue
                recorded_dest = entry.get("dest")
                recorded_src = entry.get("src")
                if recorded_dest is not None and recorded_src in (
                    str(composed),
                    str(core),
                ):
                    preserve.add(Path(str(recorded_dest)))
        _cleanup_orphaned_links(ctx, links, preserve=preserve)
    except (OSError, UnicodeDecodeError) as exc:
        ctx.reporter.skip(
            "orphan cleanup",
            f"could not read the history manifest: {exc}",
        )
    run_data_transforms(ctx)
    sync_codex_skills(ctx)
    sync_codex_rules(ctx)
    opencode_drift = seed_opencode_config(ctx)
    merge_opencode_cli_config(ctx)
    settings_drift = seed_claude_settings(ctx)
    agy_hooks_drift = seed_agy_hooks(ctx)
    pi_settings_drift = seed_pi_settings(ctx)

    capture_service_baseline(ctx)
    enable_managed_services(ctx)
    capture_git_hooks_path_baseline(ctx)
    install_global_git_hooks_path(ctx)

    write_profile_marker(ctx)

    if ctx.uninstall_baseline is not None:
        uninstall_state.save_baseline(ctx.state_dir, ctx.uninstall_baseline)

    print_summary(
        ctx,
        settings_drift,
        opencode_drift,
        (),
        pi_settings_drift,
        agy_hooks_drift,
    )
    return 1 if ctx.reporter.skipped else 0


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments, then roll back, uninstall, audit links, or install.

    Returns:
        Process exit status: 0 clean, 1 something was skipped (or, under
        ``--check-links``, something was found), 2 refused (bad arguments,
        an unreadable links.toml, or the work-profile guard).
    """
    # Canonical Palette lives in cli_common (shared with settings_seed);
    # mutate its state rather than rebinding the name so every importer
    # observes the same color state.
    cli_common.PALETTE.enabled = color_enabled(sys.stdout)

    opts = parse_args(sys.argv[1:] if argv is None else argv)

    # rename-transition: remove after the clean-break renames
    if opts.report_legacy_env:
        import rename_transition

        return rename_transition.report_main(session=False)

    ctx = build_context(opts)

    if opts.rollback:
        return do_rollback(ctx)

    if opts.uninstall:
        return do_uninstall(ctx)

    if opts.check_links:
        try:
            return do_check_links(ctx)
        except (ValueError, TypeError) as exc:
            print(
                PALETTE.error(f"could not read the symlink table: {exc}"),
                file=sys.stderr,
            )
            return 2

    if work_guard_blocks(ctx):
        print(
            PALETTE.error(
                f"This machine is provisioned as WORK (marker: {ctx.profile_marker})."
            ),
            file=sys.stderr,
        )
        print(
            PALETTE.error(
                "Pass --profile=work, or --force to provision as personal anyway."
            ),
            file=sys.stderr,
        )
        return 2

    resolved_opts, harness_errors, harness_notes = resolve_harness_binaries(ctx.opts)
    for note in harness_notes:
        cli_common.qprint(
            PALETTE.warn(f"⚠ {note}"), quiet=ctx.opts.quiet, file=sys.stderr
        )
    if harness_errors:
        for err in harness_errors:
            print(PALETTE.error(f"✗ {err}"), file=sys.stderr)
        print(
            PALETTE.error(
                "\nNothing was configured. Re-run after installing, or pass --force-harness to configure anyway."
            ),
            file=sys.stderr,
        )
        return 2
    ctx = replace(ctx, opts=resolved_opts)

    try:
        specs = load_links(ctx.repo_root / "links.toml")
    except (ValueError, TypeError) as exc:
        print(
            PALETTE.error(f"could not read the symlink table: {exc}"), file=sys.stderr
        )
        return 2

    return run_install(ctx, specs)


if __name__ == "__main__":
    raise SystemExit(main())
