"""Shared CLI helpers used across agent-toolkit scripts.

Environment
  AGENT_TOOLKIT_TIMING=1 enables timing_span records under
  $XDG_STATE_HOME/agent-toolkit/timing.jsonl (default ~/.local/state).
  No prompts or argv are recorded. Logging failure never changes exit behavior.

Flags
  --quiet, -q    suppress non-essential stdout output
  --verbose, -v  emit extra diagnostic messages to stderr
"""

import argparse
import difflib
import json
import logging
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TextIO

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "infrastructure"

_SUPPRESSED_LEVEL = logging.CRITICAL + 1
_MODULE_LOGGER_NAME = "cli_common"


class ModelCatalogueError(ValueError):
    """A model catalogue could not be read or did not have an expected shape."""

    def __init__(self, message: str, *, code: str = "model_catalogue_error") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ModelCatalogue:
    """A fail-loud model catalogue with optional per-model thinking levels."""

    entries: frozenset[str]
    thinking_levels: dict[str, frozenset[str]]


def parse_agy_model_catalogue(
    output: str,
) -> ModelCatalogue:
    """Parse agy's ``id<TAB>Display Name`` model listing."""
    entries: set[str] = set()
    for line in output.splitlines():
        model_id, sep, display = line.partition("\t")
        if not sep or not model_id.strip() or not display.strip():
            continue
        entries.add(model_id.strip())
        entries.add(display.strip())
    if not entries:
        raise ModelCatalogueError(
            "agy model listing did not match the `id<TAB>display name` shape",
            code="model_catalogue_unrecognised",
        )
    return ModelCatalogue(entries=frozenset(entries), thinking_levels={})


