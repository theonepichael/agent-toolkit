#!/usr/bin/env python3
"""Pre-tool guard shared by every harness: refuse a write into a repository's
main checkout while a backlog item for that repository is in progress (except
a write under a repo-declared, gitignored provenance root -- see
``.guard-rails.json`` and the module's ``_declared_provenance_roots``), warn
when the current worktree's base has fallen behind ``origin/main`` (or
``origin/<integration_branch>`` for an item that declares one), (Bash,
Claude Code, agy and Copilot) deny the git-native ways to defeat the
no-commit-on-main git hook (``githooks/pre-commit`` / ``githooks-global/pre-commit``),
and require an active backlog-item claim before a write that points at an
in-progress item. It also denies a write into the question-answers data
directory and a Bash command naming that data path -- a deterrent against a
worker forging the foreman's answer, not a security boundary (any command
line naming the path is refused, including other commands' arguments).

Read-family tool calls are a third family: outside a worker session they are
a plain allow (pi's extension does not even call this script for them), and
in a marked worker session the shared worker policy denies one that names
the verifier token directory or searches a directory containing it (see
``worker_policy.denied_read_reason`` / ``is_verifier_parent``). The other two
families keep their existing rules.

Claude Code, agy and Copilot pipe their native hook payload in on stdin and
get their native verdict back on stdout. Pi and opencode already hold the
parsed values, so they pass them as flags and read a neutral JSON verdict.
Pi and opencode additionally pass ``--harness pi`` and ``--harness opencode``
respectively so their audit rows are attributable.

Write-family tool calls get the full R2/R3 check above. Bash calls get a
narrower check: blocking ``git commit`` itself by parsing a shell string was
shown to be bypassable (``bash -c``, a heredoc fed to ``sh``, a mid-word
backslash) and is not attempted here -- that job now belongs to the git hook,
which sees the fully shell-resolved state. What Bash *is* checked for is the
git-native ways to defeat that hook on a protected branch: ``--no-verify``,
overriding or redirecting ``core.hooksPath`` (``-c``, ``GIT_CONFIG_*`` env
vars, a plain ``git config`` mutation), and a direct write to
``.git/config``. Those hook-defeat checks are judged on each git
invocation's target repo (``cd``/``pushd``, subshell, ``git -C``, nested
shell), or session cwd when unresolved (shell/``mktemp`` var, glob) or the
target directory is missing, failing open when the branch is unknown;
whole-command forms (``GIT_CONFIG_*``, ``.git/config`` write, ``core.hooksPath``
substitution) use session cwd and ``git --git-dir=<main>/.git`` is a gap.
agy and Copilot get the same hook-defeat checks as Claude's
Bash tool, plus agy's and Copilot's ``sudo`` and ``rm -rf`` deny (mirroring
pi's guard-rails.ts, whose interactive confirm agy's ``--mode accept-edits``
workers cannot answer, and Copilot's workers have no equivalent for). Copilot
writes through ``apply_patch`` as well as ``create``/``edit``, so an
``apply_patch`` is a write to every path its patch body names and the whole
call is denied if any one of them is. The Bash claim check -- a shell write
into another session's claimed worktree -- is write-family only and does not
apply to any harness's Bash calls.

R4, the claim check: a write "points at" an in-progress backlog item when it
targets exactly one of the item's ``related_files`` paths, or lands in a
linked worktree attributed to the item by worktree provenance -- the
``$(git rev-parse --git-dir)/devstatus_item`` marker stamped by
``worktree.py`` (rename-proof, and a live marker attributes a worktree to
exactly one item so concurrent same-repo items never deny each other),
falling back to the slug-named branch heuristic where no live marker exists.
Such a write is denied
unless the calling session holds an active claim on that item. Session
identity is the claim's ``owner_pid`` -- the harness process the claim's
``work_tracker.py start`` run anchored to by walking its ancestor chain --
found alive in the guard process's own walked ancestor chain (or equal to
the walk's resolved owner, tolerating an extra spawn wrapper). On the same
machine, liveness is the only test: a live owner is active however old the
claim is, and a dead one is not. A claim from a different machine can only
be checked against its TTL. Nothing here mutates the backlog store; a dead
claim is recovered by re-running ``start``, which takes it over.

Accepted gaps: Bash-family calls can route a file mutation past the claim
check entirely (same bypassability as the commit check -- git-hook territory).
This is deliberate: a shell read cannot be told apart from a shell write by
parsing the command, and a parsing-based deny of Bash calls into a claimed
worktree also blocks another session's read-only inspection and its landing
of that worktree's branch. A git-side check (refuse a commit unless the
committing session holds the claim) is the fallback if a real collision ever
shows up, since it sees resolved state and leaves reads alone. Also, a harness
running inside a container/other PID namespace sees every claim as
foreign and is denied (kill-based liveness, as in work_tracker.py itself, also
tolerates PID reuse).

Two narrower gaps are accepted around a multi-path ``apply_patch``: the
one-time stale-base warning already remembered for an earlier path of the
same call is not withdrawn when a later path denies that call (so that
worktree's next write is suppressed as a repeat, without ever having shown the
warning), and the audit record names the first path rather than the one that
denied. Both are warning- or telemetry-only; no deny is missed either way.

In the live-checkout rule, a deliberate rebinding of a mktemp-assigned
variable in a way the raw-command text check does not see (eval, a function,
a sourced file) is not caught; the git hook remains the backstop.

Foreman worker sessions: when the launcher's ``AGENT_TOOLKIT_WORKER`` marker
is in the environment, a call the rules above allow also goes through the
worker policy in ``worker_policy.py``: foreman-only actions (push, merge into
the default branch, branch and worktree removal, tracker lifecycle commands,
driving other panes, toolkit data files) are denied, and approval-tier actions
(each ``git commit``, a dependency install, a write outside the worker's
repository) are allowed only by consuming a one-shot approval the foreman
wrote with ``herdr_queue_runner.py grant``. A write inside the worker's
repository is denied until the worker's own item is in progress (a missing
item or unreadable store denies too), naming ``work_tracker.py start`` as the
fix. A worker session skips the fast path and fails closed: an error, or no
verdict within ``WORKER_GUARD_DEADLINE_S``, denies the call. Interactive
sessions are unchanged.

Usage:
    guard_rails.py --harness claude|agy|copilot        read stdin, write that harness's verdict
    guard_rails.py --harness pi --tool T --cwd D --path P
                                                       pi's write/read-family form, audit-labelled
    guard_rails.py --harness pi --tool bash --cwd D --command C
                                                       pi's bash-family form, audit-labelled
    guard_rails.py --harness opencode --tool T --cwd D --path P
                                                       opencode's write-family form, audit-labelled
    guard_rails.py --harness opencode --tool bash --cwd D --command C
                                                       opencode's bash-family form, audit-labelled
    guard_rails.py --tool T --cwd D --path P           neutral write-family form
    guard_rails.py --tool bash --cwd D --command C     neutral bash-family form

Flags
  --harness NAME  name the calling harness: claude/agy/copilot read that
                  harness's payload on stdin and answer in its shape; pi and
                  opencode use the neutral flag form and only label the audit
                  trail
  --tool NAME     tool name for the neutral form; bash takes --command,
                  write/read/grep take --path
  --cwd DIR       session working directory, for the neutral form
  --path PATH     target file path, for the neutral write/read-family forms
  --command CMD   shell command, for the neutral bash-family form
  --quiet, -q     suppress non-essential output
  --verbose, -v   emit extra diagnostic messages to stderr

Environment
  GUARD_RAILS_OFF=1    disable every rule
  GUARD_RAILS_NO_FAST_PATH=1
                       force the full path; diagnostic/testing
  AGENT_TOOLKIT_WORKER=<slug>, AGENT_TOOLKIT_WORKER_ROOT=<dir>
                       set by herdr_queue_runner.py launch on a worker's tab:
                       apply the worker policy and fail closed
  GUARD_RAILS_STORE    path to an alternate backlog store, for exercising the
                       guard against a throwaway store. Resolved by
                       backlog_claim_lookup.backlog_items_path() -- that
                       module is the single source of truth for this
                       contract and owns the store reading this script used
                       to duplicate.

Every delivered verdict is also appended, best-effort, to a durable JSONL
audit trail at ``~/.agent-toolkit/data/guard_rails_audit.jsonl`` (fields: ``ts``,
``harness``, ``tool``, redacted ``target``, ``rule``, ``decision``; in a
foreman worker session also ``worker``, the ``AGENT_TOOLKIT_WORKER`` slug, and
a per-call ``nonce`` so two denies in one clock tick stay distinct). That
write happens strictly after the verdict is on stdout and can never alter
or suppress it.

The stale-base warning is deduped: the guard remembers, per worktree, the
upstream commit it last warned about in ``guard_rails_stale_base.json`` under
the state directory (``$XDG_STATE_HOME/agent-toolkit``), so repeated writes
into one behind worktree stop repeating it. A suppressed repeat is delivered
as ``allow`` with rule ``stale-worktree-base-repeat``; a worktree whose base
moves warns again. Every state read and write is best-effort and fails open
toward warning.

Set ``GUARD_RAILS_OFF=1`` in the environment the harness is launched from to
disable every rule. It is intentionally not reachable from an agent's own
shell: hooks are spawned by the host process, so a tool call's ``export``
never reaches this script.
"""

# ruff: noqa: E402 -- the fast path below must run before the heavy imports.

import io
import json
import os
import re
import sys

# Hooks run bare `python3`. Below 3.12 this module crashes at import with
# exit 1, which no harness treats as a deny, so the guard would silently fail
# open. Deny in each harness's own shape instead. Everything down to this
# block must stay parseable by old interpreters (test_python_floor_guards).
if sys.version_info < (3, 12):  # noqa: UP036 -- the point is catching an older bare python3
    _old_reason = (
        f"agent-toolkit guard cannot run, so it denies: python3 on PATH is "
        f"{sys.version_info[0]}.{sys.version_info[1]}, needs 3.12+. "
        "Make python3 resolve to 3.12+ (e.g. uv python install 3.14 --default), "
        "then restart the session."
    )
    _old_harness = ""
    if "--harness" in sys.argv[1:-1]:
        _old_harness = sys.argv[sys.argv.index("--harness") + 1]
    if _old_harness == "claude":
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": _old_reason,
                    }
                }
            )
        )
        sys.exit(0)
    if _old_harness == "copilot":
        # Copilot honours the exit code only; see render().
        print(
            json.dumps(
                {
                    "decision": "deny",
                    "reason": _old_reason,
                    "permissionDecision": "deny",
                    "permissionDecisionReason": _old_reason,
                }
            )
        )
        sys.exit(2)
    print(json.dumps({"decision": "deny", "reason": _old_reason}))
    sys.exit(0)

WRITE_TOOLS = {
    "write",
    "edit",
    "multiedit",
    "notebookedit",
    "write_to_file",
    "replace_file_content",
    "create",
    "str_replace_editor",
    "apply_patch",
}
# Read-family names from the harnesses whose pre-tool hooks reach this guard:
# pi ``read``/``grep``, Copilot ``view``/``rg``/``grep``, agy ``view_file``.
# Claude's ``Read`` also lands here (the family is case-insensitive), which
# extends the same worker deny to it without a separate rule.
READ_TOOLS = {"read", "grep", "view", "view_file", "rg"}


def tool_family(name: object) -> str:
    """Collapse a harness's tool name to a family. Harnesses disagree on
    spelling -- Claude Code says ``Edit``, agy says ``replace_file_content``,
    opencode and Pi say ``edit`` -- so nothing matches a literal name."""
    if not isinstance(name, str):
        return ""
    lowered = name.strip().lower()
    if lowered in WRITE_TOOLS:
        return "write"
    if lowered in ("bash", "run_command"):
        return "bash"
    if lowered in READ_TOOLS:
        return "read"
    return ""


def _layout_error_reason() -> str | None:
    """Return a blocking reason if the layout cannot be resolved right now.

    Checked per call, so a pointer that breaks after this process started
    still blocks. Imports its two modules lazily: the fast path calls this
    before the rest of this script's imports have run.
    """
    import agent_toolkit_paths  # noqa: PLC0415
    import backlog_claim_lookup  # noqa: PLC0415

    try:
        agent_toolkit_paths.path_for("guard-rail-log")
    except agent_toolkit_paths.LayoutError as exc:
        return str(exc)
    claim_error = backlog_claim_lookup.layout_error()
    if claim_error is not None:
        return str(claim_error)
    return None


