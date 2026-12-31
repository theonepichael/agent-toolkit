#!/usr/bin/env python3
"""llm_backends.py — shared subprocess plumbing for CLI-agent backends
(agy, opencode, pi, copilot). Extracted from adversarial_review.py so
work_tracker.py's recap generation can reuse the same process-lifecycle
handling (timeouts, process-group kills, opencode JSON-event parsing) with
its own timeout and model choices, without duplicating it.

Grounded containment blanks a target repo's declared ``no_egress`` files;
a malformed marker refuses the run rather than hiding nothing.

Requires Python 3.12+.
"""

import functools
import json
import math
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

import cli_common
import worker_policy

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "writer"

BACKEND_PRIORITY = ["codex", "agy", "pi", "opencode", "copilot"]

# ── isolation contract ────────────────────────────────────────────────────
#
# Every backend invocation in this repo — adversarial critique and plain
# completion alike — must satisfy all of these. A backend meets every clause
# or it is not eligible; there is no partially-isolated tier, because a
# weaker tier becomes the working default once its warning is normalised.
#
# Why this exists: measured 2026-08-31, a critique call could write files and,
# through pi's work_tracker tool, mutate the real backlog store, while every
# backend was handed the user's own instruction files — so the "outside"
# reviewer held the user's rulebook. _raise_on_emitted_tool_call below is not
# a guard against that: it catches tool-call markup leaking through as *text*
# and cannot see a real tool action.
#
# tools_execution and tools_reach are deliberately separate, because the two
# available mechanisms deliver different things and conflating them would let
# the contract claim more than it enforces. A vendor flag can remove the tools
# outright; OS containment cannot -- it leaves them running with nothing of
# yours in reach. Both clauses are mandatory either way, so this is still one
# bar: a backend satisfies each clause by one mechanism or the other, and
# containment satisfies tools_execution only in the sense that there is
# nothing left to execute against.
ISOLATION_CLAUSES: tuple[str, ...] = (
    "tools_execution",
    "tools_reach",
    "context",
    "templates",
    "skills",
    "mcp",
    "session",
)

# Sentinel: this clause has no vendor mechanism and is satisfied only by
# running the backend under OS containment. Never treat it as "no flags
# needed" — a containment path that silently no-ops leaves a call that
# believes it is isolated and is not.
OS_CONTAINED = object()

# Sentinel: this clause is moot for this backend because another clause
# already removed the capability -- a backend with no tools at all has no
# reach to constrain. Distinct from an empty flag list, which means "declared,
# and satisfied by the base command".
NOT_APPLICABLE = object()


class EligibilityCause(StrEnum):
    """Typed cause for a backend's ineligibility, never derived from display text.

    Report entries carry ``cause`` so callers can act on a machine-readable
    fact (a missing OS sandbox) without matching the human ``reason`` string.
    """

    NO_SANDBOX = "no-sandbox"


# Per-backend capability descriptor: for each contract clause, the concrete
# mechanism that satisfies it. Coverage lives in data rather than in branches
# so a backend added without a complete descriptor is unbuildable, instead of
# depending on whoever adds it remembering to handle every clause.
#
# "_base" is the command prefix; the builder appends the prompt last unless
# the descriptor sets _prompt_follows_base (a prompt flag that consumes the
# next token as its value -- see copilot/agy).
# Every mechanism below was verified by running it — see the plan artifact at
# ~/.agent-toolkit/data/grill/2026-08-31-meta-second-opinion-backend-isol-plan.md.
BACKEND_ISOLATION: dict[str, dict[str, object]] = {
    # Verified: --disable shell_tool disables shell tools (tools_execution,
    # skills, mcp — there is no narrower codex flag). --ignore-user-config
    # drops $CODEX_HOME/config.toml only (templates); it does NOT drop
    # $CODEX_HOME/AGENTS.md — the global instruction file needs _shadow_home
    # below. --ignore-rules drops rulebooks. -c project_doc_max_bytes=0 drops
    # the project AGENTS.md codex reads from its working dir. _shadow_home
    # drops every other global instruction/config file by pointing CODEX_HOME
    # at a temp dir holding only a symlink to the real auth.json.
    # In grounded mode, -s read-only -C <dir> natively sandboxes execution.
    # --skip-git-repo-check (in _base and both builder branches) only lifts
    # codex's "working root must be inside a git repository" precondition,
    # which otherwise fails a review run from a non-git cwd or against a
    # non-git -C target before any model call. It is not an isolation
    # mechanism: it changes no sandbox, config, or tool setting.
    "codex": {
        "_base": ["codex", "exec", "--color", "never", "--skip-git-repo-check"],
        "tools_execution": ["--disable", "shell_tool"],
        "tools_reach": NOT_APPLICABLE,
        "skills": ["--disable", "shell_tool"],
        "mcp": ["--disable", "shell_tool"],
        "context": ["-c", "project_doc_max_bytes=0"],
        "templates": ["--ignore-user-config"],
        "session": ["--ephemeral"],
        # The global instruction files ($CODEX_HOME/AGENTS.md and
        # AGENTS.override.md) have no codex flag to drop them, so the builder
        # runs codex through a shadow CODEX_HOME: a temp dir holding only a
        # symlink to the real auth.json. _shadow_home declares that mechanism.
        # This covers the default file auth.json store and API-key auth;
        # codex's non-default keyring store
        # (cli_auth_credentials_store="keyring") is not preserved — the
        # shadow home drops config.toml and changes CODEX_HOME, which keyring
        # derives its lookup key from.
        "_shadow_home": {
            "env": "CODEX_HOME",
            "default": ".codex",
            "keep": ["auth.json"],
        },
        # Grounded mode turns the read tools back on (-s read-only -C <dir>),
        # so tools_reach is no longer NOT_APPLICABLE: there is read reach to
        # constrain, and OS containment is the only mechanism this repo has.
        # _contain names what the $HOME tmpfs re-exposes: the resolved real
        # auth.json (a single file, not the whole codex home, so a symlinked
        # auth.json exposes only its final target) and, read-only, the
        # binary's install tree (resolved at build time). The auth.json is
        # computed at build time; see _auth_exposure.
        "_grounded": {"tools_reach": OS_CONTAINED},
        "_contain": {"expose": [], "shadow": {}},
    },
    # Verified: --no-tools reports "no tools are available in this session";
    # -nc/-np leave no instruction text in context. Skills and MCP servers
    # reach pi as tools, so --no-tools covers them too.
    "pi": {
        "_base": ["pi", "-p", "--no-session"],
        # --provider requires --model in pi's CLI ("--provider requires
        # --model"), so --provider is emitted only alongside --model by the
        # builder, never baked into _base. A no-model call omits both and pi
        # uses its configured default provider/model.
        "_provider": "opencode-go",
        "tools_execution": ["--no-tools"],
        "tools_reach": NOT_APPLICABLE,
        "skills": ["--no-tools"],
        "mcp": ["--no-tools"],
        "context": ["--no-context-files"],
        "templates": ["--no-prompt-templates"],
        "session": ["--no-session"],
        # Grounded mode re-enables read,grep,find,ls tools, so read reach
        # exists again and OS containment is the only constraining mechanism.
        "_grounded": {"tools_reach": OS_CONTAINED},
        "_contain": {"expose": [".pi"], "shadow": {}},
    },
    # Verified: --no-custom-instructions drops the instruction files, and
    # --deny-tool blocks the tools explicitly. Headless copilot also happens
    # to deny writes on its own, but "happens to" is not a mechanism — the
    # contract requires a declared one.
    "copilot": {
        # copilot's -p/--prompt takes the next argument as its prompt value,
        # so the prompt binds to the flag rather than trailing the command —
        # -p must be last in _base, and the isolation flags follow the
        # prompt. The old shape ["copilot", "-p", "--silent"] made -p
        # swallow --silent and left the prompt as a bare positional copilot
        # rejects. Verified against copilot --help: flags after the -p value
        # are parsed normally.
        "_base": ["copilot", "--silent", "-p"],
        "_prompt_follows_base": True,
        "tools_execution": ["--deny-tool=write", "--deny-tool=shell"],
        "tools_reach": NOT_APPLICABLE,
        "skills": ["--deny-tool=write", "--deny-tool=shell"],
        "mcp": ["--deny-tool=write", "--deny-tool=shell"],
        "context": ["--no-custom-instructions"],
        "templates": ["--no-custom-instructions"],
        "session": [],
        # Grounded mode re-enables view,grep,glob tools, so read reach exists
        # again and OS containment is the only constraining mechanism.
        "_grounded": {"tools_reach": OS_CONTAINED},
        # ~/.copilot is rebuilt without hooks/: Copilot runs preToolUse hooks
        # fail-closed, and a user hook whose command lives outside the
        # sandbox (RTK's matcher-less `rtk hook copilot` in ~/.local/bin)
        # exits 127 there, so Copilot denies every view/grep/glob call. Hooks
        # defined inline in settings.json or by plugins still load.
        "_contain": {"expose": [], "shadow": {".copilot": ["hooks"]}},
    },
    # The adversary agent's "permission": "deny" genuinely blocks tools —
    # verified, it refused a canary write. But opencode reads
    # ~/.claude/CLAUDE.md as a global instruction fallback with no flag to
    # stop it (bisected 2026-08-31 by shadow-HOME removal), so the context
    # clause needs containment.
    "opencode": {
        "_base": [
            "opencode",
            "run",
            # Without it, opencode starts and uses its background service.
            "--standalone",
            "--auto",
            "--format",
            "json",
            "--agent",
            "adversary",
        ],
        "_model_flag": "-m",
        "_contain": {
            "expose": [".config", ".local", ".cache", ".opencode", ".bun"],
            "shadow": {},
        },
        # Grounded mode re-enables read/grep/glob, so the broad text-only
        # exposure would let an in-repo link reach ~/.local/share/opencode and
        # other private dirs. Narrow it here; the text-only builder and image
        # reviews keep the descriptor above (they have no runtime config).
        "_grounded": {
            "_contain": {
                "expose": [],
                "expose_ro": [".config/opencode"],
                "shadow": {},
                "hide_target": {
                    "patterns": [".env*", "*.env", "*.env.*"],
                    "except": ["*.env.example"],
                },
            }
        },
        "tools_execution": ["--agent", "adversary"],
        "tools_reach": OS_CONTAINED,
        "skills": ["--agent", "adversary"],
        "mcp": ["--agent", "adversary"],
        "context": OS_CONTAINED,
        "templates": OS_CONTAINED,
        "session": [],
    },
    # agy has no qualifying vendor mechanism for anything. Verified defeated:
    # --sandbox (confines writes to agy's artifacts dir but arbitrary file
    # read survives), a permissions {allow: [], deny: ["*"]} block, and a
    # top-level disabledTools list naming all 17 of its tools. It exposes no
    # tool-disable flag, so containment is its only qualifying path.
    "agy": {
        "_base": ["agy", "--print"],
        # agy's --print takes the next argument as its prompt value, so the
        # prompt binds to the flag rather than trailing the command. It says
        # so itself: "--print took --model as its prompt".
        "_prompt_follows_base": True,
        "_contain": {
            "expose": [".local", ".cache"],
            "shadow": {".gemini": ["GEMINI.md"]},
        },
        # Grounded mode re-enables read tools, so the broad text-only exposure
        # would let an in-repo link reach ~/.local/share and ~/.cache wholesale.
        # The dedicated grounded builder re-exposes only agy's resolved OAuth
        # files via expose_file and its resolved binary/install root via the
        # shared _backend_install_exposure; the whole .gemini shadow would also
        # expose past conversations.
        "_grounded": {
            "_contain": {
                "expose": [],
                "shadow": {},
                "hide_target": {
                    "patterns": [".env*", "*.env", "*.env.*"],
                    "except": ["*.env.example"],
                },
            }
        },
        "tools_execution": OS_CONTAINED,
        "tools_reach": OS_CONTAINED,
        "skills": OS_CONTAINED,
        "mcp": OS_CONTAINED,
        "context": OS_CONTAINED,
        "templates": OS_CONTAINED,
        "session": OS_CONTAINED,
    },
}


class IsolationError(RuntimeError):
    """A backend cannot be invoked because it does not meet the contract.

    Distinct from BackendError, which means an eligible backend was tried and
    failed. This one means it is never tried at all: a capability failure, not
    a liveness failure, and never a fallback target.
    """