def load_agy_model_catalogue(
    *,
    run_command: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    timeout: int = 60,
) -> ModelCatalogue:
    """Read agy's model catalogue, raising instead of silently passing."""
    runner = run_command if run_command is not None else subprocess.run
    try:
        result = runner(
            ["agy", "models"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ModelCatalogueError(
            f"could not read agy model catalogue: {exc}",
            code="model_catalogue_unreadable",
        ) from exc
    if result.returncode != 0:
        raise ModelCatalogueError(
            f"agy model catalogue exited {result.returncode}",
            code="model_catalogue_unreadable",
        )
    output = result.stdout or ""
    if not output.strip():
        raise ModelCatalogueError(
            "agy model catalogue printed nothing",
            code="model_catalogue_unrecognised",
        )
    return parse_agy_model_catalogue(output)


def load_pi_model_catalogue(
    *,
    home: Path | None = None,
    provider: str | None = None,
) -> ModelCatalogue:
    """Read pi's structured models-store.json for one or all providers."""
    path = (home or Path.home()) / ".pi" / "agent" / "models-store.json"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ModelCatalogueError(
            f"pi model catalogue is missing: {path}",
            code="model_catalogue_missing",
        ) from exc
    except OSError as exc:
        raise ModelCatalogueError(
            f"could not read pi model catalogue {path}: {exc}",
            code="model_catalogue_unreadable",
        ) from exc
    try:
        registry = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ModelCatalogueError(
            f"pi model catalogue is invalid JSON: {path}: {exc}",
            code="model_catalogue_unrecognised",
        ) from exc
    if not isinstance(registry, dict):
        raise ModelCatalogueError(
            f"pi model catalogue has unrecognised shape: {path}",
            code="model_catalogue_unrecognised",
        )
    provider_items: list[tuple[str, dict[str, object]]] = []
    if provider is not None:
        provider_data = registry.get(provider)
        if not isinstance(provider_data, dict):
            raise ModelCatalogueError(
                f"pi model catalogue has no provider entry for {provider!r}: {path}",
                code="model_catalogue_unrecognised",
            )
        provider_items.append((provider, provider_data))
    else:
        for provider_name, provider_data in registry.items():
            if not isinstance(provider_name, str) or not isinstance(
                provider_data, dict
            ):
                raise ModelCatalogueError(
                    f"pi model catalogue has unrecognised provider shape: {path}",
                    code="model_catalogue_unrecognised",
                )
            provider_items.append((provider_name, provider_data))

    entries: set[str] = set()
    thinking_levels: dict[str, frozenset[str]] = {}
    for provider_name, provider_data in provider_items:
        models = provider_data.get("models")
        if not isinstance(models, list):
            raise ModelCatalogueError(
                f"pi model catalogue has unrecognised {provider_name!r}.models shape: {path}",
                code="model_catalogue_unrecognised",
            )
        for model in models:
            if not isinstance(model, dict):
                raise ModelCatalogueError(
                    f"pi model catalogue contains a non-object entry in provider {provider_name!r}",
                    code="model_catalogue_unrecognised",
                )
            model_type = model.get("type")
            if model_type is not None and model_type != "chat":
                continue
            model_id = model.get("id")
            if not isinstance(model_id, str) or not model_id.strip():
                raise ModelCatalogueError(
                    f"pi chat model entry in provider {provider_name!r} has no string id",
                    code="model_catalogue_unrecognised",
                )
            model_id = model_id.strip()
            model_provider = model.get("provider")
            if not isinstance(model_provider, str) or model_provider != provider_name:
                raise ModelCatalogueError(
                    f"pi chat model {model_id!r} has invalid provider {model_provider!r}",
                    code="model_catalogue_unrecognised",
                )
            entries.update({model_id, f"{provider_name}/{model_id}"})
            if "thinkingLevelMap" in model:
                level_map = model["thinkingLevelMap"]
                if not isinstance(level_map, dict):
                    raise ModelCatalogueError(
                        f"pi model {model_id!r} has malformed thinkingLevelMap",
                        code="model_catalogue_unrecognised",
                    )
                fixed_levels = (
                    "off",
                    "minimal",
                    "low",
                    "medium",
                    "high",
                    "xhigh",
                    "max",
                )
                unknown = set(level_map) - set(fixed_levels)
                if unknown:
                    raise ModelCatalogueError(
                        f"pi model {model_id!r} has unknown thinking levels: {sorted(unknown)!r}",
                        code="model_catalogue_unrecognised",
                    )
                offered_levels: set[str] = set()
                for level in fixed_levels:
                    if level not in level_map:
                        if level in ("xhigh", "max"):
                            continue
                        if level != "off":
                            offered_levels.add(level)
                        else:
                            offered_levels.add(level)
                        continue
                    provider_level = level_map[level]
                    if provider_level is None:
                        continue
                    if not isinstance(provider_level, str):
                        raise ModelCatalogueError(
                            f"pi model {model_id!r} has malformed thinking level {level!r}",
                            code="model_catalogue_unrecognised",
                        )
                    offered_levels.add(level)
                thinking_levels[model_id.casefold()] = frozenset(offered_levels)
                thinking_levels[f"{provider_name}/{model_id}".casefold()] = frozenset(
                    offered_levels
                )
    if not entries:
        raise ModelCatalogueError(
            f"pi model catalogue has no chat models for provider {provider!r}: {path}",
            code="model_catalogue_unrecognised",
        )
    return ModelCatalogue(entries=frozenset(entries), thinking_levels=thinking_levels)


def resolve_pi_provider(*, home: Path | None = None) -> str:
    """Resolve pi's launch provider from its settings, fail loudly on drift."""
    path = (home or Path.home()) / ".pi" / "agent" / "settings.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ModelCatalogueError(
            f"pi settings are missing: {path}",
            code="model_catalogue_missing",
        ) from exc
    except json.JSONDecodeError as exc:
        raise ModelCatalogueError(
            f"pi settings are invalid JSON: {path}: {exc}",
            code="model_catalogue_unrecognised",
        ) from exc
    except OSError as exc:
        raise ModelCatalogueError(
            f"could not read pi settings {path}: {exc}",
            code="model_catalogue_unreadable",
        ) from exc
    if not isinstance(settings, dict):
        raise ModelCatalogueError(
            f"pi settings have unrecognised shape: {path}",
            code="model_catalogue_unrecognised",
        )
    provider = settings.get("defaultProvider")
    if not isinstance(provider, str) or not provider.strip():
        raise ModelCatalogueError(
            f"pi settings have no defaultProvider: {path}",
            code="model_catalogue_unrecognised",
        )
    return provider.strip()


def validate_pinned_model(
    kind: str,
    model: str,
    *,
    provider: str | None = None,
    home: Path | None = None,
    run_command: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> None:
    """Fail if a pinned launch model is absent or invalid for kind."""
    wanted = model.strip()
    if not wanted:
        raise ModelCatalogueError(
            f"--model for {kind} must not be empty",
            code="model_not_in_catalogue",
        )
    if kind == "pi":
        catalogue = load_pi_model_catalogue(home=home, provider=provider)
    elif kind == "agy":
        catalogue = load_agy_model_catalogue(run_command=run_command)
    else:
        return
    status, base, suffix = match_model(
        wanted,
        catalogue,
        thinking_suffix=(kind == "pi"),
    )
    if status == "model_missing":
        nearest = nearest_model_ids(wanted, catalogue.entries)
        raise ModelCatalogueError(
            f"--model {model!r} is not in {kind}'s model catalogue; "
            f"nearest listed ids: {nearest}",
            code="model_not_in_catalogue",
        )
    if status == "suffix_invalid" and suffix is not None:
        nearest = nearest_model_ids(wanted, catalogue.entries)
        raise ModelCatalogueError(
            f"--model {model!r} for pi has invalid thinking level "
            f"{suffix!r}; nearest listed ids: {nearest}",
            code="model_invalid_thinking_level",
        )


def match_model(
    model: str,
    catalogue: ModelCatalogue,
    *,
    thinking_suffix: bool = False,
) -> tuple[Literal["matched", "model_missing", "suffix_invalid"], str, str | None]:
    """Match an exact model id first, then an optional pi :thinking suffix."""
    wanted = model.strip()
    entries_folded = {entry.strip().casefold(): entry for entry in catalogue.entries}
    if wanted.casefold() in entries_folded:
        return "matched", entries_folded[wanted.casefold()], None
    if not thinking_suffix:
        return (
            "matched" if wanted.casefold() in entries_folded else "model_missing",
            wanted,
            None,
        )
    base, sep, suffix = wanted.rpartition(":")
    if not sep or not base or not suffix:
        return "model_missing", wanted, None
    base_entry = entries_folded.get(base.casefold())
    if base_entry is None:
        return "model_missing", base, suffix
    levels = catalogue.thinking_levels.get(base.casefold())
    if levels is not None and suffix.casefold() not in levels:
        return "suffix_invalid", base_entry, suffix
    return "matched", base_entry, suffix


def nearest_model_ids(model: str, entries: frozenset[str], limit: int = 5) -> str:
    """Render the closest catalogue ids for a model refusal."""
    candidates = sorted(
        {entry.rsplit("/", 1)[1] if "/" in entry else entry for entry in entries},
        key=str.casefold,
    )
    matches = difflib.get_close_matches(
        model.casefold(), [entry.casefold() for entry in candidates], n=limit
    )
    if not matches:
        return ", ".join(candidates[:limit]) or "(none)"
    folded_to_entry = {entry.casefold(): entry for entry in candidates}
    return ", ".join(folded_to_entry[match] for match in matches)


def add_verbosity_args(parser: argparse.ArgumentParser) -> None:
    """Add mutually-exclusive --quiet/-q and --verbose/-v flags to a parser."""
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help="suppress non-essential output",
    )
    group.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="emit extra diagnostic messages to stderr",
    )