def _audit_record(
    harness: str, tool: str, target: str, rule: str, decision: str
) -> dict[str, object]:
    """Build one audit-trail record (see :func:`_audit_verdict`)."""
    from datetime import UTC, datetime  # noqa: PLC0415

    import cli_common  # noqa: PLC0415

    record: dict[str, object] = {
        "ts": datetime.now(UTC).isoformat(),
        "harness": harness,
        "tool": tool,
        "target": cli_common.redact_secrets(target),
        "rule": rule,
        "decision": decision,
    }
    # Read the marker directly: the fast path calls this helper before the
    # heavy imports, and worker sessions never take that path anyway.
    worker = os.environ.get(_WORKER_ENV, "").strip()
    if worker:
        from uuid import uuid4  # noqa: PLC0415

        record["worker"] = worker
        record["nonce"] = uuid4().hex
    return record


def _append_audit_record(record: dict[str, object]) -> None:
    """Append ``record`` to the guard-rail log without ever blocking the
    verdict already on stdout."""
    import agent_toolkit_paths  # noqa: PLC0415
    import cli_common  # noqa: PLC0415
    import migration_lock  # noqa: PLC0415

    # Telemetry never blocks the verdict: if the migration lock refuses the
    # append, the line is skipped and the refusal is recorded instead.
    # The log path is resolved inside the scope, so a layout flip cannot fall
    # between resolving it and appending. A broken layout skips the line.
    try:
        with migration_lock.shared("guard-rail-log", quiet=True):
            log_path = agent_toolkit_paths.path_for("guard-rail-log")
            cli_common.append_jsonl(log_path, record)
    except agent_toolkit_paths.LayoutError:
        return
    except migration_lock.MigrationLockBusy as exc:
        migration_lock.observe(
            "guard-rail-log", "refused-telemetry", str(exc), quiet=True
        )


# ── fast path ───────────────────────────────────────────────────────────────
# About 80% of guard calls are Bash commands that cannot trip any bash rule,
# or tools the guard doesn't act on. Their verdict is a plain allow, but the
# full path pays for every import below first. The fast path answers exactly
# those calls before those imports run, with byte-identical stdout, exit code
# and audit record. Anything it is not certain about falls through, stdin
# restored, to main().

# Every bash deny rule needs one of these after quotes, backslashes and
# whitespace are deleted and the text is lower-cased. The deletions make the
# check a superset of the shlex-token view the rules use, so splicing such as
# con""fig or --no-ver\ify still counts as a trigger.
_BASH_TRIGGERS = (
    "config",
    "--no-verify",
    "hookspath",
    "checkout",
    "switch",
    "data/question-answers",
)
# worker_policy.WORKER_ENV, spelled here because the fast path runs before
# that module's imports; test_worker_policy pins the two together.
_WORKER_ENV = "AGENT_TOOLKIT_WORKER"
_NEUTRAL_ALLOW = json.dumps({"decision": "allow", "reason": ""})
_HARNESS_ALLOW = {
    "claude": json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse"}}),
    "agy": json.dumps({"decision": "allow"}),
    "copilot": json.dumps({"decision": "allow"}),
}
# Harnesses that call the neutral flag form but still want the audit trail
# attributed to them by name. They never read stdin (they already hold the
# parsed values); --harness here only labels the audit record, it does not
# switch them to the stdin payload form.
_NEUTRAL_HARNESSES = frozenset({"pi", "opencode"})


def bash_trigger_free(command: str) -> bool:
    """Whether ``command`` provably cannot trip any bash-family deny rule."""
    squashed = "".join(
        ch for ch in command if ch not in "'\"\\" and not ch.isspace()
    ).lower()
    return not any(trigger in squashed for trigger in _BASH_TRIGGERS)


# ``sudo`` is denied for the harnesses with no layer between the hook and the
# shell that can ask -- agy's and Copilot's shell tools -- matching pi's
# guard-rails.ts ``/\bsudo\b/i`` (word-boundary, case-insensitive).
_SUDO_RE = re.compile(r"\bsudo\b", re.IGNORECASE)
# An ``rm`` invocation and its argument run, up to a shell control operator or
# a newline -- the same boundary pi's guard-rails.ts uses, plus the newline so
# a line-separated second ``rm -rf`` is not swallowed behind the first line's
# ``--`` filename marker (whatever follows a newline belongs to a new command).
_DANGEROUS_RM_RE = re.compile(r"\brm\s+([^;&|`$()\n]+)", re.IGNORECASE)
# The unattended foreman's grant (``herdr_queue_runner.py authority grant`` /
# ``revoke``) is the operator's to give; the Claude seeds deny it too. Friction
# against an accidental self-grant, not a boundary: like every bash-text check
# here, an interpreter or a redirect gets past it.
_AUTHORITY_GRANT_RE = re.compile(
    r"\bherdr_queue_runner(?:\.py)?\s+authority\s+(?:grant|revoke)\b"
)


def _is_dangerous_rm(command: str) -> bool:
    """Whether ``command`` carries an ``rm`` run with both a recursive and a
    force flag, mirroring pi's guard-rails.ts ``isDangerousRm`` (case-
    insensitive throughout). The flag section ends at whitespace-``--``-
    whitespace, so ``rm -- -rf`` -- where ``-rf`` is a filename, not a flag --
    has no flags and is not dangerous. A backslash-newline is a shell line
    continuation, collapsed to a space first so ``rm -r \\`` + newline +
    ``-f /x`` (``rm -r -f /x``) is still caught."""
    command = re.sub(r"\\\n", " ", command)
    for match in _DANGEROUS_RM_RE.finditer(command):
        args = match.group(1) or ""
        flag_section = re.split(r"\s--\s", f" {args}", maxsplit=1)[0]
        has_r = bool(
            re.search(r"(?:^|\s)-[a-zA-Z]*r", flag_section, re.IGNORECASE)
        ) or bool(re.search(r"(?:^|\s)--recursive\b", flag_section, re.IGNORECASE))
        has_f = bool(
            re.search(r"(?:^|\s)-[a-zA-Z]*f", flag_section, re.IGNORECASE)
        ) or bool(re.search(r"(?:^|\s)--force\b", flag_section, re.IGNORECASE))
        if has_r and has_f:
            return True
    return False


# ── Copilot payload decoding, shared by the fast path and parse_payload ──────
# Copilot nests its tool arguments in the hook payload as a JSON *string*, and
# ``apply_patch``'s whole argument is a bare patch body rather than an object.
# Both live here, above the fast-path boundary, so the two callers cannot
# disagree about what a payload means.
_PATCH_PATH_RE = re.compile(
    r"^\*\*\* (?:Add|Update|Delete) File: (.+)$|^\*\*\* Move to: (.+)$",
    re.MULTILINE,
)


def _is_apply_patch(name: object) -> bool:
    """Whether ``name`` is Copilot's ``apply_patch`` tool, whose argument is a
    bare patch body rather than an argument object."""
    return isinstance(name, str) and name.strip().lower() == "apply_patch"


def _copilot_args(name: object, raw: object) -> dict[str, object] | str | None:
    """Decode Copilot's ``toolArgs``. Returns the argument dict, the patch
    body (``apply_patch`` only), or None for a malformed payload -- which the
    caller turns into an allow, like every other shape it cannot attribute."""
    if isinstance(raw, str):
        try:
            decoded: object = json.loads(raw)
        except ValueError:
            return raw if _is_apply_patch(name) else None
    elif isinstance(raw, dict):
        return raw
    else:
        # Falsy non-dicts used to fall through ``raw or {}`` to an empty
        # argument set; a truthy non-dict raised on ``.get`` and allowed.
        return {} if not raw else None
    if isinstance(decoded, str):
        # Only apply_patch's argument is a bare string; for every other tool a
        # string is as malformed as it always was.
        return decoded if _is_apply_patch(name) else None
    if isinstance(decoded, dict):
        return decoded
    return None


def _copilot_fields(
    payload: dict[str, object],
) -> tuple[object, dict[str, object] | str | None, str] | None:
    """The three things every Copilot payload must yield: the tool name, its
    decoded arguments, and the session directory. None when the payload cannot
    be attributed (malformed args, a non-string directory).

    The directory comes from ``cwd``, falling back to ``workingDirectory`` --
    the name GitHub's hook reference documents -- when ``cwd`` is missing or
    empty. A non-string ``cwd`` stays malformed rather than falling back."""
    name = payload.get("toolName")
    args = _copilot_args(name, payload.get("toolArgs"))
    if args is None:
        return None
    raw_cwd = payload.get("cwd")
    if raw_cwd is None or raw_cwd == "":
        raw_cwd = payload.get("workingDirectory")
    if raw_cwd is not None and not isinstance(raw_cwd, str):
        return None
    return name, args, raw_cwd or ""


def _patch_paths(patch_text: str, cwd: str) -> tuple[str, ...]:
    """Every file path a Copilot ``apply_patch`` body names, in the order it
    names them. A relative path resolves against the session directory, a
    header naming nothing is dropped, and a repeated path is kept once. No
    ``realpath``: the repository walk above relies on the lexical ``dirname``
    so an escape symlink still reaches the main-checkout check."""
    paths: list[str] = []
    for match in _PATCH_PATH_RE.finditer(patch_text):
        path = (match.group(1) or match.group(2) or "").strip()
        if not path:
            continue
        path = os.path.expanduser(path)
        if cwd and not os.path.isabs(path):
            path = os.path.join(cwd, path)
        paths.append(path)
    return tuple(dict.fromkeys(paths))


def _fast_decide(
    argv: list[str], raw: str | None
) -> tuple[str, dict[str, object]] | None:
    """Return (stdout line, audit record) for a call the fast path can
    answer, or None to fall through. Writes nothing."""
    off = os.environ.get("GUARD_RAILS_OFF") == "1"
    if not off and os.environ.get(_WORKER_ENV, "").strip():
        # A worker session's Bash calls go through the worker policy, which
        # matches far more than the triggers above; never short-cut them.
        return None
    if raw is None:  # neutral bash form, already shape-checked by the caller
        if argv[0] == "--harness":  # --harness pi --tool bash --cwd D --command C
            harness, cwd, command = argv[1], argv[5], argv[7]
        else:
            harness, cwd, command = "", argv[3], argv[5]
        if cwd.startswith("-") or command.startswith("-"):
            return None
        if not bash_trigger_free(command):
            return None
        tool, target, out = "bash", command, _NEUTRAL_ALLOW
        rule = "GUARD_RAILS_OFF" if off else "default-allow"
    else:
        harness = argv[1]
        payload = json.loads(raw or "{}")
        if not isinstance(payload, dict):
            return None
        if harness == "claude":
            args = payload.get("tool_input") or {}
            if not isinstance(args, dict):
                return None
            path = args.get("file_path") or args.get("path") or ""
            raw_cwd = payload.get("cwd")
            if (
                not isinstance(path, str)
                or raw_cwd is not None
                and not isinstance(raw_cwd, str)
            ):
                return None
            cwd = raw_cwd or ""
            family = tool_family(payload.get("tool_name"))
        elif harness == "agy":
            call = payload.get("toolCall") or {}
            if not isinstance(call, dict):
                return None
            args = call.get("args") or {}
            if not isinstance(args, dict):
                return None
            family = tool_family(call.get("name"))
        else:
            family = tool_family(payload.get("toolName"))
        if family == "write":
            return None
        out = _HARNESS_ALLOW[harness]
        if family == "bash" and harness in ("claude", "agy", "copilot"):
            if harness == "copilot":
                # Decoded here, not before the family dispatch: a non-bash
                # Copilot tool with malformed args is still a fast-path allow.
                fields = _copilot_fields(payload)
                if fields is None:
                    return None
                _, decoded, _ = fields
                if not isinstance(decoded, dict):
                    return None
                target_path = decoded.get("path") or decoded.get("file_path") or ""
                if not isinstance(target_path, str):
                    return None
                raw_command = decoded.get("command")
            else:
                raw_command = (
                    args.get("CommandLine") if harness == "agy" else args.get("command")
                )
            if raw_command is not None and not isinstance(raw_command, str):
                return None
            command = raw_command or ""
            if (
                harness in ("agy", "copilot")
                and not off
                and (_SUDO_RE.search(command) or _is_dangerous_rm(command))
            ):
                return None
            if not bash_trigger_free(command):
                return None
            tool, target = "bash", command
            rule = "GUARD_RAILS_OFF" if off else "default-allow"
        else:  # read, or any other family no bash/write rule acts on
            # A read only needs the allow here: pi does not call the guard
            # outside a worker session, and a worker never takes the fast
            # path. Parsing the target twice buys nothing.
            tool, target, rule = "", "", "default-allow"
            tool, target, rule = "", "", "default-allow"
    if not off and _layout_error_reason() is not None:
        return None
    return out, _audit_record(harness, tool, target, rule, "allow")