@functools.cache
def containment_available() -> bool:
    """Whether OS containment can actually be established on this host.

    Checked by doing it, not by inspecting the platform: `unshare` exists on
    a host whose kernel may still refuse unprivileged user namespaces. The
    full bind preflight uses the backend's real containment wrapper.

    Cached: the answer cannot change within a process, and probing on every
    backend call would put a subprocess spawn in front of every critique.
    """
    if shutil.which("unshare") is None or shutil.which("mount") is None:
        return False
    try:
        probe = subprocess.run(
            ["unshare", "-Urm", "--map-root-user", "true"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


def containment_preflight(
    backend: str, mode: str = "text-only", target_dir: Path | None = None
) -> str | None:
    """Run the real containment wrapper with ``true`` before backend dispatch."""
    target = str(target_dir.resolve()) if target_dir is not None else None
    return _cached_containment_preflight(backend, mode, target)


def _preflight_command(
    backend: str, mode: str, target: str | None
) -> tuple[list[str] | None, str | None]:
    """Build the containment preflight command after its local checks.

    Runs the local validation (auth exposure resolution, the target's
    ``no_egress`` marker, wrapper arguments) without spawning ``unshare``, so an
    uncontainable host still reports a local refusal such as a malformed guard
    marker. Returns ``(command, problem)``: with an OS containment clause
    exactly one side is set; a backend with no such clause returns
    ``(None, None)``.
    """
    spec = BACKEND_ISOLATION.get(backend)
    if spec is None:
        return None, "no isolation descriptor"
    effective = _effective_spec(spec, mode)
    if not any(effective[c] is OS_CONTAINED for c in ISOLATION_CLAUSES):
        return None, None
    contain = effective.get("_contain", {})
    if not isinstance(contain, dict):
        contain = {}
    contain = dict(contain)
    # Build the containment wrapper directly around `true`: using
    # build_isolated_command would also resolve the backend command and build
    # codex's credential shim. Only wrapper configuration is replicated here; the
    # bind operations themselves always come from _CONTAINMENT_SCRIPT.
    wrapper_backend = (
        backend
        if backend in {"pi", "copilot"}
        or (backend == "opencode" and mode == "grounded")
        else None
    )
    expose_ro_extra: list[str] | None = None
    if backend == "opencode" and mode == "grounded":
        try:
            contain["expose_file"] = _opencode_auth_exposure()
        except IsolationError as exc:
            return None, str(exc)
    if backend == "agy" and mode == "grounded":
        try:
            contain["expose_file"] = _agy_grounded_exposure()
        except IsolationError as exc:
            return None, str(exc)
        _, expose_ro_extra = _backend_install_exposure("agy")
    if backend == "codex" and mode == "grounded":
        auth_json = _codex_auth_json_realpath(_codex_real_home())
        try:
            exposure = (
                _auth_exposure(auth_json, "codex") if auth_json is not None else None
            )
        except IsolationError as exc:
            return None, str(exc)
        contain["expose"] = []
        contain["expose_file"] = [exposure] if exposure is not None else []
        _, expose_ro_extra = _backend_install_exposure(backend)
    try:
        cmd = _wrap_in_containment(
            ["true"],
            contain,
            target_dir=Path(target) if target is not None else None,
            mode=mode,
            backend=wrapper_backend,
            expose_ro_extra=expose_ro_extra,
            preflight=True,
        )
    except IsolationError as exc:
        return None, str(exc)
    return cmd, None


@functools.cache
def _cached_containment_preflight(
    backend: str, mode: str, target: str | None
) -> str | None:
    cmd, problem = _preflight_command(backend, mode, target)
    if problem is not None:
        return problem
    if cmd is None:
        return None
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"containment preflight could not run: {exc}"
    if result.returncode == 0:
        return None
    detail = result.stderr.strip() or result.stdout.strip()
    return detail or f"containment preflight exited {result.returncode}"


# A vendor daemon already listening holds session state that neither a CLI
# flag nor a $HOME tmpfs can reach: the flags configure the client, and the
# state lives in a process nobody in this repo started. Raised during the
# 2026-08-31 critique as a leak path both isolation mechanisms miss.
#
# Detected by looking for a listening socket owned by the backend's own
# binary, not by probing a fixed port: `opencode serve --port` defaults to 0,
# i.e. the kernel picks an ephemeral port, so any hardcoded port number would
# be wrong nearly always and would report "no daemon" while one is running.
#
# A grounded review's own client runs `--standalone`, which starts a private
# `serve --stdio` server that also listens on 127.0.0.1 for its lifetime and
# serves only that one client. It holds no shared state, so a listener whose
# command line carries `--stdio` is not a daemon; counting it made concurrent
# opencode reviews refuse each other. A listener whose pid or command line
# cannot be read still counts, so the check stays fail-closed. The pid comes
# from the owner field of `ss -p`'s line listing (no structured form exists);
# an owner field that does not match counts as a daemon.
#
# Any plain opencode command starts that service (`opencode serve --service`),
# so the operator's own opencode use keeps one running. A grounded review still
# runs beside it: its client passes `--standalone`, and its sandbox blanks $HOME
# down to opencode's config and auth.json, hiding the service's address file
# (~/.local/state/opencode) and session database (~/.local/share/opencode).
# Probed live against opencode 2.6.6: the grounded client opened no connection
# to the service and only a private database. Text-only exposes ~/.local, so it
# stays refused. The exemption lapses when XDG_DATA_HOME or XDG_STATE_HOME move
# those directories outside the blanked $HOME. It assumes the review target is
# a repository, not $HOME or ~/.local, whose bind would show them again.
# Widening the grounded sandbox or dropping `--standalone` voids it, which a
# test pins.
_DAEMON_BACKENDS: frozenset[str] = frozenset({"opencode"})
# Modes in which a backend in _DAEMON_BACKENDS is isolated from its daemon. A
# daemon backend not listed here is refused in every mode.
_DAEMON_ISOLATED_MODES: dict[str, frozenset[str]] = {
    "opencode": frozenset({"grounded"})
}
_PRIVATE_SERVER_FLAG: str = "--stdio"
_DAEMON_LISTENING_REASON: str = (
    "a vendor daemon is already listening, which can hold session state "
    "that neither the isolation flags nor the $HOME sandbox can reach — "
    "refusing the `session` clause. Stop it and retry."
)


def daemon_listening(backend: str) -> bool:
    """Whether a daemon belonging to ``backend`` currently holds a listening
    socket.

    A review's own private ``serve --stdio`` server is not a daemon (see the
    comment above ``_DAEMON_BACKENDS``); a listener whose pid or command line
    cannot be read counts as one.

    Returns False when the socket tooling is unavailable rather than guessing:
    a false "no daemon" here is caught by the session-clause refusal only if
    the daemon is real, so the honest failure mode is to under-report and let
    the live canary tier catch it, not to fabricate certainty.
    """
    if backend not in _DAEMON_BACKENDS:
        return False
    if shutil.which("ss") is None:
        return False
    try:
        listing = subprocess.run(
            ["ss", "-lptn"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if listing.returncode != 0:
        return f'"{backend}"' in listing.stdout
    owner = re.compile(rf'\("{re.escape(backend)}",pid=(\d+),')
    for line in listing.stdout.splitlines():
        if f'"{backend}"' not in line:
            continue
        pids = [int(pid) for pid in owner.findall(line)]
        if not pids:
            return True
        for pid in pids:
            argv = _process_argv(pid)
            if argv is None or _PRIVATE_SERVER_FLAG not in argv:
                return True
    return False


def _daemon_blocks(backend: str, mode: str) -> bool:
    """Whether a listening daemon refuses ``backend`` in ``mode``.

    See the comment above ``_DAEMON_BACKENDS`` for why a listed mode is exempt
    and when that exemption lapses.
    """
    relocated = any(os.environ.get(v) for v in ("XDG_DATA_HOME", "XDG_STATE_HOME"))
    if mode in _DAEMON_ISOLATED_MODES.get(backend, frozenset()) and not relocated:
        return False
    return daemon_listening(backend)


def _process_argv(pid: int) -> list[str] | None:
    """The command line of process ``pid``, or None when it cannot be read."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    if not raw:
        return None
    return raw.rstrip(b"\0").decode(errors="replace").split("\0")


def _uncovered_clauses(spec: dict[str, object]) -> list[str]:
    return [clause for clause in ISOLATION_CLAUSES if clause not in spec]


def _effective_spec(spec: dict[str, object], mode: str) -> dict[str, object]:
    """The per-mode view of a descriptor's contract clauses.

    The static descriptor states each clause's mechanism for the default
    (text-only) mode. A backend that re-enables tools in grounded mode has
    different reach there, so its descriptor carries a ``_grounded`` dict of
    clause overrides applied only when ``mode == "grounded"``. The grounded
    builder branches must be checked against this effective view rather than
    the static one, or they bypass the reach clause exactly as they did before
    (measured 2026-09-30: grounded codex read a canary outside ``--dir``).
    """
    if mode == "grounded":
        overrides = spec.get("_grounded")
        if isinstance(overrides, dict):
            merged = dict(spec)
            merged.update(overrides)
            return merged
    return spec


def _opencode_grounded_permissions(
    target_dir: Path | None,
) -> list[dict[str, str]]:
    """Build ordered allowlist permission rules for ``grounded_adversary``.

    Notes on upstream OpenCode v2.4.4 behavior (verified live):
    - ``GrepTool`` enforces ``external_directory`` on directory/traversal ``path``
      inputs, while evaluating ``"grep"`` permission on search pattern rather than
      filename rules. The contained workspace redacts ``.env*``/``*.env`` files, so
      a grep for their contents finds nothing even though the tool is allowed.
    - ``read`` checks ``external_directory`` on the requested path, not resolved
      symlinks inside the target directory.
    - Enterprise managed settings load after inline ``OPENCODE_CONFIG_CONTENT``;
      post-run ``_raise_on_tool_use`` remains active as defense-in-depth.
    """
    rules: list[dict[str, str]] = [
        {"action": "*", "resource": "*", "effect": "deny"},
        {"action": "read", "resource": "*", "effect": "allow"},
        {"action": "read", "resource": "*.env", "effect": "deny"},
        {"action": "read", "resource": "*.env.*", "effect": "deny"},
        {"action": "read", "resource": "*.env.example", "effect": "allow"},
        {"action": "grep", "resource": "*", "effect": "allow"},
        {"action": "glob", "resource": "*", "effect": "allow"},
    ]
    resolved_target = (target_dir or Path.cwd()).resolve()
    real_home = Path.home().resolve()
    target_str = str(resolved_target)
    # Leave out external_directory outside $HOME or on OpenCode glob/variable chars:
    # omitting narrows reach cleanly without introducing an error path.
    if (
        resolved_target != real_home
        and resolved_target.is_relative_to(real_home)
        and not any(ch in target_str for ch in ("*", "?", "\\", "{", "}"))
    ):
        rules.append(
            {
                "action": "external_directory",
                "resource": target_str,
                "effect": "allow",
            }
        )
        rules.append(
            {
                "action": "external_directory",
                "resource": f"{target_str}/**",
                "effect": "allow",
            }
        )
    return rules


def isolated_command_env(
    backend: str,
    *,
    mode: str = "text-only",
    target_dir: Path | None = None,
) -> dict[str, str]:
    """Return runtime environment overrides required for ``build_isolated_command``.

    Only ``opencode`` in ``mode="grounded"`` requires runtime environment injection
    (transmitting the ``OPENCODE_CONFIG_CONTENT`` policy via subprocess ``env``
    rather than outer ``unshare`` argv). Returns ``{}`` for all other modes and
    backends.
    """
    if backend != "opencode" or mode != "grounded":
        return {}
    # Always replaces an inherited OPENCODE_CONFIG_CONTENT so caller settings
    # cannot widen grounded_adversary's tools; keeps on-disk model and prompt.
    payload = {
        "agents": {
            "grounded_adversary": {
                "mode": "all",
                "hidden": False,
                "permissions": _opencode_grounded_permissions(target_dir),
            }
        }
    }
    return {"OPENCODE_CONFIG_CONTENT": json.dumps(payload, separators=(",", ":"))}


def build_isolated_command(
    backend: str,
    prompt: str,
    *,
    model: str | None = None,
    mode: str = "text-only",
    target_dir: Path | None = None,
    images: list[str] | None = None,
    expose_ro_extra: list[str] | None = None,
    codex_effort: str | None = None,
) -> list[str]:
    """Build the only command any caller may run for ``backend``.

    ``codex_effort`` sets codex's reasoning effort. ``--ignore-user-config``
    drops the user's own setting, so without it codex uses the model's default.

    In ``mode="grounded"``, code exploration tools are allowed
    read-only access to ``target_dir`` (or cwd), while file writes are strictly
    prevented; a target repo's declared ``no_egress`` files are blanked in every
    view and a malformed marker raises IsolationError. In ``mode="text-only"``
    (default), all tools and filesystem access are disabled.

    Refuses rather than degrading: an incomplete descriptor, an unknown
    backend, or a containment-dependent backend on a host that cannot contain
    all raise IsolationError.

    Raises:
        IsolationError: naming the backend and the specific unmet clause.
    """
    spec = BACKEND_ISOLATION.get(backend)
    if spec is None:
        raise IsolationError(
            f"{backend}: no isolation descriptor — every backend must declare "
            f"a mechanism for each of {', '.join(ISOLATION_CLAUSES)} before it "
            "can be invoked"
        )

    uncovered = _uncovered_clauses(spec)
    if uncovered:
        raise IsolationError(
            f"{backend}: isolation descriptor does not cover "
            f"{', '.join(uncovered)} — refusing to build an unisolated command"
        )

    if _daemon_blocks(backend, mode):
        raise IsolationError(f"{backend}: {_DAEMON_LISTENING_REASON}")

    effective = _effective_spec(spec, mode)
    contained = [c for c in ISOLATION_CLAUSES if effective[c] is OS_CONTAINED]
    if contained and not containment_available():
        raise IsolationError(
            f"{backend}: clause(s) {', '.join(contained)} can only be satisfied "
            "by OS containment, which is unavailable on this host"
        )

    img_argv: list[str] = []
    if images:
        if mode != "text-only":
            raise IsolationError(
                f"{backend}: image input is text-only; grounded mode cannot "
                "attach images"
            )
        spec_img = BACKEND_IMAGE_INPUT.get(backend)
        if spec_img is None:
            raise IsolationError(
                f"{backend}: cannot accept image input — no headless image flag"
            )
        img_argv = image_argv(backend, images)
        img_before_prompt = bool(spec_img["before_prompt"])
    else:
        img_before_prompt = False

    if backend == "codex":
        if _codex_uses_keyring(_codex_real_home()):
            raise IsolationError(
                "codex: the keyring credential store "
                '(cli_auth_credentials_store="keyring") cannot be preserved — '
                "the shadow home drops config.toml and changes CODEX_HOME, "
                "which keyring derives its lookup key from; use file auth "
                "(auth.json) or API-key auth"
            )
        _sweep_stale_codex_homes()
        effort_argv = (
            ["-c", f"model_reasoning_effort={codex_effort}"] if codex_effort else []
        )
        if mode == "grounded":
            # containment ∘ shim ∘ codex. The shadow CODEX_HOME drops the
            # global instruction files codex has no flag for; resolve the
            # codex executable, its install tree, and the real auth.json up
            # front because the shim's cmd[0] is /bin/sh, not the backend, and
            # a symlinked auth.json must resolve to its final target.
            real_home = _codex_real_home()
            auth_json = _codex_auth_json_realpath(real_home)
            contain = dict(spec.get("_contain", {}))
            exposure = (
                _auth_exposure(auth_json, "codex") if auth_json is not None else None
            )
            contain["expose"] = []
            contain["expose_file"] = [exposure] if exposure is not None else []
            invoke_path, install_ro = _backend_install_exposure("codex")
            cmd = [
                invoke_path or "codex",
                "exec",
                "--color",
                "never",
                "--ephemeral",
                "--skip-git-repo-check",
                "-s",
                "read-only",
                "--ignore-rules",
                "--ignore-user-config",
                "-c",
                "project_doc_max_bytes=0",
            ]
            if target_dir and not contained:
                # -C sets codex's working dir; under containment the wrapper
                # already cd's into the target ($H/.so-workspace), so -C is
                # redundant and harmful when the raw path is blanked (a /tmp
                # target is hidden once /tmp is blanked). Drop it there.
                cmd += ["-C", str(target_dir)]
            if model:
                cmd += ["-m", model]
            cmd += effort_argv
            cmd.append(prompt)
            cmd = _wrap_codex_in_shim(cmd, auth_json=auth_json, tmp_root="/tmp")
            if contained:
                cmd = _wrap_in_containment(
                    cmd,
                    contain,
                    target_dir=target_dir,
                    mode=mode,
                    expose_ro_extra=install_ro,
                )
            return cmd
        cmd = [
            "codex",
            "exec",
            "--color",
            "never",
            "--ephemeral",
            "--skip-git-repo-check",
            "--ignore-rules",
            "--ignore-user-config",
            "--disable",
            "shell_tool",
            "-c",
            "project_doc_max_bytes=0",
        ]
        if model:
            cmd += ["-m", model]
        cmd += effort_argv
        if img_argv:
            cmd += img_argv
        cmd.append(prompt)
        return _wrap_codex_in_shim(
            cmd,
            auth_json=_codex_auth_json_realpath(_codex_real_home()),
            tmp_root=tempfile.gettempdir(),
        )

    if backend == "pi" and mode == "grounded":
        cmd = [
            "pi",
            "-p",
            "--no-session",
            "--no-context-files",
            "--no-prompt-templates",
            "--no-extensions",
            "--no-skills",
            "--tools",
            "read,grep,find,ls",
        ]
        if model:
            cmd += ["--provider", "opencode-go", "--model", model]
        cmd.append(prompt)
        if contained:
            cmd = _wrap_in_containment(
                cmd,
                spec.get("_contain", {}),
                target_dir=target_dir,
                mode=mode,
                backend=backend,
            )
        return cmd

    if backend == "copilot" and mode == "grounded":
        cmd = [
            "copilot",
            "--silent",
            "-p",
            prompt,
            "--no-custom-instructions",
            "--available-tools",
            "view,grep,glob",
            "--allow-tool=view",
            "--allow-tool=grep",
            "--allow-tool=glob",
            "--deny-tool=write",
            "--deny-tool=shell",
        ]
        if contained:
            target = (target_dir or Path.cwd()).resolve()
            # /tmp is blanked in the sandbox, and Copilot exits 1 on a
            # missing --add-dir.
            if not target.is_relative_to("/tmp"):
                cmd += ["--add-dir", str(target)]
        if model:
            cmd += ["--model", model]
        if contained:
            cmd = _wrap_in_containment(
                cmd,
                spec.get("_contain", {}),
                target_dir=target_dir,
                mode=mode,
                backend=backend,
            )
        return cmd

    if backend == "opencode" and mode == "grounded":
        cmd = [
            "opencode",
            "run",
            "--standalone",
            "--auto",
            "--format",
            "json",
            "--agent",
            "grounded_adversary",
        ]
        if model:
            cmd += ["-m", model]
        cmd.append(prompt)
        if contained:
            contain = dict(effective.get("_contain", {}))  # type: ignore[arg-type]
            contain["expose_file"] = _opencode_auth_exposure()
            cmd = _wrap_in_containment(
                cmd,
                contain,
                target_dir=target_dir,
                mode=mode,
                backend=backend,
            )
        return cmd

    if backend == "agy" and mode == "grounded":
        # Same shape as opencode's grounded branch: narrow effective descriptor,
        # resolved credentials as single-file exposures, resolved binary and its
        # narrow install root from the shared resolver. The static text-only
        # path below is untouched.
        invoke, ro = _backend_install_exposure("agy")
        if invoke is None:
            raise IsolationError(
                "agy: executable not found on PATH; refusing to run a bare "
                "name under grounded containment"
            )
        cmd = [invoke, "--print", prompt]
        if model:
            cmd += ["--model", model]
        contain = dict(effective.get("_contain", {}))  # type: ignore[arg-type]
        contain["expose_file"] = _agy_grounded_exposure()
        cmd = _wrap_in_containment(
            cmd,
            contain,
            target_dir=target_dir,
            mode=mode,
            expose_ro_extra=ro,
        )
        return cmd

    cmd = list(spec["_base"])  # type: ignore[arg-type]
    if spec.get("_prompt_follows_base"):
        cmd.append(prompt)
    for clause in ISOLATION_CLAUSES:
        mechanism = spec[clause]
        if mechanism is OS_CONTAINED or mechanism is NOT_APPLICABLE:
            continue
        for flag in mechanism:  # type: ignore[union-attr]
            if flag not in cmd:
                cmd.append(flag)
    if model:
        provider = spec.get("_provider")
        if provider is not None:
            # pi's --provider requires --model, so the two are emitted as a
            # pair; other backends have no _provider and append --model alone.
            cmd += [
                "--provider",
                str(provider),
                str(spec.get("_model_flag", "--model")),
                model,
            ]
        else:
            cmd += [str(spec.get("_model_flag", "--model")), model]
    if not spec.get("_prompt_follows_base"):
        cmd.append(prompt)
    # Image argv insertion. pi's @file is a positional and must precede the
    # prompt; copilot's --attachment and opencode's --file are flags that bind
    # or greedily consume the following argument, so they go after the prompt.
    if img_argv:
        if img_before_prompt:
            prompt_idx = cmd.index(prompt)
            cmd[prompt_idx:prompt_idx] = img_argv
        else:
            cmd += img_argv

    if contained:
        cmd = _wrap_in_containment(
            cmd,
            spec.get("_contain", {}),
            target_dir=target_dir,
            mode=mode,  # type: ignore[arg-type]
            expose_ro_extra=expose_ro_extra,
        )
    return cmd


_CONTAINMENT_SCRIPT = r"""set -euf
# -f (noglob): the exposure lists are literal paths — a glob character in a
# credential path must not expand into unrelated files.
H="$SB_HOME"
# Stage under /tmp, which is masked last: an inherited TMPDIR outside HOME
# and /tmp would leave the unredacted staged target visible to the reviewer.
STAGE="$(mktemp -d /tmp/so-stage.XXXXXX)"

bind_mount() {
    if ! mount --rbind "$1" "$2"; then
        printf 'containment preflight failed: bind source=%s destination=%s\n' "$1" "$2" >&2
        exit 70
    fi
}
# The observed util-linux 2.39.3 remount path applies ro=recursive only to the
# top mount. Use mount_setattr with AT_RECURSIVE for the full mount tree.
# SB_PYTHON is resolved by the wrapper, and each call happens before $HOME or
# /tmp is replaced so the interpreter and staged source remain reachable.
remount_readonly() {
    if ! "$SB_PYTHON" - "$1" <<'PY'
import ctypes
import os
import platform
import sys

syscall_number = {
    "x86_64": 442,
    "amd64": 442,
    "aarch64": 442,
    "arm64": 442,
    "riscv64": 442,
    "ppc64": 442,
    "ppc64le": 442,
    "s390x": 442,
}.get(platform.machine().lower())
if syscall_number is None:
    print(f"mount_setattr unsupported on {platform.machine()}", file=sys.stderr)
    raise SystemExit(1)

class MountAttr(ctypes.Structure):
    _fields_ = [
        ("attr_set", ctypes.c_uint64),
        ("attr_clr", ctypes.c_uint64),
        ("propagation", ctypes.c_uint64),
        ("userns_fd", ctypes.c_uint64),
    ]

attr = MountAttr(1, 0, 0, 0)  # MOUNT_ATTR_RDONLY
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
result = libc.syscall(
    syscall_number,
    ctypes.c_int(-100),  # AT_FDCWD
    ctypes.c_char_p(os.fsencode(sys.argv[1])),
    ctypes.c_uint(0x8000),  # AT_RECURSIVE
    ctypes.byref(attr),
    ctypes.c_size_t(ctypes.sizeof(attr)),
)
if result != 0:
    err = ctypes.get_errno()
    print(f"mount_setattr failed: {os.strerror(err)}", file=sys.stderr)
    raise SystemExit(1)
PY
    then
        printf 'containment preflight failed: read-only remount path=%s\n' "$1" >&2
        exit 70
    fi
}
mount_tmpfs() {
    if ! mount -t tmpfs tmpfs "$1"; then
        printf 'containment preflight failed: tmpfs mount path=%s\n' "$1" >&2
        exit 70
    fi
}
hide_view_file() {
    if [ -e "$1/$2" ]; then
        mount --bind "$STAGE/blank" "$1/$2" || exit 70
    fi
}

# Stage every bind source BEFORE the tmpfs goes over $HOME. Mount order is
# load-bearing: a tmpfs mounted first hides the very directories the later
# binds read from, which presents as the backend binary vanishing rather
# than as a mount error.
i=0
for src in $SB_EXPOSE; do
    if [ -e "$H/$src" ]; then
        mkdir -p "$STAGE/e$i"
        bind_mount "$H/$src" "$STAGE/e$i"
    fi
    i=$((i + 1))
done
j=0
for src in $SB_EXPOSE_RO; do
    if [ -e "$H/$src" ]; then
        mkdir -p "$STAGE/r$j"
        bind_mount "$H/$src" "$STAGE/r$j"
        remount_readonly "$STAGE/r$j"
    fi
    j=$((j + 1))
done
# Single-file exposures (codex's resolved auth.json): stage into a *file*
# mount point so it can be re-bound into place after the $HOME tmpfs.
k=0
for src in $SB_EXPOSE_FILE; do
    if [ -f "$H/$src" ]; then
        touch "$STAGE/f$k"
        bind_mount "$H/$src" "$STAGE/f$k"
    fi
    k=$((k + 1))
done
if [ -n "$SB_SHADOW_DIR" ] && [ -d "$H/$SB_SHADOW_DIR" ]; then
    mkdir -p "$STAGE/real"
    bind_mount "$H/$SB_SHADOW_DIR" "$STAGE/real"
fi
if [ -n "${SB_TARGET_DIR:-}" ] && [ -d "$SB_TARGET_DIR" ]; then
    mkdir -p "$STAGE/target"
    bind_mount "$SB_TARGET_DIR" "$STAGE/target"
    remount_readonly "$STAGE/target"
fi

if [ "${SB_PREFLIGHT:-0}" = 1 ]; then
    mkdir -p "$STAGE/probe-source/nested" "$STAGE/probe-expose"
    mount_tmpfs "$STAGE/probe-source/nested"
    bind_mount "$STAGE/probe-source" "$STAGE/probe-expose"
    remount_readonly "$STAGE/probe-expose"
    if touch "$STAGE/probe-expose/nested/write-probe" 2>/dev/null; then
        printf 'containment preflight failed: recursive read-only attribute left nested mount writable path=%s\n' "$STAGE/probe-expose" >&2
        exit 70
    fi
fi

# The blank file is made read-only before $HOME is blanked: a bind mount keeps
# its source's flag, and remount_readonly needs $SB_PYTHON, which may be under $HOME.
if [ -d "$STAGE/target" ] && { [ -n "${SB_TARGET_HIDE:-}" ] || [ -n "${SB_TARGET_HIDE_GLOBS:-}" ]; }; then
    printf '' > "$STAGE/blank" || exit 70
    bind_mount "$STAGE/blank" "$STAGE/blank"
    remount_readonly "$STAGE/blank"
fi

mount_tmpfs "$H"

i=0
for src in $SB_EXPOSE; do
    if [ -e "$STAGE/e$i" ]; then
        mkdir -p "$H/$src"
        bind_mount "$STAGE/e$i" "$H/$src"
    fi
    i=$((i + 1))
done

# Read-only exposures were marked recursively read-only while staged, before
# $HOME is replaced. Recursive bind preserves those attributes here.
j=0
for src in $SB_EXPOSE_RO; do
    if [ -e "$STAGE/r$j" ]; then
        mkdir -p "$H/$src"
        bind_mount "$STAGE/r$j" "$H/$src"
    fi
    j=$((j + 1))
done

# Rebind single-file exposures: recreate the parent chain and bind the file
# at its real path, so the shim's symlink to it resolves. Writable, so a codex
# token refresh writes through to the real file (same inode).
k=0
for src in $SB_EXPOSE_FILE; do
    if [ -e "$STAGE/f$k" ]; then
        mkdir -p "$(dirname "$H/$src")"
        touch "$H/$src"
        bind_mount "$STAGE/f$k" "$H/$src"
    fi
    k=$((k + 1))
done

# Rebuild the shadowed directory entry by entry, omitting the named ones.
# Bind each entry rather than symlinking it: a symlink pointing back into
# $H/<dir> would resolve to this very directory once it is mounted, and the
# backend fails with ELOOP instead of anything legible.
if [ -d "$STAGE/real" ]; then
    mkdir -p "$H/$SB_SHADOW_DIR"
    for entry in $(ls -A "$STAGE/real"); do
        skip=0
        for omit in $SB_SHADOW_OMIT; do
            [ "$entry" = "$omit" ] && skip=1
        done
        [ "$skip" = "1" ] && continue
        # A symlink entry is recreated with its own target, as the whole-dir
        # bind would show it: binding it instead follows the link, and a link
        # into the now-hidden rest of $HOME has no source left to bind.
        if [ -L "$STAGE/real/$entry" ]; then
            ln -s "$(readlink "$STAGE/real/$entry")" "$H/$SB_SHADOW_DIR/$entry"
            continue
        fi
        if [ -d "$STAGE/real/$entry" ]; then
            mkdir -p "$H/$SB_SHADOW_DIR/$entry"
        else
            : > "$H/$SB_SHADOW_DIR/$entry"
        fi
        bind_mount "$STAGE/real/$entry" "$H/$SB_SHADOW_DIR/$entry"
    done
fi

if [ -d "$STAGE/target" ]; then
    mkdir -p "$H/.so-workspace"
    bind_mount "$STAGE/target" "$H/.so-workspace"
fi

# Bind the target at its real absolute path too (for targets under $HOME), so
# a plan that cites an absolute worktree path still resolves. Recreate only
# the parent chain on the tmpfs; nothing else under $HOME is exposed. The
# builder only sets SB_BIND_TARGET_REAL when the target is not already inside
# a re-exposed directory (whose full-directory bind already makes the real
# path visible). A target under /tmp is deliberately NOT re-bound: /tmp is
# blanked below and the workspace bind above is its only exposure (a target
# under /tmp is in the documented hidden set).
if [ -d "$STAGE/target" ] && [ -n "${SB_TARGET_DIR:-}" ] && [ -n "${SB_BIND_TARGET_REAL:-}" ]; then
    case "$SB_TARGET_DIR" in
        "$H"/*)
            mkdir -p "$SB_TARGET_DIR"
            bind_mount "$STAGE/target" "$SB_TARGET_DIR"
            ;;
    esac
fi

# Content redaction for grounded reviewers. GrepTool checks its permission
# against the search pattern, not the filename, so a filename deny cannot stop
# grep printing a .env file or a repo's declared no_egress file. Bind an empty
# file over every matching regular file in the workspace view and at the target's
# real path, even when the wrapper did not bind the target there; the real repo
# is untouched. no_egress globs travel as one
# newline-delimited value and are matched with POSIX case against the
# repo-relative path, so no per-file list can exceed an argument-size limit.
# This runs before /tmp is blanked because STAGE lives there.
if [ -d "$STAGE/target" ] && { [ -n "${SB_TARGET_HIDE:-}" ] || [ -n "${SB_TARGET_HIDE_GLOBS:-}" ]; }; then
    find "$STAGE/target" -type f -print > "$STAGE/hide-list"
    printf '%s\n' "${SB_TARGET_HIDE_GLOBS:-}" > "$STAGE/hide-globs"
    while IFS= read -r f; do
        [ -n "$f" ] || continue
        rel=${f#"$STAGE/target"/}
        base=${rel##*/}
        hidden=0
        for pat in ${SB_TARGET_HIDE:-}; do
            case "$base" in
                $pat) hidden=1 ;;
            esac
        done
        for pat in ${SB_TARGET_HIDE_EXCEPT:-}; do
            case "$base" in
                $pat) hidden=0 ;;
            esac
        done
        if [ "$hidden" != 1 ] && [ -n "${SB_TARGET_HIDE_GLOBS:-}" ]; then
            full_rel=$rel
            if [ -n "${SB_TARGET_HIDE_PREFIX:-}" ]; then full_rel="$SB_TARGET_HIDE_PREFIX/$rel"; fi
            while IFS= read -r pat; do
                [ -n "$pat" ] || continue
                case "$full_rel" in
                    $pat) hidden=1 ;;
                esac
            done < "$STAGE/hide-globs"
        fi
        [ "$hidden" = 1 ] || continue
        hide_view_file "$H/.so-workspace" "$rel"
        if [ -n "${SB_TARGET_DIR:-}" ]; then
            hide_view_file "$SB_TARGET_DIR" "$rel"
        fi
    done < "$STAGE/hide-list"
