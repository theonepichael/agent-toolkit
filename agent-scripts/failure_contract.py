"""Shared failure-state contract for agent-run scripts.

A converted script ends a failure's stderr with exactly one footer:

    [<script>] next: <what the calling agent should do>
    [<script>] reason=<state>

so an agent reading the failure gets the recovery step, and nothing a script
prints before that footer can be read as one. Only the command wrapper
(:func:`run_command`) and :func:`print_migration_lock_refusal` print a footer;
every other imported helper raises rather than printing or exiting, except
:meth:`ContractArgumentParser.error` (argparse's usage and error lines, then
the typed usage failure). No library function prints or exits on import.

Flags: none (library module).
Env vars: none.
Files read/written: none.
Exit codes: 75 — :func:`print_migration_lock_refusal` exits 75 with
``reason=migration-lock`` or ``reason=lock-unusable``; and
:data:`USAGE_EXIT_CODE` (2) for :class:`ContractArgumentParser`'s argument
errors (``reason=usage``). The wrapper re-raises the command's exit code, or
exits 1 with ``reason=unclassified`` on an unexpected exception; it never
changes a declared exit code.
"""

from __future__ import annotations

import argparse
import re
import sys
import traceback
from collections.abc import Callable, Mapping, Sequence, Set
from enum import StrEnum
from functools import partial
from typing import NoReturn

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "none"

REFUSAL_EXIT_CODE = 75
"""EX_TEMPFAIL: what a CLI exits with when a write is refused by the migration lock."""

USAGE_EXIT_CODE = 2
"""What :class:`ContractArgumentParser` exits with on an argument error."""


class SharedState(StrEnum):
    """States shared across converted scripts, each with one canonical meaning.

    A script's own state enum keeps its own members; these exist so the states
    with one standard meaning (a usage error, the migration lock, a signal
    interruption, an unclassified failure) share one name wherever they appear.
    """

    USAGE = "usage"
    MIGRATION_LOCK = "migration-lock"
    LOCK_UNUSABLE = "lock-unusable"
    INTERRUPTED = "interrupted"
    UNCLASSIFIED = "unclassified"


class FailureExit(SystemExit):
    """Exit carrying a classified failure state; the wrapper prints its footer."""

    def __init__(self, code: int, state: str) -> None:
        super().__init__(code)
        self.state = state


class DeclaredResult(SystemExit):
    """A nonzero exit that is an answer, not a failure: re-raised with no footer."""


def _marker_re(script: str) -> re.Pattern[str]:
    """The redaction pattern for ``script``: ``fallback=`` anywhere, and a
    script-prefixed ``reason=`` or ``next:``."""
    return re.compile(
        r"fallback\s*=|(?<=\[" + re.escape(script) + r"\])\s*(?:reason\s*=|next\s*:)",
        re.IGNORECASE,
    )


def redact_markers(text: str, script: str) -> str:
    """Redact marker-like text so only :func:`print_footer` can emit a marker."""
    return _marker_re(script).sub("[redacted marker] ", text)


def print_footer(script: str, *, state: str, advice: str, fallback: bool) -> None:
    """Print the recovery step, then the one line that classifies the failure."""
    key = "fallback" if fallback else "reason"
    print(
        f"[{script}] next: {advice}\n[{script}] {key}={state}",
        file=sys.stderr,
    )


class ContractArgumentParser(argparse.ArgumentParser):
    """An ``ArgumentParser`` whose argument errors carry the usage state.

    :meth:`error` prints argparse's usage and error lines (redacted together)
    and raises ``FailureExit(USAGE_EXIT_CODE, SharedState.USAGE)`` instead of
    exiting 2. ``script`` names the script for redaction; argparse builds
    subparsers without extra constructor arguments, so :meth:`add_subparsers`
    passes it on.
    """

    def __init__(self, *args: object, script: str, **kwargs: object) -> None:
        self._script = script
        super().__init__(*args, **kwargs)

    def add_subparsers(self, **kwargs: object) -> argparse._SubParsersAction:
        kwargs.setdefault("parser_class", partial(type(self), script=self._script))
        return super().add_subparsers(**kwargs)

    def error(self, message: str) -> NoReturn:
        usage = f"{self.format_usage()}{self.prog}: error: {message}"
        print(redact_markers(usage, self._script), file=sys.stderr)
        raise FailureExit(USAGE_EXIT_CODE, SharedState.USAGE)


_LOCK_ADVICE: dict[SharedState, str] = {
    SharedState.MIGRATION_LOCK: (
        "stop, report the refusal, and rerun once the migration ends"
    ),
    SharedState.LOCK_UNUSABLE: (
        "stop and report that the lock file cannot be opened or locked (its path "
        "is in the message above); waiting will not fix it, and never delete or "
        "edit the lock"
    ),
}