def _fast_path(argv: list[str]) -> bool:
    """Answer a trivially-allowed call before the heavy imports; True when
    it did. Fall-through is only possible before the first byte of output."""
    if os.environ.get("GUARD_RAILS_NO_FAST_PATH") == "1":
        return False
    harness_form = (
        len(argv) == 2 and argv[0] == "--harness" and argv[1] in _HARNESS_ALLOW
    )
    neutral_form = (
        len(argv) == 6
        and argv[0::2] == ["--tool", "--cwd", "--command"]
        and argv[1] == "bash"
    )
    labelled_neutral_form = (
        len(argv) == 8
        and argv[0] == "--harness"
        and argv[1] in _NEUTRAL_HARNESSES
        and argv[2::2] == ["--tool", "--cwd", "--command"]
        and argv[3] == "bash"
    )
    if not (harness_form or neutral_form or labelled_neutral_form):
        return False
    raw = sys.stdin.read() if harness_form else None
    try:
        decided = _fast_decide(argv, raw)
    except Exception:
        decided = None
    if decided is None:
        if raw is not None:
            sys.stdin = io.StringIO(raw)
        return False
    out, record = decided
    print(out)
    sys.stdout.flush()
    _append_audit_record(record)
    return True


if __name__ == "__main__" and _fast_path(sys.argv[1:]):
    sys.exit(0)

# The imports below run only when the fast path fell through (or on import),
# which is the point: see the fast path comment above.
import argparse
import contextlib
import signal
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from pathlib import Path

import agent_toolkit_paths
import cli_common
import migration_lock
import worker_policy
from backlog_claim_lookup import BacklogClaimLookup, ClaimInfo, LocalClaimLookup
from worktree_provenance import read_marker, worktree_points_at_item

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "writer"

PROTECTED_BRANCHES = {"main", "master"}
GIT_TIMEOUT = 2.0

# Shell control operators a value-token scan must stop at -- past one of
# these, whatever follows belongs to a different command, not an argument to
# the git-config invocation being scanned (e.g. `git config core.hooksPath ||
# echo unset` must read as a plain read, not a write with value `||`).
_CONTROL_OPERATORS = {"&&", "||", "|", ";", ">", ">>", "<", "\n"}


@dataclass(frozen=True)
class Request:
    """A normalized tool call: what family, from where, against which path
    (write-family) or command (bash-family).

    ``paths`` carries every target of a multi-target write -- a Copilot
    ``apply_patch`` names one path per hunk -- and is empty for every
    single-target call, which uses ``path`` alone."""

    tool: str
    cwd: str
    path: str
    command: str = ""
    paths: tuple[str, ...] = ()
    # The harness's original tool name: search tools (grep/rg) treat an
    # empty path as the cwd and must also reject a search rooted above the
    # verifier directory. The family alone cannot tell them from a read.
    name: str = ""


@dataclass(frozen=True)
class Verdict:
    decision: str  # allow | deny | warn
    reason: str = ""
    # Which guard rule produced this verdict, for the audit trail -- e.g.
    # "GUARD_RAILS_OFF" when the guard is disabled. Empty for a plain
    # default allow (no specific rule matched).
    rule: str = ""


@dataclass(frozen=True)
class RepoInfo:
    toplevel: str
    common_dir: str
    is_worktree: bool
    is_bare: bool
    branch: str
    # Linked-worktree git metadata dir (where the provenance marker lives)
    # and the slug stamped there. Both defaulted: the many existing test
    # fixtures construct RepoInfo with the original five fields, and for
    # them the marker simply reads as absent.
    git_dir: str = ""
    marker_slug: str | None = None


# Question-answers data directory: a worker shares the OS user with the
# foreman, so this deny is a deterrent against forging an answer file rather
# than a security boundary. The bash match requires path-component boundaries
# so `metadata/question-answers` and `data/question-answers-evil` stay allowed.
_QUESTION_ANSWERS_DATA_RE = re.compile(
    r"""(?:^|[\s/'"=:(,{<>|&;}\x60])data/question-answers(?:[/\s'"):;|&<>},\x60]|$)"""
)


def _question_answers_write_deny(req: Request) -> Verdict | None:
    """Deny a write-family target at or under the question-answers data dir."""
    directory = os.path.realpath(agent_toolkit_paths.path_for("question-answers"))
    for path in req.paths or (req.path,):
        if not path:
            continue
        try:
            target = _absolutize(path, req.cwd)
        except (OSError, ValueError):
            continue
        if target == directory or target.startswith(directory + os.sep):
            return Verdict(
                "deny",
                "Refusing to write into the question-answers data directory: "
                "it holds the foreman's answers to the question tool.",
                rule="question-answers-write",
            )
    return None


def _absolutize(value: str, base: str) -> str:
    """``git -C <dir> rev-parse --git-common-dir`` prints relative to <dir>,
    not to this process's cwd, so a bare realpath() would resolve ``.git``
    against wherever the guard happens to be running and produce a path that
    does not exist."""
    value = os.path.expanduser(value)
    if not os.path.isabs(value):
        value = os.path.join(base, value)
    return os.path.realpath(value)