def vprint(msg: str, *, verbose: bool, file: TextIO | None = None) -> None:
    """Print a diagnostic message when verbose mode is enabled."""
    if verbose:
        if file is None:
            file = sys.stderr
        print(msg, file=file)


def qprint(msg: str, *, quiet: bool, file: TextIO | None = None) -> None:
    """Print a message unless quiet mode is enabled."""
    if not quiet:
        if file is None:
            file = sys.stdout
        print(msg, file=file)


class Palette:
    """ANSI colorizer that no-ops when color isn't appropriate.

    Raw escape codes rather than a third-party library: this runs on
    machines that may not have been provisioned yet, so only the standard
    library is depended on.
    """

    RESET = "\x1b[0m"

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def _wrap(self, text: str, code: str) -> str:
        return f"{code}{text}{self.RESET}" if self.enabled else text

    def header(self, text: str) -> str:
        """Section header (``==>`` lines) and the summary banner."""
        return self._wrap(text, "\x1b[1;36m")

    def ok(self, text: str) -> str:
        """A mutation that succeeded."""
        return self._wrap(text, "\x1b[32m")

    def warn(self, text: str) -> str:
        """A skipped step or a drift report — not fatal, but read it."""
        return self._wrap(text, "\x1b[33m")

    def error(self, text: str) -> str:
        """A hard error (argument errors, blocked run)."""
        return self._wrap(text, "\x1b[31m")

    def dim(self, text: str) -> str:
        """Dry-run previews and other informational asides."""
        return self._wrap(text, "\x1b[2m")


def color_enabled(stream: object) -> bool:
    """Return whether ANSI codes should be emitted to ``stream``.

    Honors the ``NO_COLOR`` convention (any non-empty value disables color)
    and ``TERM=dumb``, and otherwise only colorizes an interactive terminal
    so piped/redirected output stays clean for grep.
    """
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    isatty = getattr(stream, "isatty", None)
    return bool(isatty and isatty())


# Color state is set once at entrypoint startup (install.py's main()) by
# mutating ``enabled`` on this single canonical object — never by rebinding
# the name — so every importer observes the same state regardless of import
# style. Default-off so any import-time or test-time use is plain text.
PALETTE = Palette(False)