def print_migration_lock_refusal(
    script: str, message: str, *, state: SharedState, prefix: str | None = None
) -> NoReturn:
    """Print a migration-lock refusal (message line + footer) and exit 75."""
    tag = prefix if prefix is not None else script
    advice = _LOCK_ADVICE[state]  # KeyError before any output on a bad state
    print(redact_markers(f"[{tag}] {message}", script), file=sys.stderr)
    print_footer(script, state=state, advice=advice, fallback=False)
    raise SystemExit(REFUSAL_EXIT_CODE)


def shared_next_step_violations(
    advice: Mapping[str, str],
    *,
    allowed_groups: Sequence[Set[str]] = (),
) -> list[frozenset[str]]:
    """Return the state groups (size ≥ 2) that share one next step undeclared.

    ``allowed_groups`` declares the groups that may share a next step (a
    written reason lives beside each declaration at the call site). A group is
    a violation unless its frozenset *exactly equals* a declared group, so an
    over- or under-sized declaration cannot silently excuse a real duplicate.
    """
    groups: dict[str, set[str]] = {}
    for state, next_step in advice.items():
        groups.setdefault(next_step, set()).add(state)
    allowed = [frozenset(group) for group in allowed_groups]
    violations = [
        frozenset(states)
        for states in groups.values()
        if len(states) > 1 and frozenset(states) not in allowed
    ]
    violations.sort(key=lambda group: tuple(sorted(group)))
    return violations


def _fail_on_nonzero(code: int) -> NoReturn:
    """Classify a nonzero integer return from a command as unclassified."""
    raise FailureExit(code, SharedState.UNCLASSIFIED)


def run_command(
    script: str,
    command: Callable[[], int | None],
    *,
    advice: Mapping[str, str],
    fallback_states: Set[str] = frozenset(),
    passthrough: tuple[type[BaseException], ...] = (),
) -> None:
    """Run ``command``, printing exactly one failure footer on its failure.

    One of the two places a footer is printed (the other is
    :func:`print_migration_lock_refusal`, the migration-lock refusal path).
    ``command`` classifies a failure by
    raising :class:`FailureExit` (the state travels on it); a
    :class:`DeclaredResult` is a nonzero exit that is an answer and prints no
    footer; a nonzero integer return becomes ``FailureExit(code, unclassified)``
    so a returned nonzero always ends in a footer; an unexpected exception
    becomes ``unclassified`` with its traceback kept above the footer; a bare
    ``SystemExit`` with a truthy code becomes ``interrupted`` (a signal exit)
    or ``unclassified``, and a string exit prints its (redacted) message first
    so the footer stays last. ``passthrough`` exceptions re-raise untouched
    with no footer, so a migration-lock refusal keeps its own exit code. A
    clean return, ``None``/``0``, and a falsy ``SystemExit`` print nothing.
    ``interrupted``/``unclassified`` are :data:`SharedState`'s members, so
    every converted script shares one name for each.
    """
    missing = [
        state
        for state in (
            SharedState.INTERRUPTED,
            SharedState.UNCLASSIFIED,
            *fallback_states,
        )
        if state not in advice
    ]
    if missing:
        raise ValueError(
            f"failure_contract: advice for {script} is missing states: "
            f"{', '.join(sorted(set(missing)))} "
            f"(every script needs 'interrupted' and 'unclassified')"
        )
    try:
        result = command()
        if result:
            _fail_on_nonzero(result)
    except passthrough:
        raise
    except DeclaredResult:
        raise
    except FailureExit as exc:
        state = exc.state if exc.state in advice else SharedState.UNCLASSIFIED
        print_footer(
            script,
            state=state,
            advice=advice[state],
            fallback=state in fallback_states,
        )
        raise
    except SystemExit as exc:
        if isinstance(exc.code, str):
            # A string exit carries a message Python would print after us; print
            # it redacted first so the footer stays the last thing on stderr,
            # then exit 1 (the status Python gives a string exit).
            print(redact_markers(exc.code, script), file=sys.stderr)
            print_footer(
                script,
                state=SharedState.UNCLASSIFIED,
                advice=advice[SharedState.UNCLASSIFIED],
                fallback=False,
            )
            raise SystemExit(1)
        if exc.code:
            signalled = isinstance(exc.code, int) and exc.code > 128
            state = SharedState.INTERRUPTED if signalled else SharedState.UNCLASSIFIED
            print_footer(script, state=state, advice=advice[state], fallback=False)
        raise
    except Exception:
        print(
            redact_markers(f"[{script}] {traceback.format_exc()}", script),
            file=sys.stderr,
        )
        print_footer(
            script,
            state=SharedState.UNCLASSIFIED,
            advice=advice[SharedState.UNCLASSIFIED],
            fallback=False,
        )
        raise FailureExit(1, SharedState.UNCLASSIFIED)