def common_dir_of(directory: str) -> str | None:
    """Canonical git common directory for a path, or None if it is not in a
    repo. Two paths share a repository exactly when this value matches -- a
    linked worktree and its main checkout have different toplevels but the
    same common dir, which is why toplevel comparison cannot be used."""
    if not directory:
        return None
    proc = cli_common.run_git(
        ["rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=directory,
        timeout=GIT_TIMEOUT,
    )
    out = None if proc is None or proc.returncode != 0 else proc.stdout.strip()
    if out:
        return os.path.realpath(out)
    # A git old enough to refuse --path-format still answers the plain form.
    proc = cli_common.run_git(
        ["rev-parse", "--git-common-dir"], cwd=directory, timeout=GIT_TIMEOUT
    )
    out = None if proc is None or proc.returncode != 0 else proc.stdout.strip()
    if not out:
        return None
    return _absolutize(out, directory)


def repo_info(directory: str) -> RepoInfo | None:
    """Classify a directory: which repo, worktree or main checkout, bare or
    not, and on which branch. None when it is not a repository at all, or
    when git is too old to answer (``--git-common-dir`` needs git >= 2.5) --
    in which case the guard says so on stderr rather than guessing."""
    if not directory:
        return None
    proc = cli_common.run_git(
        ["rev-parse", "--git-dir", "--git-common-dir", "--is-bare-repository"],
        cwd=directory,
        timeout=GIT_TIMEOUT,
    )
    out = None if proc is None or proc.returncode != 0 else proc.stdout.strip()
    if not out:
        return None
    lines = out.splitlines()
    if len(lines) < 3:
        print(
            "[guard-rails] git did not report --git-common-dir; R2 is inert here",
            file=sys.stderr,
        )
        return None
    git_dir = _absolutize(lines[0], directory)
    common_dir = _absolutize(lines[1], directory)
    is_bare = lines[2].strip() == "true"
    toplevel_proc = cli_common.run_git(
        ["rev-parse", "--show-toplevel"], cwd=directory, timeout=GIT_TIMEOUT
    )
    toplevel = (
        toplevel_proc.stdout.strip()
        if toplevel_proc is not None and toplevel_proc.returncode == 0
        else ""
    )
    branch_proc = cli_common.run_git(
        ["branch", "--show-current"], cwd=directory, timeout=GIT_TIMEOUT
    )
    branch = (
        branch_proc.stdout.strip()
        if branch_proc is not None and branch_proc.returncode == 0
        else ""
    )
    is_worktree = git_dir != common_dir
    # Read the per-worktree provenance marker once, at snapshot time -- never
    # per in-progress item; _evaluate_claim's loop must stay git/disk-free.
    # Main checkouts never consult a marker (write_marker refuses one there;
    # R2 owns main-checkout enforcement anyway).
    marker = read_marker(Path(git_dir)) if is_worktree and not is_bare else None
    return RepoInfo(
        toplevel=toplevel,
        common_dir=common_dir,
        is_worktree=is_worktree,
        is_bare=is_bare,
        branch=branch,
        git_dir=git_dir,
        marker_slug=marker,
    )


def _repo_info_at_or_above(directory: str) -> RepoInfo | None:
    """Classify the repo containing ``directory`` by walking up the lexical
    path (``os.path.dirname``, never following symlinks) until git can answer.

    ``repo_info`` fails on a not-yet-created directory (``git -C`` cannot
    enter it) and on a symlink out of the repo (``git -C`` follows it and
    finds no repo) alike. Both must keep climbing to a real ancestor inside
    the repo rather than fall through to evaluate's fail-open allow, or a
    provenance write into a new subdir -- or an escape symlink -- would never
    reach the main-checkout check at all."""
    current = directory
    while current:
        info = repo_info(current)
        if info is not None:
            return info
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent
    return None


def _item_directories(item: dict) -> list[str]:
    """Deduplicated parent directories of an item's related_files. An item
    routinely lists several files in one repo; without dedup each one costs
    its own git call and its own timeout."""
    seen: dict[str, None] = {}
    for entry in item.get("related_files") or []:
        path = entry.get("path") if isinstance(entry, dict) else entry
        if not isinstance(path, str) or not path:
            continue
        seen.setdefault(os.path.dirname(path) or path, None)
    return list(seen)


def _busy_item(common_dir: str, items: list[dict]) -> str | None:
    """Slug of an in-progress item belonging to this repository, if any."""
    for item in items:
        for directory in _item_directories(item):
            if common_dir_of(directory) == common_dir:
                return str(item.get("id") or "?")
    return None


def _guard_marker_data(
    info: RepoInfo,
) -> tuple[dict[str, object] | None, str | None]:
    """(parsed marker, problem); the shared reader keeps absent, declared and
    malformed distinct. Frozen checks fail closed on a problem."""
    return cli_common.guard_marker_data(info.toplevel)


def _no_egress_declaration(info: RepoInfo) -> worker_policy.GlobList:
    """The repo's no-egress declaration; a marker problem fails closed."""
    data, problem = _guard_marker_data(info)
    if problem:
        return worker_policy.GlobList(True, problem=problem)
    return worker_policy.parse_no_egress(data)


def _frozen_declaration(info: RepoInfo) -> worker_policy.GlobList:
    """The repo's frozen-file declaration; a problem fails closed."""
    data, problem = _guard_marker_data(info)
    if problem:
        return worker_policy.GlobList(True, problem=problem)
    return (
        worker_policy.parse_frozen_files(data)
        if data is not None
        else worker_policy.GlobList(False)
    )


def _counted_declaration(info: RepoInfo) -> worker_policy.CountedCommands:
    """The repo's counted-command declaration; a marker problem fails closed."""
    data, problem = _guard_marker_data(info)
    if problem:
        return worker_policy.CountedCommands(True, problem=problem)
    return (
        worker_policy.parse_counted_commands(data)
        if data is not None
        else worker_policy.CountedCommands(False)
    )


def _worker_launch_check(scripts: list[list[str]], cwd: str) -> tuple[int, str | None]:
    """Counted commands and declaration problem from the one existing
    traversal's scripts; one declaration lookup uses the call's cwd."""
    info = _repo_info_at_or_above(cwd)
    if info is None or not info.toplevel:
        return 0, None
    declaration = _counted_declaration(info)
    if not declaration.declared or not scripts:
        return 0, None
    if declaration.problem:
        return len(scripts), declaration.problem  # fail closed for any program
    return sum(worker_policy.counted_match(s, declaration) for s in scripts), None


def _declared_path_hit(
    path: str,
    cwd: str,
    declaration_of: Callable[[RepoInfo], worker_policy.GlobList] = _frozen_declaration,
    classify: Callable[
        [str, worker_policy.GlobList], worker_policy.Match | None
    ] = worker_policy.classify_frozen_write,
) -> worker_policy.Match | None:
    """Match lexical and resolved paths against the repo holding the file."""
    infos = [
        _repo_info_at_or_above(cwd),
        _repo_info_at_or_above(os.path.dirname(path) or cwd),
    ]
    resolved = os.path.realpath(path)
    infos.append(_repo_info_at_or_above(os.path.dirname(resolved) or cwd))
    for info in infos:
        if info is None or not info.toplevel:
            continue
        declaration = declaration_of(info)
        if not declaration.declared:
            continue
        top = os.path.realpath(info.toplevel)
        candidates = [os.path.abspath(path), resolved]
        for candidate in candidates:
            relative = os.path.relpath(candidate, top).replace(os.sep, "/")
            if relative == ".." or relative.startswith("../"):
                continue  # an outside-repo path keeps the outside-write rule
            hit = classify(relative, declaration)
            if hit is not None:
                return hit
    return None


def _egress_script_hit(script: list[str], cwd: str) -> worker_policy.Match | None:
    """Hard deny for a normalized egress script in a declaring repo.

    A relative operand after an unresolvable ``cd`` is not checked; absolute
    operands still resolve.
    """
    if not worker_policy.egress_script(script):
        return None
    info = _repo_info_at_or_above(cwd)
    declaration = (
        _no_egress_declaration(info) if info else worker_policy.GlobList(False)
    )
    if declaration.problem:
        return worker_policy.classify_no_egress(".guard-rails.json", declaration)
    for operand in worker_policy.egress_operands(script):
        path = operand if os.path.isabs(operand) else os.path.join(cwd, operand)
        hit = _declared_path_hit(
            path, cwd, _no_egress_declaration, worker_policy.classify_no_egress
        )
        if hit is not None:
            return hit
    return None


def _declared_provenance_roots(info: RepoInfo) -> list[str]:
    """Absolute realpaths of provenance roots declared in ``.guard-rails.json``.
    A missing, symlinked, unreadable or unparseable marker is dropped, as is a
    root that is empty, absolute, the repo root or escapes via ``..``."""
    data, _problem = _guard_marker_data(info)
    if data is None:
        return []
    roots = data.get("provenance_roots")
    if not isinstance(roots, list):
        return []
    toplevel_real = os.path.realpath(info.toplevel)
    top_path = Path(toplevel_real)
    resolved: list[str] = []
    for raw in roots:
        if not isinstance(raw, str) or not raw:
            continue
        if os.path.isabs(raw):
            continue
        norm = os.path.normpath(raw)
        if norm in (".", "..") or norm.startswith(".." + os.sep):
            continue
        try:
            root_real = os.path.realpath(os.path.join(info.toplevel, raw))
        except (OSError, ValueError):
            continue
        root_path = Path(root_real)
        # A root that resolves to the repo root (e.g. ".", or an in-repo
        # symlink pointing at ".") would widen the exception to every ignored
        # path; a root that escapes the repo (symlink out) is untrustworthy.
        if root_path == top_path or top_path not in root_path.parents:
            continue
        resolved.append(root_real)
    return resolved


def _git_ignored(path: str, toplevel: str) -> bool:
    """Whether git's exclude machinery ignores ``path`` (so it is untracked
    and not to be committed). ``check-ignore`` exits 0 for an ignored path and
    never reports a tracked file, so this doubles as the tracked-stays-refused
    check. Bounded and fail-closed (False on error)."""
    if not path or not toplevel:
        return False
    result = cli_common.run_git(
        ["check-ignore", "-q", "--", path], cwd=toplevel, timeout=GIT_TIMEOUT
    )
    return result is not None and result.returncode == 0


def _is_declared_provenance(path: str, info: RepoInfo) -> bool:
    """Whether ``path`` is a write the provenance allowlist permits in a busy
    main checkout: under a repo-declared provenance root (component-aware, on
    the symlink-resolved path -- the same resolution _pointed_at uses) AND
    ignored by git on that same resolved path, so a write through an ignored
    symlink cannot land on a tracked target inside the root."""
    if not path:
        return False
    roots = _declared_provenance_roots(info)
    if not roots:
        return False
    target_real = Path(os.path.realpath(path))
    for root in roots:
        root_path = Path(root)
        if target_real != root_path and root_path not in target_real.parents:
            continue
        # Check gitignore on the RESOLVED path: a write lands where the
        # symlinks point, so an ignored symlink to a tracked file must not
        # read as an ignored destination.
        if _git_ignored(str(target_real), info.toplevel):
            return True
    return False


def _related_paths(item: dict) -> list[str]:
    """Deduplicated related_files path strings of an item."""
    seen: dict[str, None] = {}
    for entry in item.get("related_files") or []:
        path = entry.get("path") if isinstance(entry, dict) else entry
        if isinstance(path, str) and path:
            seen.setdefault(path, None)
    return list(seen)


def _session_identity() -> tuple[str, int, list[int]]:
    """(machine_id, owner_pid, ancestor pids) of this guard process.

    The guard runs as a child of the harness process -- directly for the
    hook-spawning harnesses, in-process for pi/opencode's extension spawns
    -- so the same ancestor walk a claim's ``work_tracker.py start`` used
    anchors both to the same owner. work_tracker_impl is imported lazily so a
    repo with no in-progress items never pays the import.
    """
    import work_tracker_impl

    owner, ancestors = work_tracker_impl._find_owner_pid()
    chain = [int(a["pid"]) for a in ancestors]
    return work_tracker_impl.machine_id(), owner, chain


def _claim_is_active(
    claim: ClaimInfo | None, current_machine: str, owner_pid: int, chain: list[int]
) -> bool:
    """Whether a claim is held, actively, by this session.

    Same machine: the claim's owner PID must be alive AND appear in this
    session's walked chain (or be the resolved owner, tolerating an extra
    spawn wrapper); an owner recorded but dead means the claim is not
    active, whatever the age. A claim from a different machine is never
    this session's, whatever its TTL says -- the TTL only governs whether
    ``work_tracker.py start`` may take the claim over, not whether the guard
    grants a write.
    """
    if claim is None or claim.machine_id != current_machine:
        return False
    import work_tracker_impl

    claim_owner = claim.owner_pid
    if claim_owner <= 0:
        return claim.pid > 0 and work_tracker_impl._is_pid_alive(claim.pid)
    if claim_owner != owner_pid and claim_owner not in chain:
        return False
    return work_tracker_impl._is_pid_alive(claim_owner)


def _claim_holder_alive(claim: ClaimInfo | None, current_machine: str) -> bool:
    """Whether some live process plausibly still stands behind the claim --
    used only to phrase the deny reason (a foreign live claim vs a dead or
    expired one), never to grant a write. Cross-machine claims are liveness-
    uncheckable, so their TTL stands in for liveness, mirroring
    work_tracker's collision semantics."""
    if claim is None:
        return False
    import work_tracker_impl

    if claim.machine_id == current_machine:
        if claim.owner_pid > 0 and work_tracker_impl._is_pid_alive(claim.owner_pid):
            return True
        return claim.pid > 0 and work_tracker_impl._is_pid_alive(claim.pid)
    stamp = claim.last_active or claim.claimed_at or ""
    if not stamp:
        return False
    try:
        dt = datetime.fromisoformat(stamp)
    except (ValueError, TypeError):
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (
        0
        <= (datetime.now(UTC) - dt).total_seconds()
        < (work_tracker_impl._claim_ttl_seconds())
    )


def _pointed_at(
    req: Request,
    info: RepoInfo,
    item: dict,
    in_progress_ids: set[str],
) -> bool:
    """Whether a write request points at an in-progress item: exact
    related_files path match, or worktree provenance -- the shared
    ``worktree_points_at_item`` precedence (a live marker decides the
    worktree alone; unmarked/stale falls back to branch == slug). This
    replaces the branch-name-only heuristic and is why a worktree whose
    branch was renamed away from the slug stays protected. Deliberately no
    parent-directory or shared-repo widening -- attributing a worktree by
    repository identity would make _evaluate_claim deny a legitimately-
    claimed item's writes on every concurrent same-repo item's account."""
    if req.path:
        target = os.path.realpath(req.path)
        if target in {os.path.realpath(p) for p in _related_paths(item)}:
            return True
    return worktree_points_at_item(
        marker_slug=info.marker_slug,
        is_linked_worktree=info.is_worktree,
        branch=info.branch,
        item_id=str(item.get("id") or ""),
        in_progress_ids=in_progress_ids,
    )


def _evaluate_claim(
    req: Request, info: RepoInfo, items: list[dict], claims: BacklogClaimLookup
) -> Verdict:
    """R4: deny a write that points at an in-progress item this session does
    not hold an active claim on. Fails open (allow) when nothing points at
    anything, exactly like every other check here.

    ``items`` is the lookup's in-progress snapshot -- the same list the R2
    busy check saw, so one evaluation never straddles two store reads.
    """
    in_progress_ids = {str(item.get("id") or "") for item in items}
    pointed = [item for item in items if _pointed_at(req, info, item, in_progress_ids)]
    if not pointed:
        return Verdict("allow")

    import work_tracker_storage  # lazy, like work_tracker_impl in _session_identity

    try:
        current_machine, owner_pid, chain = _session_identity()
    except work_tracker_storage.MachineIdError as exc:
        # A missing or broken machine id means claims cannot be attributed
        # to this session; fail closed with the repair hint rather than
        # crashing the hook (a crash gives no verdict and some adapters then
        # fail open).
        return Verdict("deny", str(exc), rule="machine-id")
    except migration_lock.MigrationLockBusy as exc:
        # A missing id cannot be created while a migration holds the lock.
        return Verdict("deny", str(exc), rule="migration-lock")
    unclaimed = [
        item
        for item in pointed
        if not _claim_is_active(
            claims.claim_info(str(item.get("id") or "")),
            current_machine,
            owner_pid,
            chain,
        )
    ]
    if not unclaimed:
        return Verdict("allow")

    slugs = ", ".join(str(item.get("id") or "?") for item in unclaimed)
    if any(
        _claim_holder_alive(
            claims.claim_info(str(item.get("id") or "")), current_machine
        )
        for item in unclaimed
    ):
        return Verdict(
            "deny",
            f"Refusing to write to '{req.path}': backlog item(s) {slugs} "
            "actively claimed by another session. Taking over needs a human "
            "decision, not this tool call.",
            rule="claim-held-elsewhere",
        )
    return Verdict(
        "deny",
        f"Refusing to write to '{req.path}': backlog item(s) {slugs} in "
        "progress but not actively claimed by this session. Run: "
        f"work_tracker.py start <slug> (claims the item, reclaims a dead "
        f"claim) and work in the worktree it requires.",
        rule="unclaimed-item-write",
    )


def _stale_base_ref(
    info: RepoInfo,
    items: list[dict],
    in_progress_ids: set[str],
    claims: BacklogClaimLookup,
) -> str:
    """The remote-tracking ref R3 compares this worktree against.

    ``origin/<integration_branch>`` when the worktree's item declares one,
    else ``origin/main`` -- work that lands on release-1 must not be told to
    pull main. The item is the in-progress one R4 would attribute (same
    precedence); failing that, the provenance marker's item of any status
    (a done item's worktree, possibly on a custom branch name), unless a
    protected branch is checked out. A bare branch name never resolves a
    non-in-progress item: it could coincide with an unrelated old slug.
    No git access -- only the snapshot the claim check already read."""
    item: dict | None = next(
        (
            i
            for i in items
            if worktree_points_at_item(
                marker_slug=info.marker_slug,
                is_linked_worktree=info.is_worktree,
                branch=info.branch,
                item_id=str(i.get("id") or ""),
                in_progress_ids=in_progress_ids,
            )
        ),
        None,
    )
    if item is None and info.marker_slug and info.branch not in PROTECTED_BRANCHES:
        item = claims.get_item(info.marker_slug)
    branch = item.get("integration_branch") if item is not None else None
    return f"origin/{branch}" if isinstance(branch, str) and branch else "origin/main"


def _behind_base(directory: str, ref: str) -> str | None:
    """The commit ``ref`` resolves to when this worktree's HEAD is behind it,
    else ``None``. One lookup feeds both the comparison and the warn cursor's
    key, so a ref that moves between two lookups cannot record a commit newer
    than the one compared. A missing ref is never stale. Never fetches -- a
    guard must not need the network."""
    base_proc = cli_common.run_git(
        ["rev-parse", "--verify", "--quiet", ref], cwd=directory, timeout=GIT_TIMEOUT
    )
    base = (
        base_proc.stdout.strip()
        if base_proc is not None and base_proc.returncode == 0
        else None
    )
    if not base:
        return None
    counts_proc = cli_common.run_git(
        ["rev-list", "--left-right", "--count", f"{base}...HEAD"],
        cwd=directory,
        timeout=GIT_TIMEOUT,
    )
    counts = (
        counts_proc.stdout.strip()
        if counts_proc is not None and counts_proc.returncode == 0
        else None
    )
    if not counts:
        return None
    try:
        behind = int(counts.split()[0])
    except (ValueError, IndexError):
        return None
    return base if behind > 0 else None


def _stale_base_state_path() -> Path:
    """The R3 warn cursor: runtime state, not migrated toolkit data (the same
    reasoning as ``cli_common.timing_log_path``)."""
    return cli_common.state_dir() / "agent-toolkit/guard_rails_stale_base.json"


def _load_stale_base_state() -> dict[str, str]:
    """The warn cursor: worktree path -> the base commit last warned about.

    Every failure reads as an empty cursor, which keeps the warning rather
    than silencing it -- a missing WARNING is the defect this could cause; a
    duplicate one is not."""
    try:
        loaded = json.loads(_stale_base_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {
        worktree: base
        for worktree, base in loaded.items()
        if isinstance(worktree, str) and isinstance(base, str)
    }


def _remember_stale_base(worktree: str, base: str) -> None:
    """Record that ``worktree`` was warned about ``base``, best-effort: any
    failure is ignored and costs at most one duplicate warning, and a lost
    update between two concurrent guard processes costs the same."""
    path = _stale_base_state_path()
    try:
        state = _load_stale_base_state()
        state[worktree] = base
        for gone in [key for key in state if not os.path.isdir(key)]:
            del state[gone]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        return


def _shell_tokens(command: str) -> list[str]:
    """Shell tokens with control operators and newline as their own tokens."""
    return worker_policy.shell_tokens(command)


# A heredoc operator (`<<WORD`, `<<'WORD'`, `<<"WORD"`, `<<-WORD`), but not a
# here-string (`<<<`).
_HEREDOC_RE = re.compile(r"(?<!<)<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
# A heredoc whose body is run as commands: the operator follows a shell
# interpreter in the same simple command.
_SHELL_FED_HEREDOC_RE = re.compile(r"\b(?:bash|sh|zsh|dash|ksh)\b[^|;&]*<<")


def _strip_heredoc_bodies(command: str) -> str:
    """Drop heredoc bodies, which are data rather than commands.

    A body fed to a shell interpreter (`bash <<EOF`) is kept, since the shell
    runs it. A heredoc with no terminator line keeps the rest of the command,
    so a malformed heredoc can only make the scan stricter, never looser."""
    lines = command.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        if _SHELL_FED_HEREDOC_RE.search(line):
            continue
        for match in _HEREDOC_RE.finditer(line):
            strip_tabs, word = match.group(1) == "-", match.group(3)
            end = i
            while end < len(lines):
                body_line = lines[end].lstrip("\t") if strip_tabs else lines[end]
                if body_line == word:
                    break
                end += 1
            if end == len(lines):
                return "\n".join(out + lines[i:])
            i = end + 1
    return "\n".join(out)


def _has_config_override_flag(tokens: list[str]) -> bool:
    """Whether a ``-c``/``--config core.hooksPath=...`` override appears
    anywhere in the command. Scans every occurrence, not just the first --
    the override can ride alongside an unrelated ``-c`` in the same
    invocation (`git -c core.hooksPath=x -c other=y config ...`)."""
    n = len(tokens)
    for i, tok in enumerate(tokens):
        if tok in ("-c", "--config") and i + 1 < n:
            if tokens[i + 1].startswith("core.hooksPath="):
                return True
        elif tok.startswith(("--config=core.hooksPath=", "-ccore.hooksPath=")):
            return True
    return False


def _find_hookspath_mutation(tokens: list[str]) -> bool:
    """Whether the tokenized command contains a ``git config`` mutation of
    ``core.hooksPath``.

    Old syntax: ``git config [scope] core.hooksPath [value]`` -- a write iff
    a value token follows before a control operator, or an explicit
    ``--unset``/``--unset-all``/``--replace-all`` flag appears in the same
    invocation. New syntax (git >= 2.46): ``git config set|unset
    core.hooksPath ...`` -- ``set``/``unset`` subcommands are always a
    write; ``get``/``--get`` is always a read. ``--edit``/``-e`` opens an
    interactive editor on the whole file with no key argument to check, so
    it is treated as an unconditional mutation risk.
    """
    n = len(tokens)
    for i, tok in enumerate(tokens):
        if tok != "git":
            continue
        j = i + 1
        config_idx = None
        while j < n and tokens[j] not in _CONTROL_OPERATORS:
            if tokens[j] == "config":
                config_idx = j
                break
            j += 1
        if config_idx is None:
            continue

        k = config_idx + 1
        explicit_write_flag = False
        explicit_subcommand: str | None = None
        saw_hookspath = False
        saw_value_after_hookspath = False
        while k < n and tokens[k] not in _CONTROL_OPERATORS:
            t = tokens[k]
            if t in ("--edit", "-e"):
                return True
            if t in ("--unset", "--unset-all", "--replace-all"):
                explicit_write_flag = True
            elif t in ("--get", "--get-all", "--get-regexp"):
                explicit_subcommand = explicit_subcommand or "get"
            elif t in ("set", "unset", "get") and not saw_hookspath:
                explicit_subcommand = explicit_subcommand or t
            elif t == "core.hooksPath":
                saw_hookspath = True
                if explicit_write_flag or explicit_subcommand in ("set", "unset"):
                    return True
            elif saw_hookspath and not t.startswith("-"):
                saw_value_after_hookspath = True
            k += 1
        if saw_hookspath and saw_value_after_hookspath and explicit_subcommand != "get":
            return True
    return False


def _is_git_config_path(token: str) -> bool:
    """Whether ``token`` names a path whose basename is ``config`` inside a
    ``.git`` directory -- narrow on purpose, see :func:`_writes_git_config_file`."""
    normalized = token.strip("\"'").replace("\\", "/")
    parts = [p for p in normalized.split("/") if p]
    return len(parts) >= 2 and parts[-1] == "config" and parts[-2] == ".git"


def _writes_git_config_file(tokens: list[str]) -> bool:
    """Whether the command redirects, ``sed -i``s, or ``tee``s onto a
    ``.git/config`` path. Deliberately narrow: a bare reference with no
    write syntax (``cat .git/config``, ``grep hooksPath .git/config``) must
    stay allowed -- those are ordinary diagnostic commands. Not exhaustive:
    ``cp``/``mv``/``install``/an inline interpreter writing the file, or a
    wrapper script written elsewhere and executed, are accepted gaps (would
    require executing the shell to resolve, defeating a fast PreToolUse
    check)."""
    n = len(tokens)
    for i, tok in enumerate(tokens):
        if tok in (">", ">>"):
            if i + 1 < n and _is_git_config_path(tokens[i + 1]):
                return True
        elif tok == "sed":
            j = i + 1
            saw_inplace = False
            while j < n and tokens[j] not in _CONTROL_OPERATORS:
                if tokens[j] == "-i" or (
                    tokens[j].startswith("-i") and not tokens[j].startswith("--")
                ):
                    saw_inplace = True
                if saw_inplace and _is_git_config_path(tokens[j]):
                    return True
                j += 1
        elif tok == "tee":
            j = i + 1
            while j < n and tokens[j] not in _CONTROL_OPERATORS:
                if _is_git_config_path(tokens[j]):
                    return True
                j += 1
    return False


def live_install_repo(home: Path | None = None) -> Path | None:
    """Return the repository root of the live install source, or None if unknown."""
    override = os.environ.get("GUARD_RAILS_LIVE_REPO")
    if override:
        return Path(override).resolve()
    if home is None:
        home = Path.home()
    for script_name in ("guard_rails.py", "work_tracker.py"):
        candidate = home / ".agent-toolkit" / "scripts" / script_name
        if candidate.is_symlink():
            try:
                target = candidate.resolve(strict=True)
                return target.parents[1]
            except (OSError, IndexError):
                pass
    try:
        return Path(__file__).resolve().parents[1]
    except (IndexError, ValueError):
        return None


def is_live_install_source(info: RepoInfo) -> bool:
    """Whether this repository is the live install source where harness
    scripts are symlinked from."""
    override = os.environ.get("GUARD_RAILS_LIVE_REPO")
    if override is not None:
        try:
            return Path(override).resolve() == Path(info.toplevel).resolve()
        except OSError:
            return False
    live = live_install_repo()
    if live is not None:
        try:
            return live.resolve() == Path(info.toplevel).resolve()
        except OSError:
            return False
    return False


_GIT_GLOBAL_OPTS_WITH_ARG = {
    "-C",
    "-c",
    "--config",
    "--config-env",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--exec-path",
}


_SHELL_PUNCT_CHARS = set("();<>|&\n")


_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
# Shell options that consume the following word as their argument.
_SHELL_OPTS_WITH_ARG = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})
# A short-option cluster carrying -c (`-c`, `-lc`, `-ec`), not a long option.
_SHELL_C_CLUSTER_RE = re.compile(r"-[A-Za-z]*c[A-Za-z]*")


def _nested_shell_command(tokens: list[str], i: int) -> str | None:
    """The command string of a `bash -c '...'`-style call at ``tokens[i]``,
    or None when ``tokens[i]`` is not a shell invoked with -c."""
    if tokens[i] not in _SHELLS:
        return None
    j = i + 1
    while j < len(tokens):
        opt = tokens[j]
        if _SHELL_C_CLUSTER_RE.fullmatch(opt):
            return tokens[j + 1] if j + 1 < len(tokens) else None
        if opt in _SHELL_OPTS_WITH_ARG:
            j += 2
        elif opt.startswith(("-", "+")):
            j += 1
        else:
            return None
    return None


# Tokens after which the next word starts a new command. Redirects (`<`, `>`)
# are deliberately absent: the word after one is a filename.
_COMMAND_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "(", ")", "\n"})