def preview(message: str, *, quiet: bool = False) -> None:
    """Print a dry-run preview line."""
    qprint(PALETTE.dim(f"  [dry-run] {message}"), quiet=quiet)


def get_logger(
    name: str, *, verbose: bool = False, quiet: bool = False
) -> logging.Logger:
    """Return a stderr-only diagnostic logger, a structured complement to vprint.

    Attaches only an in-memory StreamHandler(sys.stderr) — never a file
    handler, never stdout, and no parameter can select either. Performs no
    I/O at call time (no directory creation, nothing opened), so it is safe
    on every invocation of a latency-sensitive script.

    Idempotent but not static: a repeat call with the same name reuses the
    existing handler (no duplicate handlers/log lines) but still resets the
    level, so later calls with different verbose/quiet flags take effect.
    Level gating matches vprint/qprint: DEBUG if verbose, fully suppressed
    if quiet, WARNING otherwise. propagate=False keeps records from leaking
    onto a root-logger handler configured elsewhere in the process.

    Raises ValueError on an empty name — guards against attaching a handler
    to the root logger by accident.
    """
    if not name:
        raise ValueError("logger name must be a non-empty string")
    logger = logging.getLogger(name)
    handler = None
    for existing in logger.handlers:
        if (
            isinstance(existing, logging.StreamHandler)
            and existing.stream is sys.stderr
        ):
            handler = existing
            break
    if handler is None:
        handler = logging.StreamHandler(sys.stderr)
        formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        formatter.converter = time.gmtime
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    if quiet:
        logger.setLevel(_SUPPRESSED_LEVEL)
    elif verbose:
        logger.setLevel(logging.DEBUG)
    else:
        logger.setLevel(logging.WARNING)
    logger.propagate = False
    return logger


class JsonlWriteError(Exception):
    """Raised by append_jsonl(..., on_error="raise") when the write fails.

    Not an OSError subclass: it also wraps serialisation failures (a record
    json.dumps cannot encode is never an OSError). The original error is the
    __cause__; ``path`` names the log file the write targeted.
    """

    path: Path


OnError = Literal["log", "silent", "raise"]


def append_jsonl(
    path: Path,
    record: dict[str, object],
    *,
    on_error: OnError = "log",
    mode: int = 0o666,
    max_bytes: int | None = None,
) -> None:
    """Append one JSON record to ``path`` as a single JSONL line, opt-in failure reporting.

    ``max_bytes`` opt-in size cap for telemetry logs that grow without bound.
    When set and ``path`` already exists and exceeds it, ``path`` is renamed to
    ``<stem><suffix>.1`` (e.g. ``timing.jsonl`` → ``timing.jsonl.1``) via
    ``os.replace`` — keeping exactly one generation — before the new line is
    written to a fresh ``path``. The check is ``>`` (strict), so a file that
    sits exactly at the cap is not rotated. ``max_bytes`` is off by default
    (``None``); data files that must stay single-generation (journal.jsonl,
    runs.jsonl) never pass it. A race between two appenders can at most drop
    the other's single line into the rotated file, which is acceptable for
    telemetry; the rotation is best-effort and never raises — if the rename
    fails, the append proceeds as today (no rotation).

    The default ``on_error="log"`` preserves today's best-effort contract: a
    write failure (serialisation, bad parent, permissions, disk full, a short
    or failed write, a close error) is swallowed and logged as one line on
    stderr (always: the logger is forced to DEBUG level, whatever the
    caller's verbosity), and the function never raises to the caller. ``on_error="silent"`` swallows the same failures with no output at
    all. ``on_error="raise"`` raises JsonlWriteError naming ``path`` and
    chaining the original error, so a caller that must honour a refusal (e.g. a
    locked write) can. No caller in this repo is switched to ``raise`` by this
    module; the choice is the caller's.

    The record is serialised to bytes BEFORE anything is opened, so a
    serialisation failure leaves no partial line behind. The line is written
    with ONE os.write on a descriptor opened O_WRONLY | O_CREAT | O_APPEND with
    the given ``mode`` (applied only when the file is created, masked by the
    umask as usual — the default 0o666 reproduces today's creation permissions).
    A short write (fewer bytes written than the line length) is itself a
    failure: os.write does not raise for it, so the function builds its own
    OSError and treats it like any other failure. If the write fails and the
    close then also fails, the close error is suppressed so the original write
    error is what surfaces; a close failure after a successful write is itself
    the failure. The descriptor is always closed.

    Concurrency: one unbuffered write under O_APPEND keeps appends to a regular
    file from interleaving on the local filesystem; the concurrency test covers
    the property on the tested filesystem but it is not claimed as an
    unconditional cross-platform guarantee. A short write may already have
    appended a partial line before the error is reported — raising callers must
    not retry the append automatically, since a retry would concatenate onto
    the fragment.
    """
    try:
        line_bytes = (json.dumps(record) + "\n").encode()
    except Exception as exc:
        _report_jsonl_failure(exc, path, on_error)
        return
    # Size-capped rotation (opt-in, telemetry only): if the existing file
    # already exceeds max_bytes, rename it to its .1 sibling (one generation)
    # before the new line is written. The whole check runs inside one try so a
    # concurrent rotation can't break the never-raises contract: a second
    # writer may have already renamed the file away, so stat() raises
    # FileNotFoundError, which is harmless — the append below just creates a
    # fresh file. Any other OSError is logged at debug and skipped, except for
    # a silent caller (on_error="silent"), which emits nothing; rotation is
    # best-effort and never honours on_error="raise" (a rotation failure
    # cannot trigger a raise), and the append always proceeds.
    if max_bytes is not None:
        try:
            if path.stat().st_size > max_bytes:
                os.replace(path, path.with_suffix(path.suffix + ".1"))
        except FileNotFoundError:
            pass  # rotated away by a concurrent writer; fresh file created below
        except OSError as exc:  # rotation hiccup: never block the append
            if on_error != "silent":
                get_logger(_MODULE_LOGGER_NAME, verbose=True).debug(
                    "append_jsonl rotation skipped for %s: %s", path, exc
                )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, mode)
    except Exception as exc:
        _report_jsonl_failure(exc, path, on_error)
        return
    write_err: Exception | None = None
    try:
        written = os.write(fd, line_bytes)
        if written < len(line_bytes):
            write_err = OSError(
                f"short write: wrote {written} of {len(line_bytes)} bytes"
            )
    except Exception as exc:  # os.write failure
        write_err = exc
    # Explicit close: a plain ``try/finally: os.close(fd)`` would let a close
    # error mask a pending write error, so close independently and only treat a
    # close failure as the failure when the write already succeeded.
    try:
        os.close(fd)
    except Exception as close_exc:
        if write_err is not None:
            # Write already failed: report it, not the close error that
            # followed it.
            _report_jsonl_failure(write_err, path, on_error)
            return
        _report_jsonl_failure(close_exc, path, on_error)
        return
    if write_err is not None:
        _report_jsonl_failure(write_err, path, on_error)