fi

# Blank /tmp and land in the target directory (or empty cwd). $HOME alone is not
# the user's data: scratch files, worktrees and anything the caller happens to
# be sitting in are all reachable otherwise.
mount_tmpfs /tmp
if [ -d "$H/.so-workspace" ]; then
    cd "$H/.so-workspace"
else
    mkdir -p /tmp/cwd
    cd /tmp/cwd
fi

exec "$@"
"""

# A POSIX sh script that runs codex with CODEX_HOME pointed at a fresh temp
# dir holding only a symlink to the real auth.json. codex has no flag to drop
# $CODEX_HOME/AGENTS.md, so the only way to keep the user's global instruction
# files out of context is to give codex a home that does not contain them. The
# inner command runs as a child (not exec) so the EXIT trap fires and the temp
# dir is removed on every exit except SIGKILL, which the stale sweep covers.
# Env contract: SO_AUTH_JSON (the fully-resolved real path of the auth.json to
# symlink, set only when it exists) and SO_SHIM_TMP (the temp root for
# mktemp), both set by the caller.
_CODEX_HOME_SHIM = r"""set -eu
SO_TMP="$(mktemp -d "$SO_SHIM_TMP/so-codex-home.XXXXXX")"
on_exit() {
    rc=$?
    rm -rf "$SO_TMP"
    exit "$rc"
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
chmod 700 "$SO_TMP"
: > "$SO_TMP/.so-codex-shim"
if [ -n "${SO_AUTH_JSON:-}" ] && [ -e "$SO_AUTH_JSON" ]; then
    ln -s "$SO_AUTH_JSON" "$SO_TMP/auth.json"
fi
CODEX_HOME="$SO_TMP" "$@"
"""


def _script_interpreter(script: Path) -> Path | None:
    """Resolve the interpreter a script's shebang names, or None.

    A script backend (``#!/usr/bin/env node`` / ``#!/path/to/python``) needs its
    interpreter to survive the $HOME tmpfs when that interpreter itself lives
    under $HOME. Returns the resolved interpreter path when there is one and it
    can be located; None for a non-script (native binary) or an unresolvable
    shebang.
    """
    try:
        with script.open("rb") as fh:
            head = fh.read(256)
    except OSError:
        return None
    if not head.startswith(b"#!"):
        return None
    line = head.splitlines()[0][2:].decode("utf-8", errors="replace").strip()
    parts = line.split()
    if not parts:
        return None
    interp = parts[0]
    if interp == "env" or interp.endswith("/env"):
        # "#!/usr/bin/env node" — the interpreter is the next token, found via
        # PATH.
        if len(parts) < 2:
            return None
        found = shutil.which(parts[1])
        return Path(found) if found else None
    if interp.startswith("/"):
        return Path(interp)
    return None


def _opencode_auth_exposure() -> list[str]:
    """HOME-relative opencode auth file to re-expose, or an empty list.

    ``XDG_DATA_HOME`` decides where opencode keeps auth.json (default
    ``~/.local/share``); resolution, whitespace and /tmp refusals are shared
    with codex via ``_auth_exposure``.
    """
    home = Path(os.path.expanduser("~")).resolve()
    data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
    auth = data / "opencode" / "auth.json"
    if not auth.is_file():
        return []
    exposure = _auth_exposure(auth, "opencode")
    return [exposure] if exposure is not None else []


def _agy_grounded_exposure() -> list[str]:
    """HOME-relative agy OAuth files to re-expose in grounded mode.

    Reuses ``_auth_exposure`` for resolution and its whitespace/tmp refusals.
    A symlinked credential is refused: the wrapper binds only the resolved path,
    so agy's lexical lookup path would be missing once the .gemini shadow is
    dropped in grounded mode.
    """
    home = Path(os.path.expanduser("~")).resolve()
    gemini = home / ".gemini"
    candidates = (
        gemini / "oauth_creds.json",
        gemini / "antigravity-cli" / "antigravity-oauth-token",
    )
    exposures: list[str] = []
    for candidate in candidates:
        if not candidate.is_file():
            continue
        if candidate.is_symlink():
            raise IsolationError(
                f"agy: credential {candidate} is a symlink; grounded "
                "containment cannot preserve its lookup path"
            )
        exposure = _auth_exposure(candidate, "agy")
        if exposure is not None and exposure not in exposures:
            exposures.append(exposure)
    return exposures


def _backend_install_exposure(backend: str) -> tuple[str | None, list[str]]:
    """Resolve a backend to ``(invoke_path, read-only exposures)``.

    ``invoke_path`` is the absolute resolved path of the backend's executable:
    invoking it directly removes any need to expose the PATH-entry symlink farm
    (``~/.npm-global/bin`` and friends). ``read-only exposures`` are the
    narrowest $HOME-relative paths that make the backend run — the install root
    (for an npm package, the package directory found by walking up to its
    ``package.json``; otherwise the binary's own directory) and, for a script,
    its interpreter's own directory when that also resolves under $HOME.

    Never a whole top-level dir: a backend under ``~/.local`` must not drag in
    ``~/.local/share`` or ``~/.local/state`` wholesale (they hold signal-cli
    keys, pki, and toolkit state on this host). Returns ``(None, [])`` when the
    backend is not on PATH.
    """
    exe = shutil.which(backend)
    if not exe:
        return None, []
    home = Path(os.path.expanduser("~")).resolve()

    resolved = Path(exe)
    with suppress(OSError, RuntimeError):
        resolved = resolved.resolve()

    exposures: list[str] = []

    def _add(path: Path) -> None:
        try:
            rel = str(path.resolve().relative_to(home))
        except (ValueError, OSError, RuntimeError):
            return
        if rel and rel != "." and rel not in exposures:
            exposures.append(rel)

    # Install root: the nearest package.json up the tree (npm), else the
    # binary's own directory (a native binary's install dir). Stop at the
    # HOME boundary: a package.json at HOME (or above) is not an install root
    # — taking HOME there drops its relative path and leaves the binary
    # absent under containment (observed as exit 127 for agy). This does not
    # narrow genuine package roots such as ~/.opencode.
    root = resolved.parent
    node = resolved.parent
    while True:
        if node == home:
            break
        if (node / "package.json").is_file():
            root = node
            break
        if node.parent == node:
            break
        node = node.parent
    _add(root)

    # Interpreter: a script's interpreter must survive if it is itself under
    # $HOME (e.g. node installed via nvm). Expose its own directory (narrow).
    interp = _script_interpreter(resolved)
    if interp is not None:
        with suppress(OSError, RuntimeError):
            interp = interp.resolve()
        _add(interp.parent)

    return str(resolved), exposures


def _codex_real_home() -> Path:
    """The real codex config home, resolved to an absolute path.

    ``$CODEX_HOME`` when the caller sets it (tilde-expanded and made
    absolute), else ``~/.codex``. This is the directory whose ``auth.json``
    the shadow home symlinks and whose instruction files the shadow home
    drops.
    """
    raw = os.environ.get("CODEX_HOME")
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path(os.path.expanduser("~")) / ".codex").resolve()


def _codex_auth_json_realpath(real_home: Path) -> Path | None:
    """The fully-resolved real path of codex's auth.json, or ``None`` if absent.

    Follows symlinks to the final target. An auth.json that is itself a
    symlink (config-sync-managed, or a test fixture) must resolve to the final
    file, so the shadow home's own symlink is a single hop whose target
    containment can expose — otherwise the second hop out of the codex home
    dangles when only the codex home is re-exposed.
    """
    auth = real_home / "auth.json"
    if not auth.exists():
        return None
    return auth.resolve()


def _codex_uses_keyring(real_home: Path) -> bool:
    """Whether codex's config selects the keyring credential store.

    The shadow home preserves only file auth.json (and inherited API-key
    auth). Keyring auth derives its lookup key from CODEX_HOME — which the
    shadow home changes every run — and its config lives in config.toml, which
    the shadow home drops. Detect it so codex can refuse up front rather than
    fail authentication.
    """
    try:
        text = (real_home / "config.toml").read_text()
    except OSError:
        return False
    uncommented = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
    return (
        re.search(r'cli_auth_credentials_store\s*=\s*["\']keyring["\']', uncommented)
        is not None
    )


def _auth_exposure(auth_json: Path, backend: str) -> str | None:
    """The ``$HOME``-relative path of the resolved credential to re-expose.

    Returns the file's relative path (e.g. ``".codex/auth.json"``) when the
    resolved auth.json is under ``$HOME``; ``None`` when it is outside both
    ``$HOME`` and ``/tmp`` (already visible under containment). Under ``/tmp``
    but not ``$HOME``, or a path containing whitespace (which the containment
    wrapper's whitespace-separated exposure list cannot represent), it is
    refused rather than silently exposing the wrong thing.
    """
    home = Path(os.path.expanduser("~")).resolve()
    real = auth_json.resolve()
    try:
        rel = real.relative_to(home)
    except ValueError:
        rel = None
    if rel is not None:
        if any(c.isspace() for c in str(rel)):
            hint = (
                " — point CODEX_HOME at a path without spaces"
                if backend == "codex"
                else ""
            )
            raise IsolationError(
                f"{backend}: the auth.json path {str(rel)!r} contains whitespace, "
                "which the containment wrapper cannot expose" + hint
            )
        return str(rel)
    if real.is_relative_to(Path("/tmp").resolve()):
        hint = " — move it under $HOME or outside /tmp" if backend == "codex" else ""
        raise IsolationError(
            f"{backend}: grounded mode cannot expose the auth.json at {real} — "
            "it is under /tmp, which containment blanks" + hint
        )
    return None


def _wrap_codex_in_shim(
    cmd: list[str], *, auth_json: Path | None, tmp_root: str
) -> list[str]:
    """Wrap a codex argv in the shadow-CODEX_HOME shim.

    ``SO_AUTH_JSON`` is the fully-resolved real path of the auth.json the shim
    symlinks (following symlinks to the final target, so a single hop survives
    containment); omitted when there is no auth.json. ``SO_SHIM_TMP`` is the
    temp root the shim's ``mktemp`` uses (``tempfile.gettempdir()`` text-only,
    ``/tmp`` grounded).
    """
    env = ["env", f"SO_SHIM_TMP={tmp_root}"]
    if auth_json is not None:
        env.append(f"SO_AUTH_JSON={auth_json}")
    return [*env, "/bin/sh", "-c", _CODEX_HOME_SHIM, "sh", *cmd]


def _sweep_stale_codex_homes(max_age_s: int = 86400) -> int:
    """Remove stale ``so-codex-home.*`` dirs left by SIGKILLed shim runs.

    Returns the number removed. Only touches entries that are a real directory
    (lstat, never a symlink), owned by the current uid, carrying the shim's
    ``.so-codex-shim`` marker, and older than ``max_age_s`` (24h default, far
    past the 600s backend timeout, so a live run can never be swept). Grounded
    runs create their dirs on the namespace's fresh ``/tmp`` tmpfs, which
    vanishes with the namespace; this sweeps the host temp root, which is
    where text-only dirs survive a SIGKILL.
    """
    root = Path(tempfile.gettempdir())
    try:
        entries = list(root.glob("so-codex-home.*"))
    except OSError:
        return 0
    cutoff = time.time() - max_age_s
    removed = 0
    for entry in entries:
        try:
            st = entry.lstat()
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        if st.st_uid != os.getuid():
            continue
        if not (entry / ".so-codex-shim").is_file():
            continue
        if st.st_mtime > cutoff:
            continue
        with suppress(OSError):
            shutil.rmtree(entry)
            removed += 1
    return removed


def _target_no_egress(target: Path | None) -> tuple[Path, worker_policy.GlobList]:
    """(repo root, declaration); Git owns the repo boundary, fail loud."""
    if target is None:
        return Path(), worker_policy.GlobList(False)
    marker = next(
        (
            p / cli_common.GUARD_MARKER
            for p in (target, *target.parents)
            if os.path.lexists(str(p / cli_common.GUARD_MARKER))
        ),
        None,
    )
    if marker is None:
        return Path(), worker_policy.GlobList(False)
    proc = cli_common.run_git(["rev-parse", "--show-toplevel"], cwd=target)
    if proc is None:
        raise IsolationError(
            f"grounded review refused: could not run git to resolve the "
            f"repository for guard marker at {marker}"
        )
    if proc.returncode != 0:
        return Path(), worker_policy.GlobList(False)  # no repo, no declaration
    root = Path(str(proc.stdout).rstrip("\n"))
    data, problem = cli_common.guard_marker_data(str(root))
    if problem:
        raise IsolationError(
            f"grounded review refused: malformed guard marker ({problem}) "
            f"at {root / cli_common.GUARD_MARKER}"
        )
    declaration = worker_policy.parse_no_egress(data)
    if declaration.problem:
        raise IsolationError(
            f"grounded review refused: malformed guard marker "
            f"({declaration.problem}) at {root / cli_common.GUARD_MARKER}"
        )
    return root, declaration


def _wrap_in_containment(
    cmd: list[str],
    contain: dict[str, object],
    *,
    target_dir: Path | None = None,
    mode: str = "text-only",
    backend: str | None = None,
    expose_ro_extra: list[str] | None = None,
    preflight: bool = False,
) -> list[str]:
    """Wrap ``cmd`` so it runs with the user's home blanked.

    Everything under $HOME disappears except what the backend needs to
    function: its own binary and its credentials. What the sandbox hides is a
    design input, not a property of unshare — a wrapper that establishes a
    namespace but mounts nothing contains nothing.

    ``shadow`` handles the awkward case where credentials and the instruction
    file live in the *same* directory: agy's text-only OAuth token and its
    GEMINI.md are both under ~/.gemini, so hiding the directory wholesale drops
    it into an interactive Google OAuth flow. That directory is rebuilt entry by
    entry with the named files omitted. Grounded agy drops the shadow entirely
    and re-exposes only its resolved credentials via ``expose_file``.

    Grounded ``no_egress`` files are blanked by the shared hide loop; a
    malformed marker refuses the wrapper.

    ``expose_ro`` holds read-only re-exposures (the backend's install root and
    interpreter): bound back and remounted read-only so a compromised model
    cannot modify its own binary. ``expose_file`` holds writable single-file
    re-exposures (codex's resolved auth.json, agy's resolved OAuth files):
    bound back without exposing the whole parent directory, and kept writable
    so a token refresh writes through to the real file. ``backend`` supplies
    the executable to resolve — its resolved
    absolute path replaces ``cmd[0]`` (so the PATH-entry symlink farm is not
    needed), and its narrow install root / interpreter are added to
    ``expose_ro`` rather than any whole top-level dir. When ``cmd[0]`` is not
    the backend (e.g. a shim wrapper), the caller resolves the backend itself
    and passes its install root via ``expose_ro_extra``.
    """
    home = os.path.expanduser("~")
    expose = list(contain.get("expose", []))  # type: ignore[arg-type]
    expose_ro = list(contain.get("expose_ro", []))  # type: ignore[arg-type]
    expose_file = list(contain.get("expose_file", []))  # type: ignore[arg-type]
    hide = contain.get("hide_target", {})
    hide_spec = hide if isinstance(hide, dict) else {}
    hide_patterns = list(hide_spec.get("patterns", []))  # type: ignore[arg-type]
    hide_except = list(hide_spec.get("except", []))  # type: ignore[arg-type]
    hide_globs: list[str] = []
    hide_prefix = ""
    if mode == "grounded":
        effective = (target_dir or Path.cwd()).resolve()
        root, declaration = _target_no_egress(effective)
        if declaration.declared:
            rel_root = os.path.relpath(effective, root.resolve()).replace(os.sep, "/")
            hide_prefix = "" if rel_root == "." else rel_root
            hide_globs = list(declaration.patterns)
    if expose_ro_extra:
        for entry in expose_ro_extra:
            if entry and entry not in expose and entry not in expose_ro:
                expose_ro.append(entry)
    if backend:
        invoke_path, ro = _backend_install_exposure(backend)
        if invoke_path and invoke_path != cmd[0] and not preflight:
            # Run the resolved absolute path directly, so the PATH-entry
            # symlink farm is not needed and only the install root (below) is
            # exposed.
            cmd = [invoke_path, *cmd[1:]]
        for entry in ro:
            if entry and entry not in expose and entry not in expose_ro:
                expose_ro.append(entry)
    shadow_spec: dict[str, list[str]] = contain.get("shadow", {})  # type: ignore[assignment]
    shadow_dir = next(iter(shadow_spec), "")
    omit = shadow_spec.get(shadow_dir, []) if shadow_dir else []

    env_vars = [
        f"SB_HOME={home}",
        f"SB_PYTHON={Path(sys.executable).resolve()}",
        f"SB_EXPOSE={' '.join(expose)}",
        f"SB_EXPOSE_RO={' '.join(expose_ro)}",
        f"SB_EXPOSE_FILE={' '.join(expose_file)}",
        f"SB_SHADOW_DIR={shadow_dir}",
        f"SB_SHADOW_OMIT={' '.join(omit)}",
        f"SB_TARGET_HIDE={' '.join(hide_patterns)}",
        f"SB_TARGET_HIDE_EXCEPT={' '.join(hide_except)}",
        f"SB_TARGET_HIDE_GLOBS={'\n'.join(hide_globs)}",
        f"SB_TARGET_HIDE_PREFIX={hide_prefix}",
    ]
    if mode == "grounded":
        effective_target = effective
        env_vars.append(f"SB_TARGET_DIR={effective_target}")
        # Bind at the real absolute path only when the target is under $HOME
        # and not already inside a re-exposed dir (whose full-dir bind makes
        # the real path visible), not the reserved ``workspace`` bind path, and
        # not $HOME itself (relative_to yields Path(".") with empty parts).
        # Otherwise recreating the parent chain under an exposed dir would
        # write into the real dir via its bind mount, or index an empty tuple.
        try:
            rel = effective_target.relative_to(Path(home).resolve())
        except ValueError:
            rel = None
        reserved = set(expose) | set(expose_ro) | {".so-workspace"}
        if rel is not None and rel.parts and rel.parts[0] not in reserved:
            env_vars.append("SB_BIND_TARGET_REAL=1")
    if preflight:
        env_vars.append("SB_PREFLIGHT=1")

    return [
        "unshare",
        "-Urm",
        "--map-root-user",
        "env",
        *env_vars,
        "/bin/sh",
        "-c",
        _CONTAINMENT_SCRIPT,
        "sh",
        *cmd,
    ]


def eligibility_report(
    mode: str = "text-only", target_dir: Path | None = None
) -> dict[str, dict[str, object]]:
    """Per-backend presence and contract eligibility, with a reason when not.

    Surfaces an ineligible or unavailable backend before a critique is needed
    rather than at the moment one is wanted. ``mode`` selects the contract
    view: ``"text-only"`` (default) checks the static descriptor, ``"grounded"``
    checks the per-mode reach override too — a backend whose read tools come
    back on in grounded mode can be containment-dependent there while staying
    eligible for text-only. When supplied, ``target_dir`` is preflighted as a
    read-only bind source for grounded dispatch. Installed backends that pass
    containment are also checked for an active vendor daemon
    (:func:`daemon_listening`), except grounded opencode, which is isolated
    from it, and for backend-specific credential constraints. Each entry
    carries a typed ``cause`` (:class:`EligibilityCause`) when a caller may
    branch on it — ``NO_SANDBOX`` marks the host's missing OS containment —
    otherwise ``None``; callers never infer a cause from ``reason``.
    """
    can_contain = containment_available()
    report: dict[str, dict[str, object]] = {}
    for name in BACKEND_PRIORITY:
        present = shutil.which(name) is not None
        spec = BACKEND_ISOLATION.get(name)
        cause: EligibilityCause | None = None
        if spec is None:
            report[name] = {
                "present": present,
                "eligible": False,
                "reason": "no isolation descriptor",
                "cause": cause,
            }
            continue
        effective = _effective_spec(spec, mode)
        uncovered = _uncovered_clauses(effective)
        if uncovered:
            reason = f"descriptor does not cover {', '.join(uncovered)}"
        elif not present:
            reason = "not installed"
        elif any(effective[c] is OS_CONTAINED for c in ISOLATION_CLAUSES):
            if can_contain:
                bind_failure = containment_preflight(
                    name, mode=mode, target_dir=target_dir
                )
                reason = (
                    f"requires OS containment; {bind_failure}" if bind_failure else ""
                )
            else:
                target = str(target_dir.resolve()) if target_dir is not None else None
                _, local_problem = _preflight_command(name, mode, target)
                if local_problem:
                    reason = f"requires OS containment; {local_problem}"
                else:
                    reason = (
                        "requires OS containment, unavailable on this host"
                        if mode == "text-only"
                        else "requires OS containment for grounded mode, "
                        "unavailable on this host"
                    )
                    cause = EligibilityCause.NO_SANDBOX
        else:
            reason = ""
        if not reason and _daemon_blocks(name, mode):
            reason = _DAEMON_LISTENING_REASON
        # codex can be contract-eligible yet unbuildable: the keyring
        # credential store is not preserved by the shadow home (both modes),
        # and, grounded-only, an auth.json containment cannot expose (under
        # /tmp but not $HOME, or a path with whitespace) is refused. Surface
        # that here so the fallback skips codex instead of selecting it and
        # then failing to build the command.
        if not reason and name == "codex":
            real_home = _codex_real_home()
            if _codex_uses_keyring(real_home):
                reason = (
                    "codex: the keyring credential store "
                    '(cli_auth_credentials_store="keyring") cannot be preserved'
                )
            elif mode == "grounded":
                auth_json = _codex_auth_json_realpath(real_home)
                if auth_json is not None:
                    try:
                        _auth_exposure(auth_json, "codex")
                    except IsolationError as exc:
                        reason = str(exc)
        report[name] = {
            "present": present,
            "eligible": not reason,
            "reason": reason,
            "cause": cause,
        }
    return report


# Each pattern captures one shape a tool-hungry model can emit as literal
# text when every tool is denied (opencode's "permission": "deny") or a
# swapped-in model is otherwise tool-starved: XML with the <tool_calls>
# wrapper, bare XML without it, or a JSON-shaped tool-call block — attribute
# order and the presence of a wrapper/parameters aren't guaranteed, so each
# form is matched independently. Every pattern requires an actual *closing*
# marker (</tool_calls>, </invoke>, a <parameter ...name=, or a closing `]`/
# `}`); none fall back to matching to end-of-string on an unclosed tag, since
# that would also swallow prose that merely *mentions* an opening tag without
# ever completing the structure (e.g. "will never emit <tool_calls>
# wrappers").
_TOOL_CALL_LEAK_PATTERNS = (
    re.compile(r"<tool_calls\b.*?</tool_calls>", re.IGNORECASE | re.DOTALL),
    re.compile(
        r"<invoke\b[^>]*\bname\s*=.*?(?:<parameter\b[^>]*\bname\s*=|</invoke>)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(r'"tool_calls"\s*:\s*\[.*?\]', re.IGNORECASE | re.DOTALL),
    re.compile(r'"type"\s*:\s*"tool_use".*?\}', re.IGNORECASE | re.DOTALL),
)

# Caps how much of a response the leak check scans. Bounds worst-case regex
# cost on a degenerate repetition-loop response (measured 15-42s unbounded at
# 500KB-2MB of repeated markup-like text) while covering any realistic
# critique length with room to spare — a genuine leak is the model's entire
# turn, so it always appears well within this window.
_TOOL_CALL_LEAK_SCAN_LIMIT = 20_000

# Fraction of the scanned text that must fall inside a matched block before
# it's treated as a leak rather than prose that quotes/discusses an example.
# A genuine leaked tool call largely *is* the response; a critique that
# illustrates the failure mode with a quoted snippet has that snippet
# embedded in much more surrounding analysis, so its ratio stays low.
_TOOL_CALL_LEAK_DOMINANCE_RATIO = 0.4

_active_process: subprocess.Popen[str] | None = None

# How long to wait for a killed backend process to actually die. SIGKILL is
# delivered synchronously, so a healthy process never spends this budget; a
# process stuck in the kernel must not block the caller past it.
_KILL_GRACE_SECONDS = 2.0


class BackendError(Exception):
    """A backend was invoked but failed (timeout or nonzero exit)."""


class BackendTimeoutError(BackendError):
    """A backend call failed because every attempt (initial + retries) timed
    out -- the specific silent-stall failure mode instrumentation exists to
    measure, distinct from a normal nonzero-exit or empty-output failure.

    A strict BackendError subclass: every existing ``except BackendError``
    call site keeps catching this unchanged.

    ``stalled`` marks the *output-stall* variant (no bytes arrived for
    ``stall_seconds``) as opposed to a plain wall-clock timeout. Callers that
    treat the two differently -- e.g. ``_run_command`` only retries after a
    stall, never after a full timeout -- branch on this flag rather than on
    the message text.
    """

    def __init__(self, message: str, *, stalled: bool = False) -> None:
        super().__init__(message)
        self.stalled = stalled


class BackendPayloadSizeError(BackendError):
    """A backend call was rejected before invocation because the payload
    exceeds the maximum size known to work reliably for that backend.

    A strict BackendError subclass: callers treating all failures generically
    catch this unchanged, while callers reporting rule-outs distinguish it.
    """


class BackendToolUseError(BackendError):
    """A backend answered with a tool-use transcript instead of a critique.

    Raised by :func:`_raise_on_tool_use` (a real ``tool_use`` event in the
    stream) and :func:`_raise_on_emitted_tool_call` (the call leaked through
    as markup inside a text event) — the two shapes of the same failure
    mode. A dedicated type, so a caller can quarantine the failing
    (backend, model) pair by exception type without matching vendor message
    wording: keying a fallback on error text a vendor can reword would turn
    a working backend into a silent regression.

    A strict BackendError subclass: every existing ``except BackendError``
    call site keeps catching this unchanged.
    """


class BackendModelPolicyError(BackendError):
    """A backend rejected a model because the ACCOUNT cannot select models
    through the model flag -- an entitlement failure, not a bad model id.

    Concretely (copilot): GitHub Copilot's ``--model`` flag requires a Pro
    or Enterprise plan. On a free tier EVERY id is rejected with vendor
    wording ('Model X from --model flag is not available') that describes an
    entitlement problem in the language of a bad-id problem -- which is why
    it read as a wrong pool and cost two misdiagnoses (2026-09-03). The
    re-raised message states the real cause and, for copilot, names the
    per-machine pool variable to unset.

    A strict BackendError subclass: every existing ``except BackendError``
    call site keeps catching this unchanged, while callers reporting
    rule-outs distinguish it.
    """


class BackendQuotaError(BackendError):
    """A backend call failed because an account quota was exhausted.

    Raised only from a verified structured HTTP 429 or gRPC
    RESOURCE_EXHAUSTED signal; vendor prose and reset-time text are never
    quota evidence.
    """


class BackendQuotaCooldownError(BackendError):
    """Every candidate backend is inside a log-derived quota cooldown."""


class BackendToolPermissionDeniedError(BackendError):
    """A backend's tool use was auto-denied, so it produced no output.

    A grounded run whose backend needs a tool's command permission the
    isolated/headless invocation refuses exits 0 with empty stdout and a
    stderr message telling the user to re-run with
    ``--dangerously-skip-permissions`` (seen 2026-09-23 with agy) — e.g.
    "no output produced ... a tool required the command permission ... re-run
    with --dangerously-skip-permissions". That hint would break the caller's
    read-only isolation contract, so :func:`run_backend_command` raises this
    type with the dangerous hint replaced by a neutral statement of cause.

    A strict BackendError subclass: every existing ``except BackendError``
    call site keeps catching this unchanged; adversarial_review adds specific
    handling to suggest ``--text-only`` instead of loosening permissions.
    """


def _is_auto_denied_permission_output(detail: str) -> bool:
    """True when a backend's stderr reports its tool use was auto-denied.

    Matches the vendor message a grounded run emits when it needs a tool's
    command permission the isolated/headless invocation refuses — agy's
    "no output produced ... a tool required the command permission ... re-run
    with --dangerously-skip-permissions". The vendor's own dangerous flag name
    is the stable signal: its presence (alongside a permission keyword) means
    an auto-denied tool, not a genuine critique failure, and is exactly the
    text that must be replaced before the message reaches a user.
    """
    lowered = detail.lower()
    return "dangerously-skip-permissions" in lowered and "permission" in lowered


# The neutral statement of cause used in place of a backend's own
# "re-run with --dangerously-skip-permissions" hint. Shared by both exit paths
# in run_backend_command so a permission-denied run names the real cause once.
_PERMISSION_DENIED_CAUSE = (
    "the backend's tool use was auto-denied (no command permission), "
    "so it produced no output"
)


def _terminal_agy_error(detail: str) -> tuple[str, dict[str, object] | None]:
    """Return the terminal AGY_ERROR payload, if present and JSON-shaped."""
    lines = [line for line in detail.splitlines() if line.strip()]
    if not lines:
        return "", None
    terminal = lines[-1]
    if not terminal.startswith("AGY_ERROR:"):
        return "", None
    payload = terminal[len("AGY_ERROR:") :].strip()
    try:
        parsed = json.loads(payload)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return "malformed", None
    if not isinstance(parsed, dict):
        return "unknown-shape", None
    return "", parsed


def _is_agy_quota_payload(payload: dict[str, object]) -> bool:
    """Whether an AGY structured payload is a verified quota signal."""
    status = payload.get("status")
    error_code = payload.get("error_code")
    code_kind = payload.get("code_kind")
    retryable = payload.get("retryable")
    if not isinstance(retryable, bool):
        return False
    if (
        code_kind == "http"
        and isinstance(error_code, int)
        and not isinstance(error_code, bool)
        and error_code == 429
        and status == "RESOURCE_EXHAUSTED"
    ):
        return True
    return code_kind == "grpc" and status == "RESOURCE_EXHAUSTED"


def _backend_failure(
    prefix: str,
    *,
    stderr: str,
    stdout: str = "",
    limit: int | None = None,
    backend: str | None = None,
) -> BackendError:
    """Build a BackendError (or permission-denied subtype) from backend output.

    The single chokepoint for every user-facing backend-failure message. When
    ``stderr`` (or ``stdout`` when stderr is blank) is the vendor's
    auto-denied-permission message, returns
    :class:`BackendToolPermissionDeniedError` with the dangerous
    ``--dangerously-skip-permissions`` hint stripped and replaced by
    :data:`_PERMISSION_DENIED_CAUSE`; otherwise a plain ``BackendError`` whose
    message is ``f"{prefix}: {detail}"`` (detail = stderr, or stdout when
    stderr is blank, or "(no output)"). Routing all raise sites through this
    means no path can leak the dangerous hint into a user-facing error.

    The detail is bounded by :func:`cli_common.redacted_excerpt`, which keeps
    a short **head and the tail** and masks secrets before cutting: a backend
    writes verbose progress first and its fatal line last (codex does exactly
    this), so a head-only slice hides the cause. ``limit`` is the total display
    budget (default :data:`cli_common.DEFAULT_EXCERPT_MAX_CHARS`); the prefix
    stays outside it, and the full pre-excerpt text is attached to the raised
    exception as ``.detail`` for the classifiers that match vendor markers —
    classification must never depend on what the user is shown (read it via
    :func:`classification_text`).
    """
    detail = stderr.strip() or stdout.strip() or "(no output)"
    if _is_auto_denied_permission_output(detail):
        exc = BackendToolPermissionDeniedError(f"{prefix}: {_PERMISSION_DENIED_CAUSE}")
    elif backend == "agy":
        parse_kind, payload = _terminal_agy_error(stderr)
        if payload is not None and _is_agy_quota_payload(payload):
            if payload.get("code_kind") == "grpc":
                exc = BackendQuotaError(
                    "agy account quota exhausted (gRPC RESOURCE_EXHAUSTED)"
                )
            else:
                exc = BackendQuotaError("agy account quota exhausted (HTTP 429)")
        elif parse_kind or payload is not None:
            if parse_kind:
                exc = BackendError(
                    f"{prefix}: unrecognised AGY_ERROR line ({parse_kind})"
                )
            else:
                budget = limit or cli_common.DEFAULT_EXCERPT_MAX_CHARS
                exc = BackendError(
                    f"{prefix}: {cli_common.redacted_excerpt(detail, max_chars=budget)}"
                )
        else:
            budget = limit or cli_common.DEFAULT_EXCERPT_MAX_CHARS
            exc = BackendError(
                f"{prefix}: {cli_common.redacted_excerpt(detail, max_chars=budget)}"
            )
    elif backend == "codex" and _codex_account_at_limit():
        # A codex call that already failed, whose account is now at its rate
        # limit (a structured rateLimitReachedType / an exhausted window from
        # the live quota source, not vendor error wording). The original
        # failure detail stays on ``.detail`` below; only the raised type
        # changes so the cooldown telemetry records ``error_kind="quota"``.
        exc = BackendQuotaError("codex account quota exhausted")
    else:
        budget = limit or cli_common.DEFAULT_EXCERPT_MAX_CHARS
        exc = BackendError(
            f"{prefix}: {cli_common.redacted_excerpt(detail, max_chars=budget)}"
        )
    exc.detail = detail
    return exc


def classification_text(exc: BaseException) -> str:
    """The text a marker classifier should match a backend failure against.

    :func:`_backend_failure` attaches the full, unexcerpted output as
    ``.detail``; the raised message keeps only a head+tail excerpt, so matching
    against ``str(exc)`` would silently miss a marker the excerpt dropped and
    change routing (a copilot entitlement rejection read as a generic failure,
    an access-disabled pool entry no longer skipped). Exceptions built
    elsewhere (tests, other call sites) have no ``.detail`` and fall back to
    their message.

    A :class:`BackendToolPermissionDeniedError` deliberately does **not**
    expose ``.detail``: a permission denial is already the decided diagnosis,
    and its message carries the neutral cause with the vendor's dangerous flag
    stripped. Letting a marker in the raw output override that would re-route
    (or re-diagnose) a denial as a model-policy/skip condition.
    """
    if isinstance(exc, BackendToolPermissionDeniedError):
        return str(exc)
    detail = getattr(exc, "detail", None)
    return detail if isinstance(detail, str) and detail else str(exc)


# Fallback-chain telemetry handoff. When run_with_fallback moves to the
# next candidate after a failure, it parks the failed attempt's outcome
# ("timeout"/"error" — the same bounded enum _track_backend_call logs) in
# _pending_fallback_reason; the next _track_backend_call consumes it as the
# new record's fallback_reason and reports its own outcome in
# _last_attempt_outcome for the following iteration. Module-level state is
# deliberate: these scripts drive backends one call at a time from a single
# thread, and threading the value through the Callable[[str], str] runner
# signature would break every existing caller. run_with_fallback clears the
# pending value on exit so a dead chain can never leak into an unrelated
# later call (including the IsolationError path, which exits without
# consuming it).
_last_attempt_outcome: str | None = None
_pending_fallback_reason: str | None = None

# Caller attribution for backend_calls.jsonl rows. The caller and run id are
# per-invocation, not per-level (the runners never see them), so a driver
# establishes them once around its whole dispatch rather than threading them
# through five runner signatures and the panel path. Restored on exit, not
# merely overwritten: a stand-alone runner call later in the same process must
# record null, never the tool's last subcommand. Same single-thread
# justification as the fallback-reason handoff above; the set/restore is
# cli_common.timing_span's lifecycle, not that handoff's consumed-and-cleared
# one.
_call_attribution: tuple[str, str | None] | None = None

# The budget the most recent attempt actually ran with, captured when
# _track_backend_call exits. adversarial_review.py's skip marker
# (outcome="skipped") names the failed attempt's own budget, and re-resolving
# it there from the environment would not be that attempt's value.
_last_attempt_timeout: float | None = None


@contextmanager
def call_attribution(caller: str, run_id: str | None = None) -> Iterator[None]:
    """Attribute the backend calls made inside this scope to ``caller``.

    Sets the ``caller``/``run_id`` fields on every ``backend_calls.jsonl``
    record written while it is entered, and restores whatever was set before
    on exit (including an exception), so attribution cannot outlive the
    subcommand that established it. Each CLI driver enters one around its
    whole dispatch.

    Args:
        caller: ``"<script>:<subcommand>"``, e.g. ``"adversarial_review:review"``.
        run_id: The invocation's ``--run-id``, when it has one.
    """
    global _call_attribution
    previous = _call_attribution
    _call_attribution = (caller, run_id)
    try:
        yield
    finally:
        _call_attribution = previous


# The minimal stable fragment of copilot's entitlement-rejection wording.
# Deliberately not the vendor's full sentence: they can reword the rest, and
# a reworded message must degrade to a plain BackendError, never
# mis-classify -- which is also why there is no retry-without-model fallback
# keyed on this text.
_COPILOT_MODEL_POLICY_MARKER = "from --model flag is not available"


# Budget for the redacted error excerpt written to backend_calls.jsonl. Set
# above every in-memory display budget (:data:`cli_common.DEFAULT_EXCERPT_MAX_CHARS`
# plus a backend prefix) so an already-bounded exception message lands in the
# log whole — re-cutting it would drop the head window ``_backend_failure``
# deliberately kept and insert a second elision marker.
_LOG_SNIPPET_MAX_CHARS = 4000

# Cap for the identifier fields (``caller``, ``run_id``) written to
# backend_calls.jsonl. ``--run-id`` is an unrestricted user string, so it is
# masked and bounded like any other shipped text; a realistic id (a slug, a
# plan path, a session id) is far below this and lands unchanged.
_LOG_ID_MAX_CHARS = 200


def _logged_id(value: str | None) -> str | None:
    """Mask and bound one identifier field for the backend-call log."""
    if not value:
        return None
    return cli_common.redact_secrets(value, max_length=_LOG_ID_MAX_CHARS)


PI_MAX_PROMPT_BYTES = 14000
GLOBAL_MAX_PROMPT_BYTES = 100_000


# --- image input support ----------------------------------------------------
#
# Which backends accept headless image input, and how. Surveyed 2026-11-04
# against each CLI's real --help output:
#   codex   : codex exec -i/--image <FILE>... (image(s) attached to initial prompt)
#   agy     : no image/attachment flag; -i is --prompt-interactive, --add-dir
#             adds workspace dirs (not image attachments) — no headless image input
#   pi      : positional @<file> reference (pi -p @img.png "rubric")
#   copilot : --attachment <path> (image or native document, non-interactive
#             only, repeatable)
#   opencode: opencode run -f/--file <file(s)> (attached to message)
# The table records input-syntax capability — whether the CLI has a headless
# image-attach mechanism — not per-model vision quality. ``before_prompt`` is
# load-bearing: copilot's _base ends in ``-p``, which binds the next argument
# as its prompt, and opencode's ``--file`` is an array option that greedily
# consumes the following non-flag argument — so both must follow the prompt,
# never precede it. pi's ``@file`` is a positional and must precede the
# prompt; codex's ``-i`` is a repeating single-value flag and precedes it.
BACKEND_IMAGE_INPUT: dict[str, object] = {
    "codex": {"kind": "flag", "flag": "-i", "before_prompt": True},
    "agy": None,
    "pi": {"kind": "at_file", "before_prompt": True},
    "copilot": {"kind": "flag", "flag": "--attachment", "before_prompt": False},
    "opencode": {"kind": "flag", "flag": "--file", "before_prompt": False},
}

MAX_IMAGE_COUNT = 8
MAX_IMAGE_BYTES = 5_000_000
SUPPORTED_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


class ImageValidationError(ValueError):
    """An image request failed validation (path, count, size, or format)."""


class StagedImages:
    """Images copied into a unique per-invocation HOME-relative staging dir.

    For contained backends (opencode) whose ``$HOME`` is a tmpfs inside the
    namespace: the staging dir is exposed read-only via the existing
    ``SB_EXPOSE_RO`` directory mechanism, so ``paths`` (index-named staged
    copies) resolve at the same absolute path under ``$H``. ``cleanup``
    removes the staging dir; the runner owns the call.
    """

    def __init__(self, paths: list[Path], staging_dir: Path) -> None:
        self.paths = paths
        self.staging_dir = staging_dir

    @property
    def expose_rel(self) -> str:
        """The staging dir's HOME-relative name for ``SB_EXPOSE_RO``."""
        return self.staging_dir.name

    def cleanup(self) -> None:
        shutil.rmtree(self.staging_dir, ignore_errors=True)


def image_capable_backends() -> list[str]:
    """Backends in priority order that accept headless image input."""
    return [b for b in BACKEND_PRIORITY if BACKEND_IMAGE_INPUT.get(b) is not None]


def validate_images(paths: list[str]) -> None:
    """Validate image paths before any backend runs.

    Raises :class:`ImageValidationError` on the first problem: too many
    images, a path that is not a regular file, an unsupported suffix, or a
    per-image size over the limit. An unreadable file fails loudly at
    copy/read time in the runner; the suffix check (plus the backend's own
    rejection) is the format gate.
    """
    if len(paths) > MAX_IMAGE_COUNT:
        raise ImageValidationError(
            f"{len(paths)} images exceeds the limit of {MAX_IMAGE_COUNT}"
        )
    for raw in paths:
        path = Path(raw)
        if not path.is_file():
            raise ImageValidationError(f"image not found or not a regular file: {path}")
        if path.suffix.lower() not in SUPPORTED_IMAGE_SUFFIXES:
            raise ImageValidationError(
                f"unsupported image format {path.suffix or '(none)'!r} for {path}; "
                f"supported: {', '.join(sorted(SUPPORTED_IMAGE_SUFFIXES))}"
            )
        size = path.stat().st_size
        if size > MAX_IMAGE_BYTES:
            raise ImageValidationError(
                f"image {path} is {size} bytes, over the per-image limit of "
                f"{MAX_IMAGE_BYTES}"
            )


def stage_images(paths: list[str]) -> StagedImages:
    """Copy ``paths`` into a unique HOME-relative staging dir for containment.

    Files are named by index with the original suffix preserved (``0.png``,
    ``1.png``, …), so an original filename containing spaces/newlines never
    enters a shell string. Raises on copy failure after removing the partial
    staging dir.
    """
    staging_dir = Path(tempfile.mkdtemp(prefix="so-images-", dir=Path.home()))
    staged: list[Path] = []
    try:
        for i, raw in enumerate(paths):
            src = Path(raw)
            dest = staging_dir / f"{i}{src.suffix.lower() or ''}"
            shutil.copy2(src, dest)
            staged.append(dest)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    return StagedImages(paths=staged, staging_dir=staging_dir)


def image_argv(backend: str, paths: list[str]) -> list[str]:
    """The per-backend argv fragment attaching ``paths`` as images."""
    spec = BACKEND_IMAGE_INPUT.get(backend)
    if spec is None:
        raise IsolationError(f"{backend}: cannot accept image input")
    if spec["kind"] == "at_file":
        return [f"@{p}" for p in paths]
    flag = str(spec["flag"])
    out: list[str] = []
    for p in paths:
        out += [flag, p]
    return out


def check_prompt_size(prompt: str, max_bytes: int = GLOBAL_MAX_PROMPT_BYTES) -> None:
    """Raise :class:`BackendPayloadSizeError` if ``prompt`` exceeds ``max_bytes``."""
    prompt_bytes = len(prompt.encode())
    if prompt_bytes > max_bytes:
        raise BackendPayloadSizeError(
            f"prompt size ({prompt_bytes} bytes) exceeds command-line argument limit "
            f"({max_bytes} bytes)"
        )


def available_backends() -> list[str]:
    """Return the backends in :data:`BACKEND_PRIORITY` that are on ``PATH``."""
    return [b for b in BACKEND_PRIORITY if shutil.which(b)]


def eligible_backends(mode: str = "text-only") -> list[str]:
    """Backends that are installed AND meet the isolation contract, in priority
    order.

    Capability and liveness are different failures and are handled in different
    places. This is the capability filter: a backend that cannot meet the
    contract is never returned, so it is never tried and never used as a
    fallback. A backend that is eligible but hangs is a liveness failure, and
    that is what :func:`run_with_fallback` handles. ``mode`` selects the
    contract view (``"grounded"`` checks the per-mode reach override).
    """
    report = eligibility_report(mode=mode)
    return [b for b in BACKEND_PRIORITY if report.get(b, {}).get("eligible")]


def resolve_backend(mode: str = "text-only") -> str | None:
    """Return the highest-priority eligible backend, or ``None`` if none is."""
    backends = eligible_backends(mode=mode)
    return backends[0] if backends else None


def run_with_fallback(
    runner: "Callable[[str], str]",
    *,
    backends: list[str] | None = None,
) -> tuple[str, str]:
    """Try each eligible backend in turn; return ``(backend, output)``.

    A backend that raises :class:`BackendError` — a stall, a timeout, an empty
    stream — is a liveness failure, and the next eligible backend is tried.
    This is not a safety compromise: every candidate has already passed the
    capability filter, so falling through never lands on an unisolated one.

    Why this exists: on 2026-08-31 the opencode-go gateway stalled four
    consecutive calls (a known intermittent fault bisected in this repo on
    2026-08-17 at a 20-33% rate), which with no fallback took the whole
    critique feature down even though every backend was contract-eligible.

    Raises:
        IsolationError: if no backend meets the contract at all — a capability
            failure, deliberately distinct from every backend having been tried
            and failed.
        BackendQuotaCooldownError: if every eligible backend is quota-cooled
            before dispatch.
        BackendError: if every eligible backend was tried and each failed.
    """
    candidates = backends if backends is not None else eligible_backends()
    if not candidates:
        report = eligibility_report()
        detail = "; ".join(
            f"{name}: {entry['reason']}"
            for name, entry in report.items()
            if entry.get("reason")
        )
        raise IsolationError(
            f"no backend meets the isolation contract — {detail or 'none installed'}"
        )

    failures: list[str] = []
    quota_cooled: list[str] = []
    attempted = 0
    global _pending_fallback_reason
    try:
        for backend in candidates:
            remaining = _quota_cooldown_remaining_seconds(backend)
            if remaining > 0:
                quota_cooled.append(backend)
                _log_backend_call(
                    backend,
                    None,
                    "skipped",
                    0.0,
                    0,
                    fallback_reason="quota_cooldown",
                    timeout_seconds=None,
                    error_kind=None,
                )
                continue
            if attempted:
                _pending_fallback_reason = _last_attempt_outcome
            attempted += 1
            try:
                return backend, runner(backend)
            except BackendError as exc:
                failures.append(f"{backend}: {exc}")
    finally:
        # Consumed by a successful next attempt or abandoned; either way it
        # must never outlive this call.
        _pending_fallback_reason = None
    if quota_cooled and len(quota_cooled) == len(candidates):
        raise BackendQuotaCooldownError(
            "all eligible backends are in quota cooldown — " + ", ".join(quota_cooled)
        )
    if quota_cooled:
        failures.extend(f"{backend}: quota cooldown" for backend in quota_cooled)
    raise BackendError("all eligible backends failed — " + "; ".join(failures))


def _safe_get(obj: object, *keys: str) -> object | None:
    """Walk nested dict keys, returning ``None`` at the first missing or non-dict step.

    Backend subprocess output is external, loosely-specified JSON — a field
    documented as "usually a nested object" can still show up as a bare
    string or be absent entirely on a given event. A chained
    ``d.get("a", {}).get("b")`` crashes with ``AttributeError`` the moment
    any intermediate value isn't actually a dict; this never does.

    Args:
        obj: The value to walk, expected to be a dict (or nested dicts).
        *keys: Keys to look up in sequence.

    Returns:
        The value at the end of the key path, or ``None`` if ``obj`` (or
        any intermediate value) isn't a dict, or a key is missing.
    """
    current = obj
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _kill_active_process() -> None:
    """Kill the currently-running backend subprocess's entire process group, if any.

    The reap is bounded by :data:`_KILL_GRACE_SECONDS`: a process that SIGKILL
    cannot take (uninterruptible sleep) must not block the caller forever.
    Callers close its pipes with :func:`_close_streams` rather than reading
    them.
    """
    proc = _active_process
    if proc is None or proc.poll() is not None:
        return
    with suppress(ProcessLookupError):
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=_KILL_GRACE_SECONDS)


def _close_streams(proc: subprocess.Popen[str]) -> None:
    """Close a backend process's pipe handles without waiting on the process."""
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            with suppress(OSError):
                stream.close()


def _decode_buf(buf: bytearray) -> str:
    """Decode a byte buffer captured from a backend stream into text."""
    return bytes(buf).decode("utf-8", errors="replace")


def _read_with_stall(
    proc: "subprocess.Popen[bytes]", timeout: float, stall_seconds: float
) -> tuple[str, str, str, float]:
    """Read ``proc``'s stdout/stderr incrementally, watching for an output stall.

    Returns ``(stdout, stderr, outcome, remaining)`` where ``outcome`` is one
    of:

    - ``"complete"`` — both streams reached EOF within the overall
      ``timeout``;
    - ``"stalled"`` — no byte arrived for ``stall_seconds`` after the last
      byte (or after spawn, before the first);
    - ``"timeout"`` — the overall ``timeout`` elapsed while progress was still
      being made inside each ``stall_seconds`` window (a slow, not stalled,
      process).

    The caller owns reaping ``proc`` on the ``stalled``/``"timeout"`` outcomes;
    this helper leaves the pipes open so the caller kills and closes them. The
    fourth element is how much of the overall ``timeout`` budget remained at
    return — the caller spends it reaping an already-EOF process before
    trusting its exit code. Built
    on :func:`select.select` and :func:`time.monotonic` so the stall window is
    observable and unit-testable without real sleeps — tests patch both.
    """
    out_fd = proc.stdout.fileno()
    err_fd = proc.stderr.fileno()
    stdout_buf = bytearray()
    stderr_buf = bytearray()
    open_fds = {out_fd, err_fd}
    last_byte = time.monotonic()
    deadline = time.monotonic() + timeout
    while True:
        now = time.monotonic()
        stall_remaining = stall_seconds - (now - last_byte)
        overall_remaining = deadline - now
        if stall_remaining <= 0:
            # No output for a full stall window: a silent gateway stall, not a
            # merely slow run. Return what we have; the caller kills + drains.
            return (
                _decode_buf(stdout_buf),
                _decode_buf(stderr_buf),
                "stalled",
                max(0.0, deadline - time.monotonic()),
            )
        if overall_remaining <= 0:
            # The hard cap elapsed, but progress kept arriving inside each stall
            # window — a genuinely long run, distinct from a stall.
            return (
                _decode_buf(stdout_buf),
                _decode_buf(stderr_buf),
                "timeout",
                max(0.0, deadline - time.monotonic()),
            )
        wait = min(stall_remaining, overall_remaining)
        ready, _, _ = select.select(list(open_fds), [], [], wait)
        if not ready:
            # select() hit the window we asked for with nothing ready; the top
            # of the loop now resolves it into stalled/timeout. Loop to re-check.
            continue
        for fd in ready:
            chunk = os.read(fd, 65536)
            if not chunk:
                # EOF on this stream: drop it. When both are gone the run is
                # genuinely complete.
                open_fds.discard(fd)
                if not open_fds:
                    return (
                        _decode_buf(stdout_buf),
                        _decode_buf(stderr_buf),
                        "complete",
                        max(0.0, deadline - time.monotonic()),
                    )
                continue
            if fd == out_fd:
                stdout_buf.extend(chunk)
            else:
                stderr_buf.extend(chunk)
            # Any byte resets the stall window; a stalled gateway emits nothing
            # so this never advances once output stops.
            last_byte = time.monotonic()


@cli_common.timing_span("backend_call")
def _run_command(
    cmd: list[str],
    timeout: float,
    *,
    retries: int = 0,
    stall_seconds: float | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> tuple[int, str, str]:
    """Run ``cmd`` as a subprocess, capturing its output.

    Tracks the running process in :data:`_active_process` so a termination
    signal or a timeout can kill it (and its whole process group).

    ``stdin`` is always :data:`subprocess.DEVNULL`, never inherited: every
    backend here is a one-shot, non-interactive prompt, so a child never
    needs to read from our stdin. Without this, a child that reads stdin at
    all (opencode's CLI does, unconditionally, per
    ``anomalyco/opencode#38723``) inherits our own process's stdin file
    descriptor by default and blocks forever if that descriptor never
    reaches EOF (e.g. an open pipe with no writer, which is exactly what a
    long-lived parent process like this one hands its children) — this
    reproduced reliably in this environment and is a confirmed root cause of
    "opencode intermittently hangs" reports upstream, not merely a
    hypothesis.

    Args:
        cmd: The command and arguments to execute.
        timeout: Seconds to wait before killing the process.
        backend: Optional backend name that owns structured stderr parsing.
        retries: Extra attempts after an initial *timeout*, before raising —
            each retry re-runs ``cmd`` from scratch (a fresh subprocess),
            waiting up to ``timeout`` again, so worst-case wall time is
            ``(timeout + _KILL_GRACE_SECONDS) * (1 + retries)`` plus spawn
            overhead: one grace window to reap each killed process. The attempt
            count also has its own cap, so a wrong retry branch cannot extend
            the loop. Only a *timeout* triggers a retry
            when ``stall_seconds`` is unset; a nonzero exit or a
            failed-to-start error still raises/returns on the first attempt
            (those aren't the observed opencode failure mode this exists for
            — see ``run_opencode``). Default 0 preserves the original
            no-retry behavior for every other caller (agy, copilot).
        stall_seconds: When set, detect a *silent output stall* — no byte
            arrives for this many seconds after the last byte (or after
            spawn, before the first) — and kill the process group, instead
            of waiting the full ``timeout`` for a process that will never
            emit anything more. A stall is treated as a recoverable liveness
            failure: it triggers a retry when ``retries > 0`` (and tags the
            eventual telemetry record with ``fallback_reason="stall"``),
            whereas a full ``timeout`` — progress kept arriving inside each
            stall window — does **not** retry. ``None`` keeps the original
            wall-clock-only behavior. Set to ~90 for opencode, which the
            gateway stalls far more often than it runs slowly (see
            ``run_opencode``).

    Returns:
        ``(returncode, stdout, stderr)``.

    Raises:
        BackendError: If ``cmd``'s executable can't be started.
        BackendTimeoutError: If every attempt (the initial one plus
            ``retries``) times out or stalls. A strict ``BackendError``
            subclass, so existing ``except BackendError`` call sites still
            catch it; the ``stalled`` attribute marks the output-stall
            variant.
    """
    global _active_process, _pending_fallback_reason
    attempt = 0
    attempt_outcomes: list[str] = []
    # The attempt budget is the loop's own hard bound: it counts attempts made,
    # so the loop terminates even if a retry branch below is wrong. `max(1, ...)`
    # keeps a single attempt for any non-positive `retries`.
    max_attempts = max(1, retries + 1)
    attempts_made = 0
    # Sanitize environment: omit variables > 32KB to protect total ARG_MAX budget
    env = {k: v for k, v in os.environ.items() if len(k) + len(v) <= 32768}
    if extra_env:
        env.update(extra_env)
    while attempts_made < max_attempts:
        attempts_made += 1
        with cli_common.timing_span("backend_attempt", attempt=attempts_made) as timing:
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                    env=env,
                )
            except OSError as e:
                # e.g. the backend vanished from PATH between `shutil.which` and
                # here — without this, an unhandled OSError would crash the
                # whole program instead of letting the caller's per-backend
                # fallback run.
                raise BackendError(f"failed to start {cmd[0]}: {e}") from e
            _active_process = proc
            try:
                if stall_seconds is None:
                    stdout, stderr = proc.communicate(timeout=timeout)
                else:
                    stdout, stderr, outcome, remaining = _read_with_stall(
                        proc, timeout, stall_seconds
                    )
                    if outcome == "complete":
                        # Both pipes hit EOF, but a process can close its pipes a
                        # moment before it actually exits, so returncode can
                        # still be None here. Reap it within the remaining
                        # overall budget to obtain a real exit code; if even that
                        # hangs, the completion read was a red herring and we
                        # must treat it as a timeout rather than return a None
                        # returncode (which every caller would misread as error).
                        try:
                            proc.wait(timeout=remaining)
                        except subprocess.TimeoutExpired:
                            outcome = "timeout"
                        if outcome == "complete":
                            timing["outcome"] = (
                                "success" if proc.returncode == 0 else "error"
                            )
                            timing["exit_code"] = proc.returncode
                            return proc.returncode, stdout, stderr
                    # stalled or timeout: the process must die and its pipes go
                    timing["outcome"] = "stall" if outcome == "stalled" else "timeout"
                    _kill_active_process()
                    _close_streams(proc)
                    attempt_outcomes.append(outcome)
                    if outcome == "stalled" and attempt < retries:
                        # A stall is a recoverable liveness failure, unlike a
                        # genuine slow run. Retry once and park the prior outcome
                        # so the eventual `_track_backend_call` records it as
                        # `fallback_reason="stall"` — exactly the stall frequency
                        # the telemetry was added to measure.
                        _pending_fallback_reason = "stall"
                        attempt += 1
                        continue
                    # Suffix describes the attempts actually made, not a fixed
                    # "all N" claim: e.g. "(attempt 1 stalled; attempt 2 timed
                    # out)". A full timeout does not retry, so "all N attempts
                    # timed out" would be inaccurate when only one attempt ran.
                    # Internal outcome names map to readable phrases here — a
                    # raw "timeout" would read as a noun, not a verb.
                    outcome_labels = {"stalled": "stalled", "timeout": "timed out"}
                    suffix = (
                        " ("
                        + "; ".join(
                            f"attempt {i + 1} {outcome_labels[o]}"
                            for i, o in enumerate(attempt_outcomes)
                        )
                        + ")"
                    )
                    if outcome == "stalled":
                        raise BackendTimeoutError(
                            f"stalled after {stall_seconds}s with no output"
                            f" — killed{suffix}",
                            stalled=True,
                        )
                    raise BackendTimeoutError(
                        f"timed out after {timeout}s — killed{suffix}"
                    )
            except subprocess.TimeoutExpired:
                # Only reachable from the `stall_seconds is None` path:
                # `_read_with_stall` signals a stall/timeout by returning, never
                # by raising. A genuine wall-clock timeout is the observed
                # opencode failure mode's cousin for the other backends, and
                # keeps the original retry-on-timeout contract when no stall
                # monitoring is configured.
                timing["outcome"] = "timeout"
                _kill_active_process()
                _close_streams(proc)
                if attempt < retries:
                    attempt += 1
                    continue
                suffix = f" (all {retries + 1} attempts timed out)" if retries else ""
                raise BackendTimeoutError(
                    f"timed out after {timeout}s — killed{suffix}"
                )
            finally:
                _active_process = None
            timing["outcome"] = "success" if proc.returncode == 0 else "error"
            timing["exit_code"] = proc.returncode
            return proc.returncode, stdout, stderr
    # Unreachable while the retry conditions above stay correct: every attempt
    # either returns or raises. `attempts_made` makes that a property of the
    # loop rather than of those conditions, so reaching here means a retry
    # branch ran past the cap; report the cap, never a fabricated result.
    raise BackendTimeoutError(
        f"retry loop hit its {max_attempts}-attempt cap in {timeout}s"
        " without a terminal outcome",
        stalled=bool(attempt_outcomes) and attempt_outcomes[-1] == "stalled",
    )


def run_backend_command(
    cmd: list[str], timeout: float, backend: str | None = None
) -> str:
    """Run a backend CLI command and return its critique/prose text.

    Args:
        cmd: The command and arguments to execute.
        timeout: Seconds to wait before killing the process.

    Returns:
        The backend's stripped stdout.

    Raises:
        BackendQuotaError: For a verified structured account-quota signal.
        BackendError: If the process exits nonzero, or exits 0 with empty
            stdout (still a failure — see inline comment). On either path, when
            the backend's stderr is the vendor's auto-denied-permission message,
            raises :class:`BackendToolPermissionDeniedError` with the dangerous
            ``--dangerously-skip-permissions`` hint stripped (see
            :func:`_is_auto_denied_permission_output`).
    """
    returncode, stdout, stderr = _run_command(cmd, timeout)
    if backend == "agy":
        parse_kind, payload = _terminal_agy_error(stderr)
        if parse_kind or payload is not None:
            raise _backend_failure(
                f"exited {returncode}",
                stderr=stderr,
                stdout=stdout,
                backend=backend,
            )
    if returncode != 0:
        raise _backend_failure(
            f"exited {returncode}",
            stderr=stderr,
            stdout=stdout,
            backend=backend,
        )
    result = stdout.strip()
    if not result:
        # Exit 0 with empty stdout is still a failure — e.g. agy in headless
        # mode has its tool calls auto-denied, prints "no output produced" to
        # stderr, and exits 0. Treating that as success would silently pass
        # empty output through and skip the caller's priority fallback. The
        # permission-denial sanitizer lives in _backend_failure, so both this
        # path and the nonzero path above route through it.
        raise _backend_failure(
            "exited 0 but produced no output",
            stderr=stderr,
            stdout=stdout,
            backend=backend,
        )
    return result


def _backend_call_log_path() -> Path:
    """Where each run_* call's outcome record is appended.

    Computed fresh on every call rather than cached at import time, so the
    repo-root pytest sandbox's HOME redirection (test/AGENTS.md) always
    takes effect — a module-level constant would freeze whatever HOME was
    set at import.
    """
    import agent_toolkit_paths

    return agent_toolkit_paths.path_for("backend-log")


def _log_backend_call(
    backend: str,
    model: str | None,
    outcome: str,
    wall_seconds: float,
    prompt_bytes: int,
    *,
    error_snippet: str | None = None,
    fallback_reason: str | None = None,
    mode: str | None = None,
    timeout_seconds: float | None = None,
    error_kind: str | None = None,
) -> None:
    """Best-effort: append one JSONL record of a backend-call attempt.

    Never raises. Measures the real opencode-go stall rate from actual
    usage instead of anecdote — see the 2026-08-17 bisection referenced in
    :func:`run_opencode`. Logging a call is not part of any caller's
    contract, so a failure here (bad data, disk full, permissions) must
    never surface as a call failure.

    ``error_snippet`` carries the failing attempt's exception text, kept by
    :func:`cli_common.redacted_excerpt` — masked first (the record ships to
    disk, so sanitization is not optional and truncation alone would never
    count), then bounded to a head+tail excerpt, because this file is what a
    post-mortem reads and a head-only slice drops the failing line.
    ``None`` on success. ``outcome`` is ``"success"``,
    ``"timeout"``, ``"error"`` — or ``"skipped"``: adversarial_review.py's
    skip-to-next-model record, which marks the *decision* to move to the
    next pool model (the failed attempt's own ``error`` record precedes it;
    ``wall_seconds`` is 0.0 there, the wall time lives on the error record).
    ``fallback_reason`` names the *prior* attempt's outcome when this call
    follows a fallback ("timeout", "error", "stall" — the same bounded enum
    ``outcome`` uses, plus "pool_skip" for "the prior pool entry was
    skipped" and "quota_cooldown" for a pre-dispatch backend skip) and is
    ``None`` for the first attempt in a chain. All of these
    fields are additive: no other module requires any of them to be present,
    and the in-tree reader tolerates the nulls.

    ``caller``/``run_id`` come from :func:`call_attribution`'s scope and
    ``mode``/``timeout_seconds`` from the attempt itself (``grounded`` /
    ``text-only``, and the budget that attempt ran with), so a slow call can
    be attributed to the command that launched it without joining the timing
    log or digging through a session transcript. All four are ``None`` when
    nothing supplied them (a direct call, or a :func:`_track_backend_call` from
    a caller that predates them).
    """
    caller, run_id = _call_attribution or (None, None)
    # `mode` is logged as the bounded enum the field is documented to be, not
    # as whatever a caller passed: build_isolated_command treats every value
    # except "grounded" as text-only, so an arbitrary string here would put
    # unredacted caller text into the log while describing text-only.
    if mode is not None:
        mode = "grounded" if mode == "grounded" else "text-only"
    record = {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "backend": backend,
        "model": model,
        "outcome": outcome,  # "success" | "timeout" | "error" | "skipped"
        "wall_seconds": round(wall_seconds, 2),
        "prompt_bytes": prompt_bytes,
        "error_snippet": (
            cli_common.redacted_excerpt(error_snippet, max_chars=_LOG_SNIPPET_MAX_CHARS)
            if error_snippet
            else None
        ),
        "fallback_reason": fallback_reason,
        "error_kind": error_kind,
        "caller": _logged_id(caller),
        "run_id": _logged_id(run_id),
        "mode": mode,
        "timeout_seconds": timeout_seconds,
    }
    # The O_APPEND single-write technique lives in cli_common.append_jsonl
    # now — shared with every other durable-JSONL writer in this repo — but
    # the atomicity property is identical to what this module proven out:
    # exactly one unbuffered write(2) under O_APPEND per line.
    import migration_lock  # lazy: keep this module's import cost unchanged

    # The path is resolved inside the scope, so a layout flip cannot fall
    # between resolving it and appending.
    try:
        with migration_lock.shared("backend-log", quiet=True):
            cli_common.append_jsonl(_backend_call_log_path(), record)
    except migration_lock.MigrationLockBusy as exc:
        migration_lock.observe("backend-log", "refused-telemetry", str(exc), quiet=True)
    except Exception as exc:  # noqa: BLE001 — logging must never raise
        print(f"[llm_backends] logging failed: {exc}", file=sys.stderr)


_QUOTA_COOLDOWN_TAIL_BYTES = 4 * 1024 * 1024
_QUOTA_COOLDOWN_INITIAL_SECONDS = 15 * 60
_QUOTA_COOLDOWN_MAX_SECONDS = 60 * 60
_QUOTA_COOLDOWN_LOOKBACK_SECONDS = 24 * 60 * 60
_QUOTA_COOLDOWN_CONSULT_TIMEOUT_S = 5.0


def _quota_history_state(
    *,
    now: datetime | None = None,
    path: Path | None = None,
) -> dict[str, dict[str, object]]:
    """Read one shared 24-hour quota-history state for every backend.

    The result is append-order-stable at equal timestamps and contains both
    cooldown streak evidence and the latest dashboard action.
    """
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    else:
        current = current.astimezone(UTC)
    try:
        log_path = path or _backend_call_log_path()
        raw = cli_common.read_regular_file_tail(log_path, _QUOTA_COOLDOWN_TAIL_BYTES)
    except Exception:  # noqa: BLE001 — telemetry is not a dispatch dependency
        return {}
    since = current.timestamp() - _QUOTA_COOLDOWN_LOOKBACK_SECONDS
    entries: list[tuple[datetime, int, str, dict[str, object]]] = []
    append_index = 0
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        append_index += 1
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, ValueError, RecursionError):
            continue
        if not isinstance(record, dict):
            continue
        backend = record.get("backend")
        if not isinstance(backend, str):
            continue
        parsed = cli_common.parse_utc_timestamp(record.get("ts"))
        if parsed is None or parsed > current:
            continue
        if parsed.timestamp() <= since:
            continue
        entries.append((parsed, append_index, backend, record))

    states: dict[str, dict[str, object]] = {}
    for parsed, _index, backend, record in sorted(
        entries, key=lambda item: (item[0], item[1])
    ):
        state = states.setdefault(
            backend,
            {
                "streak": 0,
                "latest_normal_quota": None,
                "latest_action": None,
                "latest_action_ts": None,
            },
        )
        outcome = record.get("outcome")
        error_kind = record.get("error_kind")
        caller = record.get("caller")
        if outcome == "error" and error_kind == "quota":
            if caller != "adversarial_review:probe":
                state["streak"] = int(state["streak"]) + 1
                state["latest_normal_quota"] = parsed
            state["latest_action"] = "quota"
            state["latest_action_ts"] = parsed
        elif outcome in ("success", "timeout", "error"):
            state["streak"] = 0
            state["latest_action"] = "nonquota"
            state["latest_action_ts"] = parsed
        # skipped and unknown records do not change state.
    return states


def _quota_cooldown_remaining_seconds(
    backend: str,
    *,
    now: datetime | None = None,
    path: Path | None = None,
) -> int:
    """Return remaining log-derived quota-cooldown seconds for a backend.

    The reducer is read-only and degrades to zero on missing or malformed
    telemetry. Only validated quota-error rows from the last 24 hours count;
    success, timeout, and ordinary errors reset the streak. Probe quota rows
    remain logged but do not inflate the streak.
    """
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    else:
        current = current.astimezone(UTC)
    state = _quota_history_state(now=current, path=path).get(backend)
    if state is None:
        return 0
    streak = int(state["streak"])
    latest_quota = state["latest_normal_quota"]
    if streak <= 0 or latest_quota is None:
        return 0
    window = min(
        _QUOTA_COOLDOWN_INITIAL_SECONDS * (2 ** (streak - 1)),
        _QUOTA_COOLDOWN_MAX_SECONDS,
    )
    expires = latest_quota.timestamp() + window
    remaining = expires - current.timestamp()
    if remaining <= 0:
        return 0
    real = _real_reset_remaining_seconds(backend, current)
    if real is not None and real > remaining:
        remaining = real
    return int(math.ceil(remaining))


def _real_reset_remaining_seconds(backend: str, now: datetime) -> int | None:
    """Return the real quota-reset remaining seconds for ``backend``, or None.

    Consults the quota_status adapters for a backend whose machine source
    describes a single account with an unambiguous binding window (codex
    today), under a bounded subprocess timeout. Any failure — import, process
    start, I/O, cleanup, or timeout — returns None so the guessed cooldown
    applies unchanged. The override is only ever applied as a ``max`` by the
    caller, so it can extend but never shorten the guess. Never raises.
    """
    if backend != "codex":
        return None
    try:
        import quota_status  # lazy: no import or subprocess cost off this path
    except Exception:  # noqa: BLE001 — a missing helper must not break dispatch
        return None
    try:
        return quota_status.soonest_reset_remaining_seconds(
            backend, now, timeout=_QUOTA_COOLDOWN_CONSULT_TIMEOUT_S
        )
    except Exception:  # noqa: BLE001 — never let the consult break dispatch
        return None


def _codex_account_at_limit() -> bool | None:
    """Whether the codex account is at its rate limit, or None if unknown.

    Consulted only after a codex call has already failed, never on success.
    The source is the quota_status codex adapter (a live app-server read);
    any failure — import, spawn, timeout, or an unrecognized shape — returns
    None so the original failure stays an ordinary BackendError. Never
    raises.
    """
    try:
        import quota_status  # lazy: no import cost off the codex failure path
    except Exception:  # noqa: BLE001 — a missing helper must not hide the error
        return None
    try:
        return quota_status.codex_account_at_limit(
            timeout=_QUOTA_COOLDOWN_CONSULT_TIMEOUT_S
        )
    except Exception:  # noqa: BLE001 — the classifier never hides the error
        return None


def _quota_health_backends(
    *,
    now: datetime | None = None,
    path: Path | None = None,
) -> dict[str, datetime]:
    """Return backends whose most recent 24-hour action is a quota failure.

    JSONL append order breaks timestamp ties. Probe quota rows are telemetry
    evidence too, but do not inflate the cooldown streak.
    """
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    else:
        current = current.astimezone(UTC)
    return {
        backend: parsed
        for backend, state in _quota_history_state(now=current, path=path).items()
        if state["latest_action"] == "quota"
        and (parsed := state["latest_action_ts"]) is not None
    }


@contextmanager
def _track_backend_call(
    backend: str,
    model: str | None,
    prompt: str,
    *,
    mode: str,
    timeout_seconds: float,
) -> Iterator[None]:
    """Time and log one backend-call attempt via :func:`_log_backend_call`.

    Call only after :func:`build_isolated_command` has already succeeded —
    an IsolationError raised before entering this context is a capability
    failure, not an attempt, and must never be logged.

    The final ``except Exception`` branch is deliberately broader than
    ``BackendError``: it never masks anything (the original exception and
    its traceback still propagate via ``raise``), it only guarantees that
    every failure mode — including one this module doesn't raise today —
    gets one logged "error" record instead of silently escaping uncounted.
    ``SystemExit``/``KeyboardInterrupt`` are logged as ``error``, then re-raised.

    A failure's ``str(exc)`` is logged as the record's redacted, head+tail
    ``error_snippet`` (see :func:`cli_common.redacted_excerpt`): every
    BackendError this module raises embeds the relevant subprocess detail in
    its own message, and the DB file is read back by post-mortems, so the
    snippet keeps the failing line at the end rather than cutting it away.
    A non-None ``fallback_reason`` —
    parked by :func:`run_with_fallback` when the prior candidate failed, or
    by :func:`_run_command` when it internally retries after a stall — is
    consumed here so it lands on exactly one record, this attempt's.

    ``mode`` and ``timeout_seconds`` are required and record what this attempt
    actually used, so no runner can log an unattributed attempt. The budget is
    also parked in :data:`_last_attempt_timeout` so a caller's follow-up
    decision record (adversarial_review's ``skipped`` marker) names the value
    this attempt really ran with instead of re-resolving it from the
    environment.
    """
    global _last_attempt_outcome, _last_attempt_timeout, _pending_fallback_reason
    start = time.monotonic()
    prompt_bytes = len(prompt.encode())
    outcome = "success"
    error_kind: str | None = None
    error_snippet: str | None = None
    try:
        yield
    except BackendQuotaError as exc:
        outcome = "error"
        error_kind = "quota"
        error_snippet = str(exc)
        raise
    except BackendTimeoutError as exc:
        outcome = "timeout"
        error_snippet = str(exc)
        raise
    except (SystemExit, KeyboardInterrupt) as exc:
        # An interrupted call produced no result, so it is a failure, not the
        # success `outcome` still holds. Re-raised unchanged: the process must
        # still exit on the interrupt.
        outcome = "error"
        error_snippet = f"interrupted: {exc!r}"
        raise
    except Exception as exc:
        outcome = "error"
        error_snippet = str(exc)
        raise
    finally:
        # Read the parked prior-attempt outcome AFTER the yield, not before:
        # `_run_command` performs an internal stall-retry inside this try block
        # and only parks "stall" once it has actually stalled and decided to
        # retry, so an entry-time copy would never see it. run_with_fallback
        # sets _pending_fallback_reason before each candidate's runner (which
        # enters a fresh _track_backend_call), so a post-yield read still
        # captures cross-backend fallbacks correctly. Reset it after consuming
        # so a dead chain can never leak into an unrelated later call.
        fallback_reason = _pending_fallback_reason
        _pending_fallback_reason = None
        _log_backend_call(
            backend,
            model,
            outcome,
            time.monotonic() - start,
            prompt_bytes,
            error_snippet=error_snippet,
            fallback_reason=fallback_reason,
            mode=mode,
            timeout_seconds=timeout_seconds,
            error_kind=error_kind,
        )
        _last_attempt_outcome = outcome
        _last_attempt_timeout = timeout_seconds


def run_codex(
    prompt: str,
    *,
    model: str | None = None,
    timeout: float = 120,
    mode: str = "text-only",
    target_dir: Path | None = None,
    images: list[str] | None = None,
    effort: str | None = None,
) -> str:
    """Run Codex CLI non-interactively and return its critique text.

    In both modes codex runs through a shadow ``CODEX_HOME`` (a temp dir
    holding only a symlink to the real ``auth.json``), because codex has no
    flag to drop ``$CODEX_HOME/AGENTS.md``. In ``mode="grounded"``, codex runs
    under native read-only sandboxing (``-s read-only -C <dir>``) AND inside
    this repo's OS containment wrapper (``unshare`` + $HOME/tmpfs) — the
    native flag confines writes while the wrapper confines reads to the
    target, since ``-s read-only`` alone does not (measured 2026-09-30: a
    grounded codex read a canary outside ``-C``). In ``mode="text-only"``
    (default), shell_tool is disabled and the project instruction file is
    dropped via ``-c project_doc_max_bytes=0``. ``effort`` sets the reasoning
    effort; ``None`` leaves the model's own default.

    Raises:
        BackendError: If the process exits nonzero, fails to produce output,
            or emits fatal error events. When the account is at its rate
            limit, this is the ``BackendQuotaError`` subclass (a structured
            quota signal, so the cooldown telemetry records it).
    """
    check_prompt_size(prompt)
    kwargs: dict[str, object] = {}
    if mode != "text-only":
        kwargs["mode"] = mode
    if target_dir is not None:
        kwargs["target_dir"] = target_dir
    if images is not None:
        kwargs["images"] = images
    if effort is not None:
        kwargs["codex_effort"] = effort
    cmd = build_isolated_command("codex", prompt, model=model, **kwargs)
    with _track_backend_call(
        "codex", model, prompt, mode=mode or "text-only", timeout_seconds=timeout
    ):
        returncode, stdout, stderr = _run_command(cmd, timeout)
        if returncode != 0:
            raise _backend_failure(
                f"codex exited {returncode}",
                stderr=stderr,
                stdout=stdout,
                backend="codex",
            )
        messages: list[str] = []
        for line in stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and data.get("type") == "item.completed":
                item = data.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message":
                    text = item.get("text")
                    if isinstance(text, str) and text.strip():
                        messages.append(text.strip())
        if messages:
            return messages[-1]
        stripped = stdout.strip()
        if stripped:
            return stripped
        raise _backend_failure(
            "no text output from codex", stderr=stderr, stdout=stdout, backend="codex"
        )


def run_agy(
    prompt: str,
    *,
    model: str,
    timeout: float,
    mode: str = "text-only",
    target_dir: Path | None = None,
) -> str:
    """Run the ``agy`` backend with the given model and return its text output.

    Raises IsolationError before running anything if this host cannot contain
    agy — it has no vendor mechanism for any contract clause, so containment
    is its only qualifying path (see BACKEND_ISOLATION). Instrumented via
    :func:`_track_backend_call`, entered only after the isolated command is
    built, so an IsolationError is never logged as an attempt.
    """
    check_prompt_size(prompt)
    kwargs: dict[str, object] = {}
    if mode != "text-only":
        kwargs["mode"] = mode
    if target_dir is not None:
        kwargs["target_dir"] = target_dir
    cmd = build_isolated_command("agy", prompt, model=model, **kwargs)
    with _track_backend_call(
        "agy", model, prompt, mode=mode or "text-only", timeout_seconds=timeout
    ):
        return run_backend_command(cmd, timeout, backend="agy")


def run_copilot(
    prompt: str,
    *,
    model: str | None,
    timeout: float,
    mode: str = "text-only",
    target_dir: Path | None = None,
    images: list[str] | None = None,
) -> str:
    """Run the ``copilot`` backend and return its text output.

    Grounded mode allows view/grep/glob and grants the target directory,
    never all paths. Text-only mode denies write and shell.

    ``model``, when truthy, forces ``--model``. Copilot CLI's ``--model``
    flag is gated by a per-account "model picker" policy — on a
    policy-disabled account every explicit model is rejected, and only the
    implicit default routing (no ``--model`` flag at all) works. Callers
    should leave ``model`` unset/empty unless their account is confirmed to
    allow explicit model selection.

    A failure whose text carries the vendor's entitlement fragment
    (:data:`_COPILOT_MODEL_POLICY_MARKER`) is re-raised as
    :class:`BackendModelPolicyError` stating the true cause -- the flag
    needs a Pro or Enterprise plan, so no model id works -- and the pool
    variables to unset on a free-tier machine. No retry without the model:
    keying a fallback on vendor error text they can reword would turn a
    working backend into a silent regression.
    """
    check_prompt_size(prompt)
    kwargs: dict[str, object] = {}
    if mode != "text-only":
        kwargs["mode"] = mode
    if target_dir is not None:
        kwargs["target_dir"] = target_dir
    if images is not None:
        kwargs["images"] = images
    cmd = build_isolated_command("copilot", prompt, model=model, **kwargs)
    with _track_backend_call(
        "copilot", model, prompt, mode=mode or "text-only", timeout_seconds=timeout
    ):
        try:
            return run_backend_command(cmd, timeout)
        except BackendError as exc:
            if _COPILOT_MODEL_POLICY_MARKER in classification_text(exc):
                raise BackendModelPolicyError(
                    "copilot cannot select a model: the --model flag requires "
                    "a GitHub Copilot Pro or Enterprise plan, so no model id "
                    "works on this account's tier -- the rejection is an "
                    "entitlement failure, not a bad model id. Vendor wording: "
                    f"{exc}. On a free-tier machine, unset "
                    "ADVERSARIAL_REVIEW_COPILOT_MODEL_POOL (and "
                    "ADVERSARIAL_REVIEW_COPILOT_MODEL) to let copilot use its "
                    "implicit default routing."
                ) from exc
            raise


_DEFAULT_PI_PROVIDER = "opencode-go"


def run_pi(
    prompt: str,
    *,
    model: str | None,
    timeout: float,
    mode: str = "text-only",
    target_dir: Path | None = None,
    images: list[str] | None = None,
) -> str:
    """Run Pi's headless mode and return its text output.

    Generic invocation for callers that just want a plain completion (e.g.
    work_tracker.py's recap prose). A truthy ``model`` is passed as
    ``--provider opencode-go --model <model>`` — ``opencode-go`` being the
    provider confirmed authenticated on this machine
    (``pi auth check --provider opencode-go --json`` -> ``ready``) and the
    one every configured model pool entry resolves through. A falsy ``model``
    omits both flags, so pi uses its configured default provider and model
    (read from ``~/.pi/agent/settings.json``; ``opencode-go`` and
    ``deepseek-v4-pro`` on this machine as of 2026-11 — a dated example, not
    a portable promise).

    The default text-only mode passes ``--no-tools``. Grounded mode exposes
    only Pi's ``read,grep,find,ls`` tools and disables context files, prompt
    templates, extensions, skills, and session persistence. A grounded
    critique has exercised this read-only tool allowlist. The
    :func:`_raise_on_emitted_tool_call` check also rejects leaked tool-call
    markup in returned text; it is not the tool permission mechanism.

    Prompts over :data:`PI_MAX_PROMPT_BYTES` (14000 bytes) are refused
    immediately — an unconditional size policy applied before any model runs.
    It exists because telemetry (2026-08-31/09-01,
    ``~/.agent-toolkit/data/backend_calls.jsonl``) showed a 3/3 failure rate
    on realistic review prompts (>14KB) through the ``opencode-go`` gateway:
    a deterministic payload-size stall (~14-20KB band), not opencode's
    intermittent 20-33% flake. Because that stall is deterministic, there is
    no retry on timeout (unlike :func:`run_opencode`): a retry would only
    double the wasted wall time (120s -> 240s) before falling through to the
    next backend, with no expected gain. Small prompts (<1KB) succeed in ~3s,
    so this only bites realistic-sized review prompts.

    Raises:
        BackendPayloadSizeError: If ``prompt`` exceeds :data:`PI_MAX_PROMPT_BYTES`.
        BackendError: If the process exits nonzero or produces no output
            (via :func:`run_backend_command`), or the output is dominated by
            leaked tool-call markup (via :func:`_raise_on_emitted_tool_call`).
    """
    check_prompt_size(prompt)
    prompt_bytes = len(prompt.encode())
    if prompt_bytes > PI_MAX_PROMPT_BYTES:
        raise BackendPayloadSizeError(
            f"prompt size ({prompt_bytes} bytes) exceeds pi limit "
            f"({PI_MAX_PROMPT_BYTES} bytes); pi's opencode-go gateway "
            f"has stalled on larger payloads (intermittently, as of 2026-11)"
        )
    kwargs: dict[str, object] = {}
    if mode != "text-only":
        kwargs["mode"] = mode
    if target_dir is not None:
        kwargs["target_dir"] = target_dir
    if images is not None:
        kwargs["images"] = images
    cmd = build_isolated_command("pi", prompt, model=model, **kwargs)
    with _track_backend_call(
        "pi", model, prompt, mode=mode or "text-only", timeout_seconds=timeout
    ):
        text = run_backend_command(cmd, timeout)
        _raise_on_emitted_tool_call(text, context="pi")
        return text


def _opencode_json_events(raw_output: str) -> list[dict[str, object]]:
    """Parse opencode's ``--format json`` stdout into a list of event objects.

    Each non-blank line is expected to be one JSON object. Lines that
    aren't valid JSON, or that decode to something other than a JSON
    object (e.g. a stray log line, or a bare string/array), are silently
    skipped rather than raising — opencode's output stream isn't
    guaranteed to be pure JSON-lines.
    """
    events = []
    for line in raw_output.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


def _opencode_text_chunks(events: list[dict[str, object]]) -> list[str]:
    """Extract text parts from opencode's event stream.

    Collects the string at ``e["part"]["text"]`` from any event whose
    ``type == "text"``, preserving order.
    """
    chunks = []
    for e in events:
        if e.get("type") == "text":
            text = _safe_get(e, "part", "text")
            if isinstance(text, str) and text:
                chunks.append(text)
    return chunks


def _opencode_tool_use_events(
    events: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Filter opencode's event stream to tool_use events."""
    return [e for e in events if e.get("type") == "tool_use"]


def _raise_on_tool_use(
    events: list[dict[str, object]],
    *,
    context: str,
    allowed_tools: set[str] | frozenset[str] | None = None,
) -> None:
    """Raise :class:`BackendError` if any opencode event is a tool invocation.

    Defense in depth on top of per-agent permission config: a future agent
    or config could reintroduce the gap a permission deny closes today, and
    silently ignoring a tool_use event (the pre-fix behavior) is exactly how
    a swapped-in model's real shell/file actions went unnoticed.

    Args:
        events: Parsed opencode ``--format json`` events.
        context: Label for the failing caller, used in the error message.
        allowed_tools: Optional set of allowed tool names (e.g. read tools
            in grounded mode). Any invocation outside this set raises.

    Raises:
        BackendToolUseError: If any event in ``events`` has ``type ==
            "tool_use"`` outside ``allowed_tools``, naming the tools that
            were invoked.
    """
    tool_uses = _opencode_tool_use_events(events)
    if not tool_uses:
        return
    named_tools = sorted(
        {str(tool) for event in tool_uses if (tool := _safe_get(event, "part", "tool"))}
    )
    has_unknown = any(not _safe_get(event, "part", "tool") for event in tool_uses)
    if allowed_tools is not None:
        disallowed = [t for t in named_tools if t not in allowed_tools]
        if not disallowed and not has_unknown:
            return
        tools = [*disallowed, *(["unknown tools"] if has_unknown else [])]
    else:
        tools = [
            *named_tools,
            *(["unknown tools"] if has_unknown and named_tools else []),
        ]
    names = ", ".join(tools) if tools else "unknown tools"
    raise BackendToolUseError(
        f"{context} used tools instead of returning text: {names}"
    )


def _raise_on_emitted_tool_call(text: str, *, context: str) -> None:
    """Raise :class:`BackendError` if ``text`` looks like a leaked tool call.

    A text-only or tool-starved caller must never return a "critique" that is
    actually a model's rejected tool invocation. Some tool-hungry models
    respond to having no usable tool by emitting their attempted call as
    literal markup (XML or JSON-shaped) inside a text event instead of a real
    ``tool_use`` event — which :func:`_raise_on_tool_use` can't see. This is
    the second backstop for that leak.

    Detection combines two checks against :data:`_TOOL_CALL_LEAK_PATTERNS`,
    scanned up to :data:`_TOOL_CALL_LEAK_SCAN_LIMIT`:

    - At least one pattern must match a *closed* block (never a bare opening
      tag), so prose that only mentions tool-call syntax in passing never
      matches at all.
    - The matched block(s) must make up at least
      :data:`_TOOL_CALL_LEAK_DOMINANCE_RATIO` of the scanned text, so a
      critique that quotes/discusses a complete example snippet as one small
      part of much larger prose isn't treated the same as a response that
      *is* the leaked call.

    Args:
        text: The joined text chunks to inspect.
        context: Label for the failing caller, used in the error message.

    Raises:
        BackendToolUseError: If ``text`` is dominated by a leaked tool-call
            block.
    """
    scanned = text[:_TOOL_CALL_LEAK_SCAN_LIMIT]
    spans = sorted(
        (m.start(), m.end())
        for pattern in _TOOL_CALL_LEAK_PATTERNS
        for m in pattern.finditer(scanned)
    )
    if not spans:
        return
    merged: list[list[int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    matched_chars = sum(end - start for start, end in merged)
    if matched_chars / len(scanned) < _TOOL_CALL_LEAK_DOMINANCE_RATIO:
        return
    raise BackendToolUseError(f"{context} returned tool-call markup instead of prose")


def _finalize_text_response(chunks: list[str], *, context: str) -> str:
    """Join text chunks, apply the leaked-tool-call backstop, and return the result.

    Shared by both ``run_opencode`` variants (the generic one in this module
    and adversarial_review.py's adversary-agent one) so the two call sites can't
    drift out of sync with each other.

    Raises:
        BackendError: Via :func:`_raise_on_emitted_tool_call`.
    """
    text = "".join(chunks).strip()
    _raise_on_emitted_tool_call(text, context=context)
    return text


def run_opencode(
    prompt: str,
    *,
    model: str | None,
    timeout: float,
    mode: str = "text-only",
    target_dir: Path | None = None,
) -> str:
    """Run opencode's default agent (no ``--agent`` override) and return its text output.

    Generic invocation for callers that just want a plain completion (e.g.
    work_tracker.py's recap prose). adversarial_review.py's adversarial critique
    uses its own ``run_opencode`` with ``--agent adversary``, built on the
    same ``_run_command``/event-parsing helpers this module exports.

    Raises:
        BackendError: If the event stream contains a ``tool_use`` event (the
            agent took a real shell/file action instead of returning text),
            the returned text is dominated by leaked tool-call markup (an
            attempted tool call leaking through as text instead of a real
            ``tool_use`` event), or if it has no text chunks — either because
            an explicit error event was emitted, or because nothing
            recognizable was produced at all.

    Retries once, but only after an *output stall* — not after a full
    timeout. ``_run_command`` is passed ``stall_seconds=90`` (see its
    docstring): it streams the child's stdout and kills the process group the
    moment no byte has arrived for that window, then retries once. A gateway
    stall "never produces output — it only fails slower", so waiting the full
    timeout only fails slower; the 2026-09 efficiency analysis measured
    production-length retries (450s cap) succeeding 0 of 6, costing 2,107s.
    A *slow-but-progressing* run (bytes keep arriving inside each stall
    window) is not a stall and is left to run to its overall ``timeout``
    without a retry. An attempt that follows a stall is recorded in
    ``backend_calls.jsonl`` with ``fallback_reason="stall"`` — the reason names
    why this call followed a killed attempt, not that the retry then succeeded.

    Worst-case wall time for a single call is therefore ~2 × ``timeout``: an
    output stall is declared after ``stall_seconds`` of silence, which can
    land near the end of the first budget (last byte arrives just inside the
    ``timeout - stall_seconds`` window), and the one retry then gets a fresh
    full ``timeout``. A full timeout itself never retries, so it costs at
    most one ``timeout``.
    """
    check_prompt_size(prompt)
    kwargs: dict[str, object] = {}
    if mode != "text-only":
        kwargs["mode"] = mode
    if target_dir is not None:
        kwargs["target_dir"] = target_dir
    cmd = build_isolated_command("opencode", prompt, model=model, **kwargs)
    extra_env = isolated_command_env("opencode", mode=mode, target_dir=target_dir)
    with _track_backend_call(
        "opencode", model, prompt, mode=mode or "text-only", timeout_seconds=timeout
    ):
        _, stdout, stderr = _run_command(
            cmd,
            timeout,
            retries=1,
            stall_seconds=90,
            **({"extra_env": extra_env} if extra_env else {}),
        )
        events = _opencode_json_events(stdout)
        allowed = {"read", "grep", "glob"} if mode == "grounded" else None
        _raise_on_tool_use(events, context="opencode", allowed_tools=allowed)
        chunks = _opencode_text_chunks(events)
        if chunks:
            return _finalize_text_response(chunks, context="opencode")
        for e in events:
            if e.get("type") == "error":
                message = _safe_get(e, "error", "data", "message")
                raise BackendError(f"error: {message or e.get('error')}")
        raise _backend_failure("no text output", stderr=stderr, stdout=stdout)