def _is_control_token(tok: str) -> bool:
    return bool(tok) and set(tok).issubset(_SHELL_PUNCT_CHARS)


_MKTEMP_DIR = "/tmp/__guard_rails_mktemp__"


def _mktemp_var_target(value: str, command: str | None) -> bool:
    """Whether ``value`` is a ``$VAR``/``${VAR}`` path whose sole assignment
    in the raw command is a ``mktemp -d`` substitution."""
    if command is None:
        return False
    ref = re.match(
        r"^\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))"
        r"(?:/([A-Za-z0-9._/-]+))?$",
        value,
    )
    if ref is None or ".." in (ref.group(3) or "").split("/"):
        return False
    name = re.escape(ref.group(1) or ref.group(2))
    assigns = list(re.finditer(rf"(?:^|[\s;&|()]){name}=", command))
    if len(assigns) != 1:
        return False
    tail = command[assigns[0].end() :]
    return (
        re.match(
            r"([\"']?)(?:\$\(mktemp\s+-d(?:\s+[^\s;|&()'\"<>$`\n]+)*\)"
            r"|`mktemp\s+-d(?:\s+[^\s;|&()'\"<>$`\n]+)*`)\1"
            r"(?=$|[\s;&|()])",
            tail,
        )
        is not None
    )


def _parse_cd_target(args: list[str]) -> tuple[str | None, bool]:
    """Parse directory change arguments (cd / pushd).
    Returns (target_path_or_none, is_unresolved).
    """
    pos_args: list[str] = []
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg == "--":
            pos_args.extend(args[idx + 1 :])
            break
        if arg == "-" or (arg.startswith(("+", "-")) and arg not in ("-P", "-L")):
            # cd - refers to $OLDPWD; pushd +N/-N rotates stack; unresolvable statically
            return None, True
        if arg in ("-P", "-L"):
            idx += 1
            continue
        pos_args.append(arg)
        idx += 1

    if not pos_args:
        # Bare cd -> ~
        return os.path.expanduser("~"), False

    target = pos_args[0]
    if any(ch in target for ch in ("$", "`", "*", "?", "[")):
        return target, True

    return target, False