def _report_jsonl_failure(exc: Exception, path: Path, on_error: OnError) -> None:
    """Surface (or swallow) an append_jsonl failure per ``on_error``."""
    if on_error == "raise":
        err = JsonlWriteError(f"append_jsonl failed for {path}: {exc}")
        err.path = path
        raise err from exc
    if on_error == "silent":
        return
    get_logger(_MODULE_LOGGER_NAME, verbose=True).debug(
        "append_jsonl failed for %s: %s", path, exc
    )


def atomic_write_bytes(
    path: Path, data: bytes, *, mode: int | None = None, follow_symlinks: bool = True
) -> None:
    """Atomically replace ``path``'s whole content with ``data``.

    The one shared temp-file + ``os.replace`` writer for this repo's
    scripts: every atomic whole-file write in ``agent-scripts/``,
    ``install.py`` and ``uninstall_state.py`` goes through it (or through
    :func:`atomic_write_text`, which delegates here), and
    ``test/test_smell_ratchet.py`` flags a new hand-rolled copy.

    The temp file is written in the destination's directory, chmod'ed
    *before* it is fsynced (so the final mode is part of the fsynced
    metadata), ``os.replace``d onto the destination, and the containing
    directory is fsynced afterwards — that last step is best effort: the
    bytes are already durable from the file fsync, and raising after the
    replace would make callers report a failed write whose content landed.
    Without ``mode`` an existing file's mode is preserved and a new file
    gets 0600. Missing parent directories are created. The temp file is
    removed if any step fails, leaving the original content untouched.

    ``follow_symlinks`` decides whether a symlinked ``path`` is resolved to
    its target first — ``os.replace`` on a symlink detaches it into a plain
    file, which has already bitten this repo once — so by default the link
    stays a link and the target gets the new bytes. Pass ``False`` when the
    caller's policy is the opposite: replace the directory entry itself
    (install.py's Codex skill copy turns a stale symlink into a real file).
    A destination whose entry is being replaced never inherits the mode of
    the file a symlink points at.
    """
    target = path.resolve() if follow_symlinks and path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        replaceable = target.exists() and not target.is_symlink()
        mode = stat.S_IMODE(target.stat().st_mode) if replaceable else 0o600
    fd, temp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except BaseException:
        with suppress(OSError):
            os.unlink(temp)
        raise
    with suppress(OSError):
        dir_fd = os.open(
            str(target.parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        )
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def atomic_write_text(
    path: Path, text: str, *, mode: int | None = None, follow_symlinks: bool = True
) -> None:
    """Atomically replace ``path``'s whole content with ``text``.

    Encodes UTF-8 and delegates to :func:`atomic_write_bytes`, so it picks up
    that writer's whole contract: symlink resolution (see
    ``follow_symlinks``), mode preservation, missing-parent creation, file +
    best-effort directory fsync, and temp-file cleanup on failure.
    """
    atomic_write_bytes(
        path, text.encode("utf-8"), mode=mode, follow_symlinks=follow_symlinks
    )


# Named, high-confidence, structural secret patterns only. Deliberately no
# generic length/entropy-based catch-all: a blunt "any 20+ char
# alnum/base64-looking run" would mask git SHAs, UUIDs, branch names and
# ordinary identifiers — exactly what audit-log target fields are made of.
_REDACT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:ghp|gho)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?:\b|(?<=_))(?i:key|token|password)=[^\s&]+"),
)