def _walk_git_invocations(
    tokens: list[str],
    cwd: str,
    info: RepoInfo | None,
    command: str | None = None,
    on_git: Callable[[list[str], str, bool], None] | None = None,
    start_unresolved: bool = False,
) -> str | None:
    """Walk each git invocation's target, calling ``on_git(invocation_tokens,
    target_dir, target_unresolved)``; return a live-checkout denial reason."""
    cleaned: list[str] = []
    skip = False
    for k, tok in enumerate(tokens):
        nxt = tokens[k + 1] if k + 1 < len(tokens) else ""
        if skip:
            skip = False
        elif _is_control_token(tok) and "(" not in tok and set(tok) & set("<>"):
            skip = bool(nxt) and not nxt.startswith("-")
        elif not (tok.isdigit() and any(ch in nxt for ch in "<>")):
            cleaned.append(tok)
    tokens = cleaned
    n = len(tokens)
    current_dir = cwd
    dir_unresolved = start_unresolved
    invocation_end = 0
    dir_stack: list[tuple[str, bool]] = []
    subshell_stack: list[tuple[str, bool]] = []

    for i, tok in enumerate(tokens):
        if _is_control_token(tok):
            for ch in tok:
                if ch == "(":
                    subshell_stack.append((current_dir, dir_unresolved))
                elif ch == ")" and subshell_stack:
                    current_dir, dir_unresolved = subshell_stack.pop()
            continue

        # A directory change only counts when it is itself the command: `echo
        # cd <dir>` or a redirect target named `cd` must not move the tracked
        # directory, or a later checkout would be judged against the wrong repo.
        in_command_position = i == 0 or tokens[i - 1] in _COMMAND_SEPARATORS
        if (
            tok in ("cd", "pushd", "popd")
            and not in_command_position
            and not (
                _is_control_token(tokens[i - 1])
                and any(ch in tokens[i - 1] for ch in ";|&()\n")
                and command is not None
                and re.search(
                    re.escape(tokens[i - 1]) + r"\s*" + re.escape(tok), command
                )
            )
        ):
            continue

        if tok in ("cd", "pushd"):
            if tok == "pushd":
                dir_stack.append((current_dir, dir_unresolved))
            j = i + 1
            cd_args: list[str] = []
            while j < n and not _is_control_token(tokens[j]):
                cd_args.append(tokens[j])
                j += 1
            target, unresolved = _parse_cd_target(cd_args)
            if unresolved:
                if target is not None and _mktemp_var_target(target, command):
                    current_dir = _MKTEMP_DIR
                    dir_unresolved = False
                else:
                    dir_unresolved = True
            elif target is not None:
                exp = os.path.expanduser(target)
                if os.path.isabs(exp):
                    current_dir = os.path.realpath(exp)
                    dir_unresolved = False
                elif not dir_unresolved:
                    current_dir = _absolutize(exp, current_dir)
                    dir_unresolved = False
                else:
                    dir_unresolved = True
            continue

        if tok == "popd":
            if dir_stack:
                current_dir, dir_unresolved = dir_stack.pop()
            else:
                current_dir = cwd
                dir_unresolved = False
            continue

        nested_cmd = _nested_shell_command(tokens, i)
        if nested_cmd is not None:
            effective_dir = cwd if dir_unresolved else current_dir
            effective_info = (
                info
                if (effective_dir == cwd and info is not None)
                else repo_info(effective_dir)
            )
            nested_reason = _walk_git_invocations(
                _shell_tokens(_strip_heredoc_bodies(nested_cmd)),
                effective_dir,
                effective_info,
                nested_cmd,
                on_git=on_git,
                start_unresolved=dir_unresolved,
            )
            if nested_reason is not None:
                return nested_reason

        if i < invocation_end or tok != "git":
            continue

        j = i + 1
        target_dir = current_dir
        target_unresolved = dir_unresolved
        subcmd: str | None = None
        subcmd_args: list[str] = []

        # Parse global git options before the subcommand
        while j < n and not _is_control_token(tokens[j]):
            curr = tokens[j]
            if (
                curr == "-C" and j + 1 < n and not _is_control_token(tokens[j + 1])
            ) or (curr.startswith("-C") and len(curr) > 2):
                if curr == "-C":
                    val = tokens[j + 1]
                    j += 2
                else:
                    val = curr[2:]
                    j += 1
                if _mktemp_var_target(val, command):
                    target_dir = _MKTEMP_DIR
                    target_unresolved = False
                elif any(ch in val for ch in ("$", "`", "*", "?", "[")):
                    target_unresolved = True
                else:
                    exp = os.path.expanduser(val)
                    if os.path.isabs(exp):
                        target_dir = os.path.realpath(exp)
                        target_unresolved = False
                    elif not target_unresolved:
                        target_dir = _absolutize(exp, target_dir)
                        target_unresolved = False
                    else:
                        target_unresolved = True
            elif curr in _GIT_GLOBAL_OPTS_WITH_ARG:
                if j + 1 < n and not _is_control_token(tokens[j + 1]):
                    j += 2
                else:
                    j += 1
            elif curr.startswith("-"):
                # Global boolean flag or option with attached value (-c<k=v>, --git-dir=..., etc.)
                j += 1
            else:
                subcmd = curr
                j += 1
                break

        end = j
        depth = invocation_end = 0
        while end < n:
            if _is_control_token(tokens[end]):
                # Arguments go on after an unquoted $(...) or <(...).
                invocation_end = invocation_end or end
                depth += tokens[end].count("(") - tokens[end].count(")")
                if depth < 0 or (depth == 0 and tokens[end].strip("()")):
                    break
            end += 1
        invocation_end = invocation_end or end
        if on_git is not None:
            on_git(tokens[i:end], target_dir, target_unresolved)

        if subcmd not in ("checkout", "switch"):
            continue

        while j < n and not _is_control_token(tokens[j]):
            subcmd_args.append(tokens[j])
            j += 1

        if target_unresolved:
            if (
                info is not None
                and not info.is_worktree
                and info.branch in PROTECTED_BRANCHES
                and is_live_install_source(info)
            ):
                target_info = info
                target_dir = cwd
            else:
                live_path = live_install_repo()
                if live_path is not None:
                    live_info = repo_info(str(live_path))
                    if (
                        live_info is not None
                        and not live_info.is_worktree
                        and live_info.branch in PROTECTED_BRANCHES
                        and is_live_install_source(live_info)
                    ):
                        target_info = live_info
                        target_dir = str(live_path)
                    else:
                        target_info = None
                else:
                    target_info = None
        else:
            target_info = (
                info
                if (info is not None and target_dir == cwd)
                else repo_info(target_dir)
            )

        if (
            target_info is None
            or target_info.is_worktree
            or target_info.branch not in PROTECTED_BRANCHES
        ):
            continue
        if not is_live_install_source(target_info):
            continue

        is_denied = False
        if subcmd == "switch":
            has_create = any(
                t in ("-c", "-C", "--create", "-d", "--detach", "--orphan")
                or t.startswith(("-c", "-C"))
                for t in subcmd_args
            )
            if has_create:
                is_denied = True
            else:
                pos_args = [
                    t
                    for t in subcmd_args
                    if not t.startswith("-") and not _is_control_token(t)
                ]
                if not pos_args:
                    is_denied = True
                else:
                    target_branch = pos_args[0]
                    if (
                        target_branch != target_info.branch
                        and target_branch not in PROTECTED_BRANCHES
                    ):
                        is_denied = True

        elif subcmd == "checkout":
            if "--" in subcmd_args:
                continue
            has_create_or_detach = any(
                t in ("-b", "-B", "-d", "--detach", "--orphan")
                or t.startswith(("-b", "-B"))
                for t in subcmd_args
            )
            if has_create_or_detach:
                is_denied = True
            else:
                pos_args = []
                idx = 0
                while idx < len(subcmd_args):
                    t = subcmd_args[idx]
                    if t in ("-b", "-B", "--orphan", "-u"):
                        idx += 2
                        continue
                    if t.startswith("-"):
                        idx += 1
                        continue
                    pos_args.append(t)
                    idx += 1
                if pos_args:
                    target_ref = pos_args[0]
                    if (
                        target_ref != target_info.branch
                        and target_ref not in PROTECTED_BRANCHES
                    ):
                        cand_path = Path(target_dir) / target_ref
                        top_path = Path(target_info.toplevel) / target_ref
                        if not (cand_path.exists() or top_path.exists()):
                            is_tracked = False
                            if os.path.isdir(target_dir):
                                try:
                                    ls_proc = cli_common.run_git(
                                        ["ls-files", "--", target_ref],
                                        cwd=target_dir,
                                        timeout=GIT_TIMEOUT,
                                    )
                                    is_tracked = bool(
                                        ls_proc is not None
                                        and ls_proc.returncode == 0
                                        and ls_proc.stdout.strip()
                                    )
                                except Exception:
                                    is_tracked = False
                            if not is_tracked:
                                is_denied = True

        if is_denied:
            reason = (
                f"Refusing to switch the live install checkout of {target_info.toplevel} "
                f"off its default branch ('{target_info.branch}'). Harness scripts are symlinked "
                f"into this checkout and run live from it. Do this work in a worktree instead: "
                f"python3 ~/.agent-toolkit/scripts/work_tracker.py worktree <slug> "
                f"(or work_tracker.py integration-merge to land integration-branch work)."
            )
            if target_unresolved:
                reason += (
                    " The guard could not read the path; write it out in full "
                    "instead of using a shell variable."
                )
            return reason

    return None


def evaluate_bash_override(command: str, cwd: str) -> Verdict:
    """Deny the git-native ways to defeat the no-commit-on-main git hook, on
    a protected branch only -- see the module docstring. Fails open (allow)
    when the branch can't be determined, same posture as every other check
    here: a guard that cannot answer must not block the loop. The
    question-answers data-directory deny is not branch-scoped: it fires in
    any directory, repository or not.
    Known, accepted gaps (see the spec this implements): ``git commit -n``
    (the short ``--no-verify`` alias) is not checked -- too generic a
    single-letter flag to deny without real false-positive risk. Per-git
    hook-defeat checks are judged on each git invocation's target repo
    (``cd``/``pushd``, subshell, ``git -C``, nested shell), session cwd when
    unresolved (shell/``mktemp`` var, glob) or the target is missing;
    whole-command forms (``GIT_CONFIG_*``, ``.git/config`` write) use session
    cwd; ``--git-dir`` is unresolved.
    This covers only agent-mediated Bash tool calls, never arbitrary manual
    shell use outside the harness.
    """
    return _evaluate_bash_override(command, cwd, whole_command_only=False)


def _evaluate_bash_override(
    command: str, cwd: str, *, whole_command_only: bool = False
) -> Verdict:
    if _QUESTION_ANSWERS_DATA_RE.search(command):
        return Verdict(
            "deny",
            "Refusing a command that names the question-answers data directory: "
            "it holds the foreman's answers to the question tool.",
            rule="question-answers-command",
        )

    info = repo_info(cwd)
    tokens = _shell_tokens(_strip_heredoc_bodies(command))
    prot = info is not None and info.branch in PROTECTED_BRANCHES
    hook_rules: set[str] = set()

    def on_git(invocation: list[str], target_dir: str, unresolved: bool) -> None:
        if "--no-verify" in invocation:
            rule = "no-verify"
        elif _has_config_override_flag(invocation):
            rule = "hookspath-config-override"
        elif _find_hookspath_mutation(invocation):
            rule = "hookspath-mutation"
        else:
            return
        if unresolved or target_dir == cwd or not os.path.isdir(target_dir):
            source = info  # a failed cd leaves the command in the session cwd
        else:
            source = repo_info(target_dir)
        if source is not None and source.branch in PROTECTED_BRANCHES:
            hook_rules.add(rule)

    if not whole_command_only:
        reason = _walk_git_invocations(tokens, cwd, info, command, on_git=on_git)
        if reason is not None:
            return Verdict("deny", reason, rule="live-checkout-off-default")

    for i in range(len(tokens)):
        nested_cmd = _nested_shell_command(tokens, i)
        if nested_cmd is not None:
            nested_verdict = _evaluate_bash_override(
                nested_cmd, cwd, whole_command_only=True
            )
            if nested_verdict.decision == "deny":
                return nested_verdict

    if prot and "core.hooksPath" in command and ("$" in command or "`" in command):
        return Verdict(
            "deny",
            "Referencing core.hooksPath through a shell variable or command "
            "substitution is blocked on a protected branch -- this could "
            "supply an override value a static check can't otherwise see. "
            "Naming core.hooksPath in a command that also contains $ or a backtick "
            "is enough to trigger this; keep read-only queries free of $ and backticks.",
            rule="hookspath-shell-substitution",
        )

    if "no-verify" in hook_rules:
        return Verdict(
            "deny",
            "git --no-verify is blocked on a protected branch -- it would "
            "skip the no-commit-on-main hook entirely.",
            rule="no-verify",
        )

    if "hookspath-config-override" in hook_rules:
        return Verdict(
            "deny",
            "git -c/--config core.hooksPath=... is blocked on a protected "
            "branch -- it would override the no-commit-on-main hook for "
            "this invocation.",
            rule="hookspath-config-override",
        )

    if prot and re.search(r"\bGIT_CONFIG_KEY_\d+\s*=\s*[\"']?core\.hooksPath", command):
        return Verdict(
            "deny",
            "GIT_CONFIG_KEY_N=core.hooksPath is blocked on a protected "
            "branch -- it redirects core.hooksPath via git's positional "
            "config-override env vars.",
            rule="hookspath-env-config",
        )
    if prot and re.search(r"\bGIT_CONFIG_(GLOBAL|SYSTEM)=", command):
        return Verdict(
            "deny",
            "GIT_CONFIG_GLOBAL=/GIT_CONFIG_SYSTEM= is blocked on a "
            "protected branch -- it redirects which config file git reads, "
            "which can hide core.hooksPath the same way overriding it "
            "directly would.",
            rule="hookspath-env-config",
        )
    if prot and re.search(r"\bGIT_CONFIG_PARAMETERS=", command):
        return Verdict(
            "deny",
            "GIT_CONFIG_PARAMETERS= is blocked on a protected branch -- "
            "it is git's env-var form of -c-style config overrides.",
            rule="hookspath-env-config",
        )

    if "hookspath-mutation" in hook_rules:
        return Verdict(
            "deny",
            "Setting or unsetting core.hooksPath is blocked on a protected "
            "branch -- it would disable the no-commit-on-main hook.",
            rule="hookspath-mutation",
        )

    if prot and _writes_git_config_file(tokens):
        return Verdict(
            "deny",
            "Writing directly to .git/config is blocked on a protected "
            "branch -- it can rewrite core.hooksPath outside git's own "
            "config-mutation commands.",
            rule="git-config-file-write",
        )

    return Verdict("allow")