def _mask_secrets(text: str) -> str:
    """Mask every secret-shaped substring in ``text`` (no truncation)."""
    masked = text
    for pattern in _REDACT_PATTERNS:
        masked = pattern.sub("[REDACTED]", masked)
    return masked


def redact_secrets(text: str, *, max_length: int = 200) -> str:
    """Mask secret-shaped substrings, then truncate to max_length.

    Clamps the input to max_length + 200 first, bounding the regex pass's
    input size on a hot path. Truncation alone is never a sanitization step:
    redaction always runs before the final truncation, so a secret
    straddling the truncation boundary is masked, not partially leaked.
    """
    return _mask_secrets(text[: max_length + 200])[:max_length]


# Marker separating the two kept ends of an excerpt. Exported so tests assert
# structure through the constant instead of hardcoding the phrase.
EXCERPT_MARKER = "\n... (middle omitted) ...\n"

# Total display budget for a backend's diagnostic detail, and the part of it
# reserved for the leading window. Both ends are kept: a vendor writes verbose
# progress at the head and its fatal line at the tail (codex does exactly
# this), and keeping a head window lets a reader still see how the run started.
DEFAULT_EXCERPT_MAX_CHARS = 1200
_EXCERPT_HEAD_CHARS = 250


def redacted_excerpt(
    text: str,
    *,
    max_chars: int = DEFAULT_EXCERPT_MAX_CHARS,
    head_chars: int = _EXCERPT_HEAD_CHARS,
) -> str:
    """Mask secrets, then bound ``text`` to ``max_chars`` keeping both ends.

    Masking runs over the **whole** text before any cut, so no secret can
    straddle a boundary and survive in part. Masking only the retained
    windows would not be safe: :data:`_REDACT_PATTERNS` includes unbounded
    shapes (``Bearer ...``, ``token=...``), so a long secret crossing a cut
    would leave unanchored characters that no pattern matches. These are
    cold failure paths, not a hot log line, so the full pass is affordable.

    A bisected ``[REDACTED]`` token at a cut boundary is cosmetic; no secret
    characters survive, which is what the guarantee covers. Text that fits
    the budget comes back masked and otherwise unchanged, with no marker.
    The marker counts against ``max_chars``, so the result is never longer
    than the input; a budget too small to hold the marker plus one character
    on each side (``max_chars <= len(EXCERPT_MARKER) + 2``) returns a plain
    masked head slice, and the head window is capped at half the remaining
    budget so the tail — where a backend's fatal line lives — always keeps at
    least half of it.
    """
    masked = _mask_secrets(text)
    if len(masked) <= max_chars:
        return masked
    budget = max_chars - len(EXCERPT_MARKER)
    if budget < 3:
        return masked[:max_chars]
    # Neither end may swallow the whole budget: on a tight cap the head takes
    # at most half, so the tail (where the fatal line lives) always survives.
    head = max(1, min(head_chars, budget // 2))
    return masked[:head] + EXCERPT_MARKER + masked[-(budget - head) :]


class VersionLookupError(RuntimeError):
    """A backend binary's ``--version`` could not be read."""


_VERSION_TIMEOUT_SECONDS = 10.0

# Every git invocation routed through run_git is bounded, so a held index lock
# or a credential prompt cannot stall a pre-commit hook, a guard, or the backlog
# CLI indefinitely. Callers with a tighter budget (the guard path) pass their
# own smaller value. The scripts that still spawn git directly are frozen by
# the git-argv ratchet rule in test/test_smell_ratchet.py.
GIT_DEFAULT_TIMEOUT_SECONDS = 30.0


def extract_version(first_line: str) -> str:
    """Extract a ``X.Y.Z`` version string from the first line of
    ``--version`` output.

    Each harness has its own format; this function knows the common ones.
    Returns the raw first line if no semver-like pattern is found — the
    caller treats a mismatch-class note as the degradation path.
    """
    line = first_line.strip()
    # codex: "codex-cli 0.162.1"
    # claude: "2.1.252 (Claude Code)"
    # opencode: "1.18.32", or a dev build "0.0.0-dev-202609250015" (the
    #   prerelease suffix is kept: truncating it misnames the binary)
    # pi: "0.84.4"
    # copilot: "GitHub Copilot CLI 1.0.80."
    # agy: "1.1.22"
    m = re.search(r"(\d+(?:\.\d+)+(?:-[0-9A-Za-z.-]*[0-9A-Za-z])?)", line)
    return m.group(1) if m else line


def binary_version(
    binary: str,
    *,
    timeout: float = _VERSION_TIMEOUT_SECONDS,
    run_command: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str:
    """Run ``<binary> --version`` and return the extracted version string.

    Resolves :func:`subprocess.run` at **call time** when ``run_command`` is
    omitted, so a test can patch it. ``errors="replace"`` keeps an undecodable
    banner from escaping as a ``UnicodeDecodeError``.

    An empty version is *not* an error here: the discovery check records it as
    the version it measured. Callers that need to report a missing version
    (``probe``) treat the empty string themselves.

    Raises:
        VersionLookupError: on a nonzero exit, a timeout, an OSError, or output
            that could not be decoded (a corrupt banner must not be published
            as a version).
    """
    runner = run_command if run_command is not None else subprocess.run
    try:
        result = runner(
            [binary, "--version"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise VersionLookupError(f"--version failed: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or "").strip() or (result.stdout or "").strip()
        raise VersionLookupError(
            f"--version exited {result.returncode}: {redacted_excerpt(detail, max_chars=200)}"
        )
    stdout = result.stdout or ""
    if "\ufffd" in stdout:
        # `errors="replace"` keeps a bad banner from raising a
        # UnicodeDecodeError, but its replacement characters must not be
        # reported as a version — the extracted digits would hide the damage.
        raise VersionLookupError("--version output was not decodable")
    first = stdout.splitlines()[0] if stdout else ""
    # Masked, not truncated: an unrecognized banner falls back to its raw first
    # line, which must never publish a credential the vendor printed.
    return _mask_secrets(extract_version(first))


def run_git(
    args: Sequence[str],
    *,
    cwd: Path | str | None = None,
    timeout: float = GIT_DEFAULT_TIMEOUT_SECONDS,
    text: bool = True,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes] | None:
    """Run ``git <args>`` under a timeout and return the finished process.

    ``args`` excludes the leading ``git``; ``cwd`` becomes ``git -C <dir>``
    rather than ``subprocess``'s ``cwd=``. That is deliberate: a relative entry
    in ``PATH`` is resolved against the process's working directory, so
    ``cwd=`` would look for git somewhere else than the caller's shell would
    (and than ``git -C`` does). It also keeps a directory that does not exist a
    git status (128) instead of a spawn failure.

    Every invocation routed through here is bounded, which is what keeps a held
    index lock from stalling a hook or the CLI. ``stdin`` is ``DEVNULL`` so a
    git prompt that reads stdin gets EOF instead of the caller's own input, and
    ``GIT_TERMINAL_PROMPT=0`` covers git's *terminal* prompt (which opens
    ``/dev/tty`` and so never sees ``stdin``): an HTTPS fetch or push that would
    ask for credentials on the terminal fails at once instead of burning the
    whole timeout. A configured ``GIT_ASKPASS`` helper or a hook can still take
    the full budget -- the timeout, not this, is what bounds those. The rest of
    the environment is passed through untouched -- git reads ``HOME``, ``PATH``,
    ``GIT_DIR`` and friends from it.

    ``env`` adds or overrides entries for this one call, on top of the caller's
    environment (never replacing it), which is how a caller pins a subprocess
    locale without leaking that pin into its own process or other calls.

    Returns ``None`` when git could not be started (``OSError``), could not be
    given its argv (``ValueError``, e.g. an embedded NUL), or exceeded
    ``timeout``. A non-zero exit is **not** a failure here: the process is
    returned with its status and output intact, so each caller keeps its own
    reading of what that status means (``git diff --exit-code`` exits 1 with a
    real diff, ``show-ref --verify --quiet`` exits 1 for an absent ref).

    ``text=False`` returns undecoded bytes, for callers that must not mistake a
    filename's arbitrary bytes for text.
    """
    argv = ["git"]
    if cwd is not None:
        if not str(cwd):
            # `git -C ""` is a documented no-op, not an error: it would run the
            # command in whatever directory the caller happens to be in. An
            # empty path is never a usable target, so fail as one.
            return None
        argv.extend(["-C", str(cwd)])
    argv.extend(args)
    call_env = {
        **os.environ,
        **(env or {}),
        "GIT_TERMINAL_PROMPT": "0",
    }
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=text,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            env=call_env,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def state_dir() -> Path:
    """The XDG state base directory: $XDG_STATE_HOME, default ~/.local/state.

    A relative $XDG_STATE_HOME is ignored (the XDG spec requires absolute
    paths). Shared by every writer under the installer state directory, which
    the toolkit-home migration never moves.
    """
    state = os.environ.get("XDG_STATE_HOME")
    return (
        Path(state)
        if state and Path(state).is_absolute()
        else Path.home() / ".local/state"
    )


def timing_log_path() -> Path:
    """The timing log path: $XDG_STATE_HOME/agent-toolkit/timing.jsonl.

    Mirrors the rule timing_span has always used, extracted so the timing
    writer can resolve it inside its own exception boundary — path resolution
    can fail before append_jsonl is entered, and that failure must stay silent
    (never raise, never change exit behaviour), exactly like a write failure.

    Size-capped rotation (phase A): when this file exceeds 20 MiB it is renamed
    to timing.jsonl.1, keeping one generation. Anyone mining the log by hand
    should read both files; the .1 holds the prior generation only.
    """
    return state_dir() / "agent-toolkit/timing.jsonl"


def _append_timing_record(record: dict[str, object]) -> None:
    """Append one timing record under the migration scope; never raises.

    The migration appends installer history in this directory, so timing
    writes take the shared migration scope too. A refusal skips the line and
    is recorded as an observation; timing never changes a command's result.
    """
    import migration_lock  # lazy: migration_lock itself imports this module

    try:
        with migration_lock.shared("timing-log", quiet=True):
            append_jsonl(
                timing_log_path(),
                record,
                on_error="silent",
                mode=0o600,
                max_bytes=_TIMING_LOG_MAX_BYTES,
            )
    except migration_lock.MigrationLockBusy as exc:
        migration_lock.observe("timing-log", "refused-telemetry", str(exc), quiet=True)


# Phase A cap (telemetry only): timing.jsonl is not a migrated data domain, so a
# .1 sibling is safe here. The guard/backend logs stay uncapped until the
# toolkit-home migration's inventory knows about <file>.1 (phase B).
_TIMING_LOG_MAX_BYTES = 20 * 1024 * 1024


_TIMING_PARENT: ContextVar[tuple[str, str] | None] = ContextVar(
    "timing_parent", default=None
)


@contextmanager
def timing_span(name: str, **fields: str | int) -> Iterator[dict[str, object]]:
    """Opt-in nested timings; callers must supply only fixed operational labels.

    AGENT_TOOLKIT_TIMING=1 appends JSONL to
    $XDG_STATE_HOME/agent-toolkit/timing.jsonl (default ~/.local/state).
    Records include UTC start, monotonic duration, PID, trace/span/parent IDs,
    outcome and caller-supplied metadata. Never pass argv, prompts or errors.
    Disabled mode performs no file I/O; recording failures stay silent.
    """
    record: dict[str, object] = {}
    if os.environ.get("AGENT_TOOLKIT_TIMING") != "1":
        yield record
        return
    parent = _TIMING_PARENT.get()
    span_id = uuid.uuid4().hex
    trace_id = parent[0] if parent else uuid.uuid4().hex
    token = _TIMING_PARENT.set((trace_id, span_id))
    record.update(fields)
    record.update(
        name=name,
        trace_id=trace_id,
        span_id=span_id,
        parent_id=parent[1] if parent else None,
        pid=os.getpid(),
        started_at=datetime.now(UTC).isoformat(),
        outcome="success",
    )
    start = time.monotonic()
    try:
        yield record
    except BaseException as exc:
        if record.get("outcome") == "success":
            record["outcome"] = "error"
        if isinstance(exc, SystemExit):
            record["outcome"] = "success" if exc.code in (None, 0) else "error"
        elif isinstance(exc, (KeyboardInterrupt, GeneratorExit)):
            record["outcome"] = "cancelled"
        raise
    finally:
        record["duration_seconds"] = round(time.monotonic() - start, 6)
        _TIMING_PARENT.reset(token)
        with suppress(Exception):
            _append_timing_record(record)