def evaluate_bash_destructive(command: str) -> Verdict:
    """Deny ``sudo`` and ``rm -rf`` for agy's and Copilot's shell tools,
    mirroring pi's guard-rails.ts, and the operator-only foreman authority
    grant/revoke. Scoped to the harnesses with no layer
    between the hook and the shell that can ask -- so pi's TypeScript confirm
    and Claude Code's native permission flow are untouched. Fails open
    (allow) on anything it does not recognise, same posture as every other
    check."""
    if _SUDO_RE.search(command):
        return Verdict(
            "deny",
            "sudo blocked: no human is watching this session to confirm it",
            rule="sudo",
        )
    if _is_dangerous_rm(command):
        return Verdict(
            "deny",
            "rm -rf blocked: no human is watching this session to confirm it. "
            "Start in a fresh mktemp -d directory instead of clearing an old one.",
            rule="rm-rf",
        )
    if _AUTHORITY_GRANT_RE.search(command):
        return Verdict(
            "deny",
            "authority grant/revoke is the operator's: run it from a plain shell",
            rule="foreman-authority-grant",
        )
    return Verdict("allow")


def evaluate(req: Request, claims: BacklogClaimLookup) -> Verdict:
    """Dispatch a normalized call: Bash calls to the hook-defeat check,
    write-family calls to :func:`_evaluate_write` once per target path. A deny
    on any one path decides the call; otherwise the first warn is returned, else
    the first allow that carries a rule (a suppressed repeat stale-base warning
    must keep its rule rather than report as a plain default allow).

    ``claims`` is a read-only ``BacklogClaimLookup`` and must not be mutated.
    In a marked worker session, ``worker_policy`` also reads the backlog store
    (read-only) to decide whether a decisions-directory write is the worker's
    own artifact."""
    if os.environ.get("GUARD_RAILS_OFF") == "1":
        return Verdict("allow", rule="GUARD_RAILS_OFF")
    verdict = _evaluate_shared(req, claims)
    slug = worker_policy.worker_slug()
    if slug is None or verdict.decision == "deny":
        return verdict
    return _evaluate_worker(req, slug, claims) or verdict


def _evaluate_shared(req: Request, claims: BacklogClaimLookup) -> Verdict:
    """The rules every session gets; see :func:`evaluate`."""
    if req.tool == "bash":
        return evaluate_bash_override(req.command, req.cwd)
    if req.tool == "write":
        answers_denied = _question_answers_write_deny(req)
        if answers_denied is not None:
            return answers_denied
    if req.tool != "write":
        return Verdict("allow")
    first_warn: Verdict | None = None
    first_ruled_allow: Verdict | None = None
    for path in req.paths or (req.path,):
        verdict = _evaluate_write(
            Request(tool=req.tool, cwd=req.cwd, path=path, command=req.command),
            claims,
        )
        if verdict.decision == "deny":
            return verdict
        if verdict.decision == "warn":
            if first_warn is None:
                first_warn = verdict
        elif verdict.rule and first_ruled_allow is None:
            first_ruled_allow = verdict
    return first_warn or first_ruled_allow or Verdict("allow")


def _branch_of(directory: str) -> str | None:
    info = repo_info(directory)
    return info.branch if info is not None else None


def _top_level_of(directory: str) -> str | None:
    info = repo_info(directory)
    if info is None or not info.toplevel or not os.path.isabs(info.toplevel):
        return None  # a failed or unrecognisable probe must never match a grant
    return info.toplevel


def _worker_bash_matches(
    command: str,
    cwd: str,
    on_argv: Callable[[list[str], str], None] | None = None,
) -> list[worker_policy.Match]:
    """Worker-policy hits in ``command`` and in any ``bash -c`` it nests."""
    tokens = worker_policy.shell_tokens(_strip_heredoc_bodies(command))
    matches = worker_policy.classify_tokens(tokens, cwd, _branch_of, on_argv)
    for i in range(len(tokens)):
        nested = _nested_shell_command(tokens, i)
        if nested is not None:
            nested_cwd, unresolved = worker_policy.directory_before(tokens[:i], cwd)
            hits = _worker_bash_matches(nested, nested_cwd, on_argv)
            if unresolved:
                hits = [
                    worker_policy.Match(h.tier, h.rule, h.reason, target=None)
                    if h.tier == "approval" and h.rule == "commit"
                    else h
                    for h in hits
                ]
            matches += hits
    return matches


def _worker_read_candidates(path: str, cwd: str) -> list[str]:
    """The target a read/search opens: pi supplies a literal leading tilde,
    so expand it, and resolve relative paths against the session cwd."""
    expanded = os.path.expanduser(path)
    if os.path.isabs(expanded):
        return [expanded]
    if os.path.isabs(cwd):
        return [os.path.join(cwd, expanded)]
    return []


def _worker_read_verdict(req: Request) -> Verdict | None:
    """Deny a worker read of the verifier token directory, and deny a
    search rooted at or above it. Fail closed on an unattributable target."""
    is_search = req.name in ("grep", "rg")
    for path in req.paths or (req.path,):
        if not isinstance(path, str) or not path.strip():
            if not is_search:
                return Verdict(
                    "deny",
                    "A worker read with no path is blocked.",
                    rule="worker-read-unattributable",
                )
            path = req.cwd  # a search with no path searches the cwd
        candidates = _worker_read_candidates(path, req.cwd)
        if not candidates:
            return Verdict(
                "deny",
                "A worker read with no resolvable path is blocked.",
                rule="worker-read-unattributable",
            )
        for target in candidates:
            reason = worker_policy.denied_read_reason(target)
            covered = reason is not None or (
                is_search and worker_policy.is_verifier_parent(target)
            )
            if covered:
                return Verdict(
                    "deny",
                    f"Reading {reason or 'a directory containing verifier tokens'} "
                    "is blocked in a worker session.",
                    rule="worker-toolkit-data-read",
                )
    return None


def _evaluate_worker(
    req: Request, slug: str, claims: BacklogClaimLookup
) -> Verdict | None:
    """The foreman-worker policy (see ``worker_policy``) for a session the
    launcher marked as a worker: a hard deny, or an approval-tier call that
    is allowed only by consuming one foreman approval. None when the policy
    has nothing to say, so the shared verdict stands.

    Counted launches spend launcher-owned slots. The slot is claimed only
    after the whole call is classified and any co-occurring approval is
    confirmed consumable, so a refused line never burns a slot.
    """
    matches: list[worker_policy.Match] = []
    counted, problem = 0, None
    in_repo = False
    if req.tool == "bash":
        data = worker_policy.classify_data_command(req.command)
        if data is not None:
            matches.append(data)
        scripts: list[list[str]] = []

        def collect(argv: list[str], effective_cwd: str) -> None:
            script = worker_policy._script_argv(argv) or argv
            if not script:
                return
            scripts.append(script)
            hit = _egress_script_hit(script, effective_cwd)
            if hit is not None:
                matches.append(hit)

        matches += _worker_bash_matches(req.command, req.cwd, collect)
        counted, problem = _worker_launch_check(scripts, req.cwd)
    elif req.tool == "read":
        denial = _worker_read_verdict(req)
        if denial is not None:
            return denial
    elif req.tool == "write":
        root = worker_policy.worker_root()
        cached_common_dir_of = cache(common_dir_of)
        for path in req.paths or (req.path,):
            if not path:
                continue
            path = os.path.expanduser(path)
            if not os.path.isabs(path) and os.path.isabs(req.cwd):
                path = os.path.join(req.cwd, path)
            target = os.path.abspath(path)
            hit = worker_policy.classify_write(target, root, cached_common_dir_of)
            if hit is not None:
                matches.append(hit)
            else:
                in_repo = in_repo or worker_policy.in_worker_repo(
                    target, root, cached_common_dir_of
                )
            frozen = _declared_path_hit(target, req.cwd)
            if frozen is not None:
                matches.append(frozen)
    for match in matches:
        if match.tier == "deny":
            return Verdict("deny", match.reason, rule=match.rule)
    item = claims.get_item(slug) if in_repo else None
    if in_repo and (item is None or item.get("status") != "in-progress"):
        return Verdict(
            "deny",
            f"Your item {slug} is not in progress: run work_tracker.py start "
            f"{slug} from your worktree (pi: the work_tracker tool's start "
            "action), then retry. If start fails, report it to the foreman.",
            rule="worker-item-not-in-progress",
        )

    launch_reason = (
        "A counted launch past its budget needs a one-shot foreman approval. "
        + worker_policy.ASK_FOREMAN
    )
    if counted and problem:
        matches.append(
            worker_policy.Match(
                "approval",
                "launch",
                f"A launch in a repo with a malformed .guard-rails.json ({problem}) needs a one-shot foreman approval. {worker_policy.ASK_FOREMAN}",
            )
        )

    approvals = matches  # every remaining hit is approval-tier
    if not approvals and counted:
        if worker_policy.claim_launch_slots(slug, counted):
            return Verdict("allow", rule="worker-launch-counted")
        if counted > 1:
            return Verdict(
                "deny",
                "This command holds more counted launches than the budget allows; run counted launches one at a time.",
                rule="worker-launch-multiple",
            )
        approvals = [worker_policy.Match("approval", "launch", launch_reason)]
    if not approvals:
        return None
    if len(approvals) > 1 and (
        req.tool == "bash" or len({m.rule for m in approvals}) > 1
    ):
        return Verdict(
            "deny",
            "This command holds more than one approval-tier action ("
            + ", ".join(m.rule for m in approvals)
            + "); each needs its own foreman approval. Run them one at a time. "
            + worker_policy.ASK_FOREMAN,
            rule="worker-approval-multiple",
        )
    approval_class = approvals[0].rule
    commit_target = approvals[0].target if approval_class == "commit" else None
    if worker_policy.consume_approval(
        slug,
        approval_class,
        worker_policy.worker_root(),
        commit_target=commit_target,
        top_level_of=_top_level_of,
    ):
        if counted and not worker_policy.claim_launch_slots(
            slug,
            max(counted, 1) if approval_class == "launch" else counted,
            extra=approval_class == "launch",
        ):
            return Verdict(
                "deny",
                "The launch approval was spent but its count could not be recorded; ask the foreman for another launch approval.",
                rule="worker-launch-count-write-failed",
            )
        return Verdict("allow", rule=f"worker-approval-used-{approval_class}")
    return Verdict(
        "deny", approvals[0].reason, rule=f"worker-approval-needed-{approval_class}"
    )


def _evaluate_write(req: Request, claims: BacklogClaimLookup) -> Verdict:
    """Apply R2 then R3 to one write-family path, and R4's claim check to the
    checkout it lands in. Fails open on anything it cannot answer.

    ``claims`` is a read-only ``BacklogClaimLookup``; it is the only path to
    the backlog store here and must not be mutated."""
    directory = os.path.dirname(req.path) or req.cwd
    info = _repo_info_at_or_above(directory)
    if info is None or info.is_bare:
        return Verdict("allow")

    try:
        items = claims.in_progress_items()
    except agent_toolkit_paths.LayoutError as exc:
        return Verdict(
            "deny",
            str(exc),
            rule="layout-error",
        )

    if not info.is_worktree and info.branch in PROTECTED_BRANCHES and items:
        slug = _busy_item(info.common_dir, items)
        if slug is not None and not _is_declared_provenance(req.path, info):
            return Verdict(
                "deny",
                f"Refusing to write into the main checkout of "
                f"{info.toplevel} on '{info.branch}' while backlog item "
                f"'{slug}' is in progress there. Do this work in a "
                f"worktree: python3 ~/.agent-toolkit/scripts/worktree.py {slug}",
                rule="main-checkout-write",
            )

    verdict = _evaluate_claim(req, info, items, claims)
    if verdict.decision == "deny":
        return verdict
    if info.is_worktree:
        # R3: only a worktree can be behind its own base.
        in_progress_ids = {str(item.get("id") or "") for item in items}
        base_ref = _stale_base_ref(info, items, in_progress_ids, claims)
        base = _behind_base(directory, base_ref)
        if base is not None:
            if _load_stale_base_state().get(info.toplevel) == base:
                return Verdict("allow", rule="stale-worktree-base-repeat")
            _remember_stale_base(info.toplevel, base)
            return Verdict(
                "warn",
                f"This worktree's base is behind {base_ref}. Pull before "
                "continuing, or the work will be built on a stale tree.",
                rule="stale-worktree-base",
            )
    return Verdict("allow")


def parse_payload(harness: str, payload: object) -> Request | None:
    """Normalize a harness's native hook payload. Returns None when the
    payload cannot be understood -- the caller then allows, because a script
    that cannot identify the tool must not deny every tool. A supplied
    non-string cwd or Claude command is malformed; missing/null values use
    the existing empty-string default."""
    if not isinstance(payload, dict):
        return None
    raw_command = None
    paths: tuple[str, ...] = ()
    try:
        if harness == "claude":
            args = payload.get("tool_input") or {}
            name = payload.get("tool_name")
            path = args.get("file_path") or args.get("path") or ""
            raw_command = args.get("command")
            command = raw_command or ""
            raw_cwd = payload.get("cwd")
        elif harness == "agy":
            call = payload.get("toolCall") or {}
            args = call.get("args") or {}
            name = call.get("name")
            path = args.get("TargetFile") or args.get("path") or ""
            raw_command = args.get("CommandLine")
            command = raw_command or ""
            raw_cwd = args.get("Cwd") or payload.get("cwd")
        elif harness == "copilot":
            fields = _copilot_fields(payload)
            if fields is None:
                return None
            name, decoded, cwd = fields
            if isinstance(decoded, str):
                # apply_patch: the whole argument is the patch body, and every
                # path it names is a target of this one write call.
                paths = _patch_paths(decoded, cwd)
                return Request(
                    tool="write",
                    cwd=cwd,
                    path=paths[0] if paths else "",
                    paths=paths,
                )
            args = decoded
            path = args.get("path") or args.get("file_path") or ""
            paths: tuple[str, ...] = ()
            if tool_family(name) == "read":
                raw_paths = args.get("paths")
                if isinstance(raw_paths, str):
                    paths = (raw_paths,)
                elif (
                    isinstance(raw_paths, list)
                    and raw_paths
                    and all(isinstance(p, str) and p for p in raw_paths)
                ):
                    paths = tuple(raw_paths)
                elif raw_paths is not None:
                    return None  # malformed target list fails closed for workers
            raw_command = args.get("command")
            command = raw_command or ""
            raw_cwd = cwd
        else:
            return None
    except (AttributeError, ValueError):
        return None
    if raw_cwd is not None and not isinstance(raw_cwd, str):
        return None
    if raw_command is not None and not isinstance(raw_command, str):
        return None
    cwd = raw_cwd or ""
    if harness == "copilot" and paths:
        return Request(
            tool=tool_family(name),
            cwd=cwd,
            path=paths[0],
            paths=paths,
            name=str(name),
        )
    if harness == "agy":
        # agy's run_command carries the session cwd in args.Cwd; a protojson
        # transcript serialises it with literal surrounding quotes, so strip
        # them defensively (a real path never starts *and* ends with a quote).
        cwd = cwd.strip("\"'")
    if not isinstance(args, dict) or not isinstance(path, str):
        return None
    family = tool_family(name)
    if not family:
        return None
    return Request(tool=family, cwd=cwd, path=path, command=command, name=str(name))


def render(harness: str | None, verdict: Verdict) -> tuple[str, int]:
    """Shape a verdict into the harness's own reply. Always exit 0 -- exit 2
    would also block on Claude Code, but a JSON verdict carries the reason."""
    if harness == "claude":
        block: dict[str, object] = {"hookEventName": "PreToolUse"}
        if verdict.decision == "deny":
            block["permissionDecision"] = "deny"
            block["permissionDecisionReason"] = verdict.reason
        elif verdict.decision == "warn":
            block["additionalContext"] = verdict.reason
        return json.dumps({"hookSpecificOutput": block}), 0
    if harness == "agy":
        out: dict[str, object] = {
            "decision": "deny" if verdict.decision == "deny" else "allow"
        }
        if verdict.reason:
            out["reason"] = verdict.reason
        return json.dumps(out), 0
    if harness == "copilot":
        # Probed 2026-09-01: Copilot honours the EXIT CODE only. A JSON
        # {"decision":"deny"} on exit 0 was ignored and the write went
        # through, so a deny still exits 2. Re-probed 2026-12-20 (Copilot
        # 1.0.128): the model sees "Denied by preToolUse hook: <reason>" when
        # stdout carries permissionDecisionReason, and only "hook exited with
        # code 2" when it carries just "reason"; stderr is never shown. The
        # reason is what lets a worker tell a hard deny from an
        # approval-tier one.
        out = {"decision": "deny" if verdict.decision == "deny" else "allow"}
        if verdict.reason:
            out["reason"] = verdict.reason
        if verdict.decision == "deny":
            out["permissionDecision"] = "deny"
            out["permissionDecisionReason"] = verdict.reason
        return json.dumps(out), (2 if verdict.decision == "deny" else 0)
    return json.dumps({"decision": verdict.decision, "reason": verdict.reason}), 0


def _audit_verdict(harness: str, req: Request | None, verdict: Verdict) -> None:
    """Best-effort durable audit trail: one JSONL record per delivered
    verdict, appended strictly after the verdict has already been written to
    stdout. append_jsonl is best-effort: on a write failure it logs one line
    to stderr (always; its default mode forces DEBUG level) but never raises, so a full log disk still cannot
    block the harness IPC — the audit line is merely lost. ``decision``
    stays a strict two-value enum: warn (and a disabled guard) record as
    "allow", with the deciding rule named separately ("GUARD_RAILS_OFF" for
    a disabled guard). The bash-family target is the command; the
    write-family target is the file path; both pass through
    redact_secrets before storage. Record construction and the write are
    shared with the fast path (:func:`_audit_record`,
    :func:`_append_audit_record`), so both produce identical lines."""
    target = "" if req is None else (req.command if req.tool == "bash" else req.path)
    _append_audit_record(
        _audit_record(
            harness,
            req.tool if req is not None else "",
            target,
            verdict.rule or "default-allow",
            "deny" if verdict.decision == "deny" else "allow",
        )
    )


def _unreadable_guarded_call(harness: str, payload: object) -> bool:
    """Whether a payload :func:`parse_payload` refused is one the guard acts
    on: unparseable JSON, or a Bash or write-family tool whose arguments it
    could not read. Any other tool is no business of the guard's."""
    if not isinstance(payload, dict):
        return True
    if harness == "claude":
        name = payload.get("tool_name")
    elif harness == "agy":
        call = payload.get("toolCall")
        name = call.get("name") if isinstance(call, dict) else None
    else:
        name = payload.get("toolName")
    return tool_family(name) in ("bash", "write", "read")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="pre-tool guard shared by every harness",
    )
    parser.add_argument(
        "--harness",
        choices=["claude", "agy", "copilot", "pi", "opencode"],
        help=(
            "name the calling harness: claude/agy/copilot read that "
            "harness's payload on stdin and answer in its shape; pi and "
            "opencode use the neutral flag form and only label the audit trail"
        ),
    )
    parser.add_argument("--tool", help="tool name, for the neutral form")
    parser.add_argument("--cwd", help="session working directory, for the neutral form")
    parser.add_argument(
        "--path", help="target file path, for the neutral write-family form"
    )
    parser.add_argument(
        "--command", help="shell command, for the neutral bash-family form"
    )
    cli_common.add_verbosity_args(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    off = os.environ.get("GUARD_RAILS_OFF") == "1"

    # pi passes --harness pi but is still the neutral flag form (no stdin);
    # the label only tags the audit trail. claude/agy/copilot read a native
    # payload on stdin and get a native-shaped verdict back.
    stdin_harness = (
        args.harness
        if args.harness and args.harness not in _NEUTRAL_HARNESSES
        else None
    )
    neutral_harness = (
        args.harness if args.harness and args.harness in _NEUTRAL_HARNESSES else ""
    )

    if off:
        # Bypass every rule, including layout errors, exactly as before.
        claims = LocalClaimLookup()
    else:
        layout_reason = _layout_error_reason()
        if layout_reason is not None:
            verdict = Verdict(
                "deny",
                layout_reason,
                rule="layout-error",
            )
            if stdin_harness:
                out, code = render(stdin_harness, verdict)
                if stdin_harness == "copilot" and verdict.reason:
                    print(verdict.reason, file=sys.stderr)
                _emit(out)
                _audit_verdict(stdin_harness, None, verdict)
                return code
            req = Request(
                tool=tool_family(args.tool),
                cwd=args.cwd or "",
                path=args.path or "",
                command=args.command or "",
            )
            out, code = render(None, verdict)
            _emit(out)
            _audit_verdict(neutral_harness, req, verdict)
            return code
        claims = LocalClaimLookup()

    if stdin_harness:
        try:
            payload = json.loads(sys.stdin.read() or "{}")
        except ValueError:
            payload = None
        req = parse_payload(stdin_harness, payload) if payload is not None else None
        if (
            req is not None
            and req.tool == "read"
            and worker_policy.worker_slug() is None
        ):
            # No worker to judge: an allow needs neither the read rules nor
            # an audit target. pi skips the guard entirely outside workers;
            # the other harnesses keep this cheap common path.
            verdict = Verdict("allow")
            out, code = render(stdin_harness, verdict)
            _emit(out)
            _audit_verdict(stdin_harness, None, verdict)
            return code
        if req is None:
            unread = Verdict("allow")
            if (
                not off
                and worker_policy.worker_slug() is not None
                and _unreadable_guarded_call(stdin_harness, payload)
            ):
                unread = Verdict(
                    "deny",
                    "guard-rails could not read this tool call; a worker session "
                    "fails closed. Report this to the foreman.",
                    rule="worker-guard-error",
                )
            out, code = render(stdin_harness, unread)
            if stdin_harness == "copilot" and unread.reason:
                print(unread.reason, file=sys.stderr)
            _emit(out)
            _audit_verdict(stdin_harness, None, unread)
            return code
        if not off and stdin_harness in ("agy", "copilot") and req.tool == "bash":
            destructive = evaluate_bash_destructive(req.command)
            if destructive.decision == "deny":
                out, code = render(stdin_harness, destructive)
                if stdin_harness == "copilot" and destructive.reason:
                    print(destructive.reason, file=sys.stderr)
                _emit(out)
                _audit_verdict(stdin_harness, req, destructive)
                return code
        verdict = evaluate(req, claims)
        cli_common.vprint(
            f"[guard-rails] {verdict.decision}: {verdict.reason}",
            verbose=args.verbose,
        )
        out, code = render(stdin_harness, verdict)
        if stdin_harness == "copilot" and verdict.reason:
            print(verdict.reason, file=sys.stderr)
        _emit(out)
        _audit_verdict(stdin_harness, req, verdict)
        return code

    req = Request(
        tool=tool_family(args.tool),
        cwd=args.cwd or "",
        path=args.path or "",
        command=args.command or "",
        name=args.tool or "",
    )
    if req.tool == "read" and worker_policy.worker_slug() is None:
        verdict = Verdict("allow")
        out, code = render(None, verdict)
        _emit(out)
        _audit_verdict(neutral_harness, None, verdict)
        return code
    verdict = evaluate(req, claims)
    out, code = render(None, verdict)
    _emit(out)
    _audit_verdict(neutral_harness, req, verdict)
    return code


# Set once a verdict line is on stdout: the worker deadline below must never
# print a second one.
_delivered = False

WORKER_GUARD_DEADLINE_S = 7.0
"""A worker session's own deadline, under the 10 s hook timeouts agy and
Copilot give this script, so a hung check denies instead of timing out."""


def _emit(out: str) -> None:
    global _delivered
    print(out)
    sys.stdout.flush()
    _delivered = True


class _GuardDeadline(Exception):
    pass


def _on_deadline(signum: int, frame: object) -> None:
    if not _delivered:
        raise _GuardDeadline


def _fail_closed(argv: list[str], reason: str) -> int:
    """Deliver a deny in the calling harness's shape when a worker session's
    guard cannot reach a verdict."""
    harness = None
    if "--harness" in argv:
        at = argv.index("--harness")
        named = argv[at + 1] if at + 1 < len(argv) else None
        harness = named if named in _HARNESS_ALLOW else None
    verdict = Verdict(
        "deny",
        f"guard-rails could not decide ({reason}); a worker session fails "
        "closed. Report this to the foreman.",
        rule="worker-guard-error",
    )
    out, code = render(harness, verdict)
    if harness == "copilot":
        print(verdict.reason, file=sys.stderr)
    _emit(out)
    with contextlib.suppress(Exception):
        _audit_verdict(harness or "", None, verdict)
    return code


def run(argv: list[str] | None = None) -> int:
    """:func:`main`, failing closed in a worker session: an error or the
    worker deadline denies the call there. Interactive sessions keep failing
    open (an error there is a crash the harness reads as no verdict)."""
    argv = sys.argv[1:] if argv is None else argv
    if worker_policy.worker_slug() is None or os.environ.get("GUARD_RAILS_OFF") == "1":
        return main(argv)
    previous = signal.signal(signal.SIGALRM, _on_deadline)
    signal.setitimer(signal.ITIMER_REAL, WORKER_GUARD_DEADLINE_S)
    try:
        return main(argv)
    except _GuardDeadline:
        return _fail_closed(argv, f"no verdict within {WORKER_GUARD_DEADLINE_S:g} s")
    except Exception as exc:  # noqa: BLE001 -- any failure must deny here
        if _delivered:
            raise
        return _fail_closed(argv, f"{type(exc).__name__}: {exc}")
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


if __name__ == "__main__":
    sys.exit(run())
