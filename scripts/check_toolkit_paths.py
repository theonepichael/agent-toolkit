#!/usr/bin/env python3
"""Repository checks for the toolkit-home migration: path ownership and writer inventory.

ownership   Classify every ``.claude`` path reference in the tracked files as
            toolkit (moves in the cutover), harness (the Claude harness's own
            installation, never moves), or foreign (origin-repo scripts
            symlinked into ~/.claude/scripts, and hooks a third party installs
            into ~/.claude/hooks, never moved or flagged). A
            reference no rule covers fails. References are found three ways:
            plain text, Python ``Path`` constructions (AST), and TypeScript /
            JavaScript ``join(...)`` calls.
inventory   Check that every entry links.toml installs has a declared kind with
            a checked obligation: Python modules declare ``TOOLKIT_DATA`` (and
            optionally ``TOOLKIT_DATA_VIA``); TypeScript / JavaScript files need a
            row in ``NON_PYTHON``; everything else is an asset covered by the
            ownership check. A new entry with no kind fails.
generators  Check the generator inventory (``GENERATORS``): every file a
            generator emits is claimed by exactly one row, every declared
            output is tracked, and no generated output still names a
            toolkit-owned path under ``.claude``.
hand-authored
            Check every tracked file no generator emits and no test tree
            holds: none may name a toolkit-owned path under ``.claude``,
            unless a ``LEGACY_PATH_EXEMPT`` row covers it. Each row names its
            owner or reason; a row that no longer matches a legacy reference
            is stale and fails, so it is deleted when its owner lands.
links       Check that no links.toml row installs into a harness home it does
            not serve: a row gated to one harness stays out of every other
            harness's home, and a row with no harness selector stays out of
            all of them, so a single-harness install creates no other
            harness's home.

The ``TOOLKIT_DATA`` markers are declarations and these rules are a tripwire,
not proof of lock coverage: the execution tests in
test/test_migration_lock_adoption.py are the proof, and every ``writer`` must
be named there.

Usage
  check_toolkit_paths.py ownership [--report]
  check_toolkit_paths.py inventory [--report]
  check_toolkit_paths.py generators [--report]
  check_toolkit_paths.py hand-authored [--report]
  check_toolkit_paths.py links [--report]

Exit codes
  0 everything classified and every obligation holds; 1 problems (listed on
  stdout, one per line).
"""

from __future__ import annotations

import argparse
import ast
import importlib
import os
import re
import sys
import tomllib
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from link_inspect import LinkSpec

REPO = Path(__file__).resolve().parent.parent

FOREIGN_SCRIPTS = frozenset(
    {
        "dev_status_sync.py",
        "watchcommit_activity.py",
        "gen_core_instructions.py",
    }
)
# Hook scripts a third party installs into ~/.claude/hooks (herdr's own
# Claude integration); the toolkit never installs or moves them.
FOREIGN_HOOKS = frozenset({"herdr-agent-state.sh"})
TOOLKIT_DATA_ENTRIES = frozenset(
    {
        "backlog",
        "backlog-out-of-scope",
        "grill",
        "to-tickets",
        "standup",
        "guard_rails_audit.jsonl",
        "backend_calls.jsonl",
        "launch_log.jsonl",
        "question-answers",
        "toolkit_state.json",
        "toolkit_sync.json",
        # unclassified data the rollout carries to the toolkit home
        "plans",
        "draft-issues",
        "analysis",
        "artifacts",
        "bug-reports",
        "backlog.json",
        "backlog-history.json",
    }
)
TOOLKIT_TOP = frozenset({"scripts", "hooks", "icons"})
HARNESS_TOP = frozenset(
    {
        "commands",
        "skills",
        "agents",
        "output-styles",
        "projects",
        "daemon",
        "plugins",
        "CLAUDE.md",
        "settings.json",
        "settings.local.json",
        "keybindings.json",
        "statsig",
        "todos",
        "shell-snapshots",
        "ide",
    }
)
CLASSES = ("toolkit", "harness", "foreign")
SKIP_FILES = frozenset({"uv.lock", "pi/package-lock.json", "INTERFACES.md"})
TEST_TREES = ("test/", "pi/test/", "agent-scripts/test_")
MARKER_RE = re.compile(r"path-ownership:\s*(toolkit|harness|foreign)\b")

# ── TypeScript / JavaScript files installed by links.toml ────────────────────
# status: "no-toolkit-data" (never touches toolkit data paths) or "unlocked"
# (touches them without the migration lock; the reason says why). This table
# is the checkout-local record the migration plan's risk register refers to.
NON_PYTHON: dict[str, tuple[str, str]] = {
    "agy/hooks/agy-elapsed.js": (
        "no-toolkit-data",
        "state file lives in the OS temp directory",
    ),
    "opencode/plugin/guard-rails.ts": (
        "no-toolkit-data",
        "calls the locked Python CLI; writes no toolkit data itself",
    ),
    "opencode/plugins/trust-session.ts": (
        "no-toolkit-data",
        "reads per-session trust state; does not write toolkit data",
    ),
    "opencode/tui/permission-gate/tui.ts": (
        "no-toolkit-data",
        "toggles only explicit per-session trust state",
    ),
    "opencode/tui/trust-session/tui.ts": (
        "no-toolkit-data",
        "toggles only explicit per-session trust state",
    ),
    "opencode/tui/model-picker/tui.ts": (
        "no-toolkit-data",
        "model comparison overlay; switches the open session model through the client",
    ),
    "opencode/trust-state.ts": (
        "no-toolkit-data",
        "shared state helper writes only explicit per-session trust records",
    ),
    "opencode/plugin/notify.ts": (
        "no-toolkit-data",
        "calls the locked Python CLI; writes no toolkit data itself",
    ),
    "opencode/plugin/ruff-format-on-edit.ts": (
        "no-toolkit-data",
        "touches no toolkit data paths",
    ),
    "pi/extensions/compaction-backlog-sync.ts": (
        "no-toolkit-data",
        "calls the locked Python CLI; writes no toolkit data itself",
    ),
    "pi/extensions/custom-footer.ts": (
        "no-toolkit-data",
        "calls the locked Python CLI; writes no toolkit data itself",
    ),
    "pi/extensions/cwd.ts": (
        "no-toolkit-data",
        "touches no toolkit data paths",
    ),
    "pi/extensions/delegate-tool.ts": (
        "no-toolkit-data",
        "writes only a log in a fresh OS temp directory",
    ),
    "pi/extensions/work-tracker-tool.ts": (
        "no-toolkit-data",
        "calls the locked Python CLI; writes no toolkit data itself",
    ),
    "pi/extensions/exit-alias.ts": (
        "no-toolkit-data",
        "touches no toolkit data paths",
    ),
    "pi/extensions/fatal-error-exit.ts": (
        "no-toolkit-data",
        "touches no toolkit data paths",
    ),
    "pi/extensions/grill-tool.ts": (
        "no-toolkit-data",
        "calls the locked Python CLI; writes no toolkit data itself",
    ),
    "pi/extensions/guard-rails.ts": (
        "no-toolkit-data",
        "calls the locked Python CLI; writes no toolkit data itself",
    ),
    "pi/extensions/herdr-blocked-bridge.ts": (
        "no-toolkit-data",
        "touches no toolkit data paths",
    ),
    "pi/extensions/model-picker.ts": (
        "no-toolkit-data",
        "writes only the harness's own pi settings",
    ),
    "pi/extensions/notify.ts": (
        "no-toolkit-data",
        "calls the locked Python CLI; writes no toolkit data itself",
    ),
    "pi/extensions/pending-plan-surface.ts": (
        "no-toolkit-data",
        "calls the locked Python CLI; writes no toolkit data itself",
    ),
    "pi/extensions/permission-gate.ts": (
        "no-toolkit-data",
        "touches no toolkit data paths",
    ),
    "pi/extensions/philosophy-header.ts": (
        "no-toolkit-data",
        "touches no toolkit data paths",
    ),
    "pi/extensions/question-tool.ts": (
        "unlocked",
        (
            "takes the foreman's answer file under data/question-answers by rename "
            "(or replaces it with a .rejected note); one writer and one taker per "
            "tool call, so no lock"
        ),
    ),
    "pi/extensions/ruff-format-on-edit.ts": (
        "no-toolkit-data",
        "touches no toolkit data paths",
    ),
    "pi/extensions/adversarial-review-tool.ts": (
        "no-toolkit-data",
        "calls the locked Python CLI; writes no toolkit data itself",
    ),
    "pi/extensions/standup-tool.ts": (
        "no-toolkit-data",
        "calls the locked Python CLI; writes no toolkit data itself",
    ),
    "pi/extensions/to-tickets-tool.ts": (
        "no-toolkit-data",
        "calls the locked Python CLI; writes no toolkit data itself",
    ),
    "pi/extensions/trust-session.ts": (
        "no-toolkit-data",
        "touches no toolkit data paths",
    ),
    "pi/extensions/decision-registry-tool.ts": (
        "no-toolkit-data",
        "calls the locked Python CLI; writes no toolkit data itself",
    ),
    "pi/extensions/script-lib/script-output.ts": (
        "no-toolkit-data",
        "touches no toolkit data paths",
    ),
}

KINDS = ("writer", "reader", "none", "harness-owned", "infrastructure")
INFRASTRUCTURE = frozenset(
    {"agent_toolkit_paths", "migration_lock", "cli_common", "fault_checkpoint"}
)
ADOPTION_TESTS = REPO / "test" / "test_migration_lock_adoption.py"

# ── reference extraction ─────────────────────────────────────────────────────


_TEXT_RE = re.compile(
    r"(?:^|(?<=[\s/~\"'(=`$\[,]))\.claude((?:/[A-Za-z0-9_.-]+)*)(/(?:\*|<))?"
)
_SEGMENT_STOP = re.compile(r"[<*{]")


def _segments(tail: str) -> tuple[str, ...]:
    parts = [p for p in tail.split("/") if p]
    out: list[str] = []
    for p in parts:
        if _SEGMENT_STOP.search(p):
            break
        out.append(p.rstrip(".,;:)'\"`"))
    return tuple(p for p in out if p)


def text_references(text: str) -> list[tuple[int, tuple[str, ...]]]:
    refs: list[tuple[int, tuple[str, ...]]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for m in _TEXT_RE.finditer(line):
            refs.append((lineno, _segments(m.group(1))))
    return refs


def _flatten_div(node: ast.AST, env: dict[str, list[str | None]]) -> list[str | None]:
    """Flatten ``a / b / c`` into string parts; None marks an opaque operand."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _flatten_div(node.left, env) + _flatten_div(node.right, env)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.Name) and node.id in env:
        return list(env[node.id])
    return [None]


def _root_segments(
    parts: Sequence[str | None], root: str = ".claude"
) -> tuple[str, ...] | None:
    """Segments after the first ``root`` in ``parts``, or None if absent."""
    flat: list[str | None] = []
    for p in parts:
        if p is None:
            flat.append(None)
        else:
            flat.extend(x for x in p.replace("~/", "/").split("/") if x)
    if root not in flat:
        return None
    after: list[str] = []
    for p in flat[flat.index(root) + 1 :]:
        if p is None or _SEGMENT_STOP.search(p):
            break
        after.append(p)
    return tuple(after)


def python_references(tree: ast.AST) -> list[tuple[int, tuple[str, ...]]]:
    """``.claude`` paths built in code (not plain strings): ``/`` chains and calls."""
    env: dict[str, list[str | None]] = {}
    refs: list[tuple[int, tuple[str, ...]]] = []
    seen: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and isinstance(node.value, ast.BinOp):
                parts = _flatten_div(node.value, env)
                if _root_segments(parts) is not None:
                    env[target.id] = parts
    for node in ast.walk(tree):
        parts: list[str | None] | None = None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parts = _flatten_div(node, env)
        elif isinstance(node, ast.Call):
            func = node.func
            name = (
                func.attr
                if isinstance(func, ast.Attribute)
                else getattr(func, "id", "")
            )
            if name in ("Path", "join", "expanduser", "PurePath"):
                parts = [
                    a.value
                    if isinstance(a, ast.Constant) and isinstance(a.value, str)
                    else None
                    for a in node.args
                ]
        if parts is None:
            continue
        segs = _root_segments(parts)
        line = getattr(node, "lineno", 0)
        key = hash((line, segs))
        if segs is not None and key not in seen:
            seen.add(key)
            refs.append((line, segs))
    return refs


# esbuild renames colliding imports with a numeric suffix (join2, resolve3).
_JS_CALL_PATTERN = r"(?:join|resolve)\d*"
_JS_JOIN_RE = re.compile(rf"\b{_JS_CALL_PATTERN}\(([^()]*(?:\([^()]*\)[^()]*)*)\)")
_JS_STR_RE = re.compile(r"""^\s*["'`]([^"'`]*)["'`]\s*$""")
_SCRIPT_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+\.py")
# A script-shaped root is either a literal `~/.agent-toolkit/scripts/<name>`
# or the two quoted arguments of a join/resolve call.
_LITERAL_SCRIPT_RE = re.compile(r"\.agent-toolkit/scripts/([^\s\"'`)\];,]+)")
_JOIN_SCRIPT_MARKER_RE = re.compile(
    r"\.agent-toolkit[\"'`]\s*,\s*[\"'`]\s*scripts[\"'`]"
)


def _js_arg(raw: str) -> str | None:
    """The quoted string argument, or None for an opaque argument."""
    s = _JS_STR_RE.match(raw)
    return s.group(1) if s else None


def js_references(text: str) -> list[tuple[int, tuple[str, ...]]]:
    refs: list[tuple[int, tuple[str, ...]]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for m in _JS_JOIN_RE.finditer(line):
            parts = [_js_arg(a) for a in m.group(1).split(",")]
            segs = _root_segments(parts)
            if segs is not None:
                refs.append((lineno, segs))
    return refs


class ScriptRef(NamedTuple):
    """A `~/.agent-toolkit/scripts/...` reference in a TS/JS source."""

    line: int
    script: str | None  # None marks a reference the extractor cannot resolve


def script_markers(text: str) -> Iterator[re.Match[str]]:
    """Every script-shaped toolkit root in the source, in file order."""
    yield from _LITERAL_SCRIPT_RE.finditer(text)
    yield from _JOIN_SCRIPT_MARKER_RE.finditer(text)


def ts_script_references(text: str) -> list[ScriptRef]:
    """Find toolkit script references in TypeScript/JavaScript source.

    The two extractors cover the join/resolve and literal spellings. Every
    script-shaped root left unaccounted for by either one fails loudly, so a
    form the extractors do not understand is never silently skipped.
    """
    found: dict[tuple[int, str | None], None] = {}
    resolved: set[int] = set()

    def add(line: int, script: str | None, pos: int) -> None:
        found.setdefault((line, script))
        if script is not None:
            resolved.add(pos)

    for m in _JS_JOIN_RE.finditer(text):
        parts = [_js_arg(a) for a in m.group(1).split(",")]
        segs = _root_segments(parts, ".agent-toolkit")
        marker = _JOIN_SCRIPT_MARKER_RE.search(m.group(0))
        if marker is None:
            continue
        pos = m.start() + marker.start()
        line = text.count("\n", 0, pos) + 1
        if segs is not None and len(segs) == 2 and _SCRIPT_NAME_RE.fullmatch(segs[1]):
            add(line, segs[1], pos)

    for m in _LITERAL_SCRIPT_RE.finditer(text):
        line = text.count("\n", 0, m.start()) + 1
        leaf = m.group(1)
        add(line, leaf if _SCRIPT_NAME_RE.fullmatch(leaf) else None, m.start())

    for m in script_markers(text):
        if m.start() not in resolved:
            add(text.count("\n", 0, m.start()) + 1, None, m.start())

    return [
        ScriptRef(line, script)
        for line, script in sorted(found, key=lambda ref: (ref[0], ref[1] or ""))
    ]


def classify(segs: tuple[str, ...]) -> str | None:
    """Ownership class for the segments after ``.claude``; None = unclassified."""
    if not segs:
        return "harness"
    top = segs[0]
    if top == "scripts":
        if len(segs) > 1 and segs[1] in FOREIGN_SCRIPTS:
            return "foreign"
        return "toolkit"
    if top == "data":
        if len(segs) == 1 or segs[1] in TOOLKIT_DATA_ENTRIES:
            return "toolkit"
        return None
    if top == "hooks" and len(segs) > 1 and segs[1] in FOREIGN_HOOKS:
        return "foreign"
    if top in TOOLKIT_TOP:
        return "toolkit"
    if top in HARNESS_TOP:
        return "harness"
    return None


# ── ownership check ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Reference:
    path: str
    line: int
    segments: tuple[str, ...]
    cls: str | None
    marked: bool


def _ls_files(repo: Path, *pathspecs: str) -> list[str]:
    """Tracked paths in ``repo``, optionally narrowed by git pathspecs.

    Raises when git fails, so a broken listing never reads as "no files".
    """
    proc = _agent_script("cli_common").run_git(
        ["ls-files", "-z", "--", *pathspecs], cwd=repo, text=False
    )
    if proc is None:
        raise RuntimeError(f"git ls-files in {repo} could not run or timed out")
    if proc.returncode != 0:
        detail = os.fsdecode(proc.stderr).strip()
        raise RuntimeError(
            f"git ls-files in {repo} failed (exit {proc.returncode}): {detail}"
        )
    return [name for name in os.fsdecode(proc.stdout).split("\0") if name]


def tracked_files(repo: Path, skip: frozenset[str] = SKIP_FILES) -> list[str]:
    return [f for f in _ls_files(repo) if f not in skip and "node_modules/" not in f]


def references_in(rel: str, text: str) -> list[Reference]:
    found: dict[tuple[int, tuple[str, ...]], None] = {}
    for item in text_references(text):
        found.setdefault(item)
    if rel.endswith(".py"):
        try:
            tree = ast.parse(text)
        except SyntaxError:
            tree = None
        if tree is not None:
            for item in python_references(tree):
                found.setdefault(item)
    if rel.endswith((".ts", ".js", ".mjs")):
        for item in js_references(text):
            found.setdefault(item)
    lines = text.splitlines()
    refs: list[Reference] = []
    for line, segs in found:
        source_line = lines[line - 1] if 0 < line <= len(lines) else ""
        m = MARKER_RE.search(source_line)
        cls = m.group(1) if m else classify(segs)
        refs.append(Reference(rel, line, segs, cls, m is not None))
    return sorted(refs, key=lambda r: (r.path, r.line, r.segments))


def ownership(
    repo: Path, files: Iterable[str] | None = None
) -> tuple[list[Reference], list[str]]:
    refs: list[Reference] = []
    problems: list[str] = []
    for rel in files if files is not None else tracked_files(repo):
        path = repo / rel
        try:
            text = path.read_text()
        except (UnicodeDecodeError, IsADirectoryError, FileNotFoundError):
            continue
        if ".claude" not in text:
            continue
        for ref in references_in(rel, text):
            refs.append(ref)
            if ref.cls is None and not rel.startswith(TEST_TREES):
                shown = "/".join((".claude",) + ref.segments)
                problems.append(
                    f"{rel}:{ref.line}: {shown}: unclassified -- add a rule to "
                    "scripts/check_toolkit_paths.py (toolkit, harness, or foreign), "
                    "or mark the line 'path-ownership: <class>'"
                )
    return refs, problems


# ── inventory check ──────────────────────────────────────────────────────────


def _marker(tree: ast.Module, name: str) -> object:
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            try:
                return ast.literal_eval(node.value)
            except ValueError:
                return None
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
            and node.value is not None
        ):
            try:
                return ast.literal_eval(node.value)
            except ValueError:
                return None
    return None


def _code_text(tree: ast.Module) -> str:
    """Source with docstrings removed (references inside prose do not count)."""
    body = tree.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(getattr(body[0], "value", None), ast.Constant)
    ):
        body = body[1:]
    return "\n".join(ast.unparse(n) for n in body)


@dataclass
class PyModule:
    name: str
    kind: object
    via: object
    code: str
    imports: frozenset[str]


def _imports(tree: ast.Module) -> frozenset[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return frozenset(names)


def _installed(repo: Path) -> list[str]:
    data = tomllib.loads((repo / "links.toml").read_text())
    out: list[str] = []
    for entry in data.get("link", []):
        src = entry.get("src")
        if not isinstance(src, str):
            continue
        p = repo / src
        if p.is_dir():
            out.extend(
                f for f in tracked_files(repo) if f.startswith(src.rstrip("/") + "/")
            )
        else:
            out.append(src)
    return sorted(set(out))


def inventory(
    repo: Path, entries: Sequence[str] | None = None
) -> tuple[Counter[str], list[str]]:
    counts: Counter[str] = Counter()
    problems: list[str] = []
    modules: dict[str, PyModule] = {}
    installed = list(entries) if entries is not None else _installed(repo)
    for src in installed:
        if src.endswith(".py"):
            tree = ast.parse((repo / src).read_text())
            name = Path(src).stem
            modules[name] = PyModule(
                name,
                _marker(tree, "TOOLKIT_DATA"),
                _marker(tree, "TOOLKIT_DATA_VIA"),
                _code_text(tree),
                _imports(tree),
            )
        elif src.endswith((".ts", ".js", ".mjs")):
            row = NON_PYTHON.get(src)
            if row is None:
                problems.append(
                    f"{src}: no NON_PYTHON row -- add one to scripts/check_toolkit_paths.py "
                    "('no-toolkit-data', or 'unlocked' with a reason)"
                )
                continue
            status, reason = row
            if status not in ("no-toolkit-data", "unlocked") or (
                status == "unlocked" and not reason.strip()
            ):
                problems.append(f"{src}: bad NON_PYTHON row {row!r}")
            counts[f"non-python:{status}"] += 1
        elif (
            src.endswith(
                (".md", ".json", ".toml", ".zsh", ".sh", ".svg", ".png", ".ico")
            )
            or "/icons" in src
        ):
            counts["asset"] += 1
        else:
            problems.append(f"{src}: unknown kind of installed entry")
    adoption_text = ADOPTION_TESTS.read_text() if ADOPTION_TESTS.exists() else ""
    for mod in modules.values():
        problems.extend(_check_module(mod, modules, adoption_text))
        counts[f"python:{mod.kind}"] += 1
    return counts, problems


def _check_module(
    mod: PyModule, modules: dict[str, PyModule], adoption_text: str
) -> list[str]:
    where = f"agent-scripts/{mod.name}.py"
    if mod.kind not in KINDS:
        kinds = ", ".join(KINDS)
        return [f"{where}: TOOLKIT_DATA must be one of {kinds} (found {mod.kind!r})"]
    via = mod.via if mod.via is not None else ()
    if not isinstance(via, tuple) or not all(isinstance(v, str) for v in via):
        return [f"{where}: TOOLKIT_DATA_VIA must be a tuple of module names"]
    problems: list[str] = []
    for target in via:
        if target not in modules:
            problems.append(
                f"{where}: TOOLKIT_DATA_VIA names {target!r}, not an installed module"
            )
    if problems:
        return problems
    if _via_cycle(mod.name, modules):
        return [f"{where}: TOOLKIT_DATA_VIA has a cycle"]
    locks = "migration_lock" in mod.imports
    paths = "agent_toolkit_paths" in mod.imports
    if mod.kind == "infrastructure":
        if mod.name not in INFRASTRUCTURE:
            problems.append(
                f"{where}: 'infrastructure' is only for {sorted(INFRASTRUCTURE)}"
            )
    elif mod.kind == "writer":
        if any(modules[t].kind != "writer" for t in via):
            problems.append(f"{where}: a writer may only delegate to writers")
        if not locks and not (
            via and all("migration_lock" in modules[t].imports for t in via)
        ):
            problems.append(
                f"{where}: writer does not reference migration_lock (itself or via)"
            )
        if not paths and not via:
            problems.append(
                f"{where}: writer does not reference agent_toolkit_paths (itself or via)"
            )
        if not re.search(rf"\b{re.escape(mod.name)}\b", adoption_text):
            problems.append(
                f"{where}: writer has no execution test naming it in "
                "test/test_migration_lock_adoption.py"
            )
    elif mod.kind == "reader":
        if locks:
            problems.append(
                f"{where}: reader references migration_lock (a module that locks is a writer)"
            )
        if not paths and not via:
            problems.append(
                f"{where}: reader does not reference agent_toolkit_paths (itself or via)"
            )
        if any(modules[t].kind not in ("reader", "writer") for t in via):
            problems.append(
                f"{where}: a reader may only delegate to readers or writers"
            )
    elif mod.kind == "none":
        built = any(
            segs[:1] == ("data",) for _l, segs in python_references(ast.parse(mod.code))
        )
        if locks or paths or built:
            problems.append(
                f"{where}: marked 'none' but touches toolkit data paths or the lock"
            )
    return problems


def _via_cycle(start: str, modules: dict[str, PyModule]) -> bool:
    stack = [(start, frozenset({start}))]
    while stack:
        name, seen = stack.pop()
        via = modules[name].via or ()
        for t in via if isinstance(via, tuple) else ():
            if t in seen:
                return True
            if t in modules:
                stack.append((t, seen | {t}))
    return False


# ── generator inventory ──────────────────────────────────────────────────────

GENERATED_HEADER_RE = re.compile(
    r"<!-- generated by agent-scripts/(gen_[a-z_]+\.py) — do not edit"
)


def _agent_script(name: str) -> ModuleType:
    """Import a module from agent-scripts/, which is not on this script's path."""
    scripts = str(REPO / "agent-scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    return importlib.import_module(name)


@dataclass(frozen=True)
class Generator:
    """One generator: how to run it, how to check it, and what it emits.

    ``sources`` is documentation only; nothing checks it. ``link_lines``
    matches output lines that render a links.toml destination verbatim: those
    move when links.toml does, not when the generator's own text does.
    """

    command: str
    check: str | None
    sources: tuple[str, ...]
    outputs: Callable[[], list[str]]
    link_lines: re.Pattern[str] | None = None
    review_hidden: Callable[[], list[str]] = list


GENERATORS: dict[str, Generator] = {
    "gen_skills.py": Generator(
        "python3 agent-scripts/gen_skills.py",
        "python3 agent-scripts/gen_skills.py --check",
        ("templates/*.md.tmpl", "agent-scripts/gen_skills_params.py"),
        lambda: sorted(_agent_script("gen_skills").OUTPUT_PATHS.values()),
        review_hidden=lambda: _hidden_copies(_skill_copies()),
    ),
    "gen_adversarial_review.py": Generator(
        "python3 agent-scripts/gen_adversarial_review.py",
        "python3 agent-scripts/gen_adversarial_review.py --check",
        (
            "templates/adversarial_review.md.tmpl",
            "agent-scripts/gen_adversarial_review.py",
        ),
        lambda: sorted(_agent_script("gen_adversarial_review").HARNESS_TABLE),
        review_hidden=lambda: _hidden_copies(
            [sorted(_agent_script("gen_adversarial_review").HARNESS_TABLE)]
        ),
    ),
    "gen_hooks.py": Generator(
        "python3 agent-scripts/gen_hooks.py",
        "python3 agent-scripts/gen_hooks.py --check",
        (
            "agent-scripts/harness_spec.py",
            "claude/settings.json",
            "claude/settings.work.json",
        ),
        lambda: [
            str(p.relative_to(REPO))
            for p in _agent_script("gen_hooks").compile_hooks(REPO)
        ],
    ),
    "gen_permissions.py": Generator(
        "python3 agent-scripts/gen_permissions.py",
        "python3 agent-scripts/gen_permissions.py --check",
        (
            "agent-scripts/permission_matrix.py",
            "claude/settings.json",
            "claude/settings.work.json",
            "opencode/opencode.jsonc",
            "pi/extensions/permission-gate.ts",
        ),
        # claude/settings*.json are co-generated key by key: gen_hooks.py owns
        # `hooks`, gen_permissions.py owns `permissions`. The one-owner rule is
        # per file, so those two stay on the gen_hooks.py row and only the
        # files gen_permissions.py alone writes are declared here.
        lambda: [
            str(p.relative_to(REPO))
            for p in _agent_script("gen_permissions").compile_permissions(REPO)
            if str(p.relative_to(REPO))
            not in _agent_script("gen_permissions").CLAUDE_TARGETS
        ],
    ),
    "gen_interfaces.py": Generator(
        "python3 agent-scripts/gen_interfaces.py [--update-fingerprints]",
        "python3 agent-scripts/gen_interfaces.py --check",
        ("agent-scripts/*.py", "links.toml", "the harness command trees"),
        lambda: ["INTERFACES.md", "agent-scripts/contract_fingerprints.json"],
        # the per-module "Installed at" line and the asset table's link column
        re.compile(r"^(?:- Installed at: |\| `[^`]+` \| )`([^`]+)`"),
        review_hidden=lambda: [
            "INTERFACES.md",
            "agent-scripts/contract_fingerprints.json",
        ],
    ),
    "gen_shell_completion.py": Generator(
        "python3 agent-scripts/gen_shell_completion.py --harness all",
        None,
        ("agent-scripts/gen_shell_completion.py",),
        list,  # writes ~/.zsh/completions, outside the repository
    ),
}


def generators(
    repo: Path,
    table: dict[str, Generator] | None = None,
    files: Sequence[str] | None = None,
) -> list[str]:
    """Problems with the generator inventory: every generated file has one owner."""
    table = GENERATORS if table is None else table
    tracked = set(tracked_files(repo, frozenset()) if files is None else files)
    owners: dict[str, list[str]] = defaultdict(list)
    problems: list[str] = []
    for name, gen in table.items():
        for out in gen.outputs():
            owners[out].append(name)
            if out not in tracked:
                problems.append(f"{name}: declared output {out} is not tracked")
    for out, names in sorted(owners.items()):
        if len(names) > 1:
            problems.append(f"{out}: claimed by {', '.join(sorted(names))}")
    for rel in sorted(tracked):
        if not rel.endswith(".md") or rel in owners:
            continue
        try:
            text = (repo / rel).read_text()
        except (UnicodeDecodeError, IsADirectoryError, FileNotFoundError):
            continue
        m = GENERATED_HEADER_RE.search(text)
        if m:
            problems.append(
                f"{rel}: header names {m.group(1)} but no GENERATORS row "
                "declares it as an output"
            )
    return problems


# Where the one rendered copy of a template that a diff review still reads
# lives; a template with no copy there keeps its first copy by path.
REVIEWED_COPY_DIR = "claude/commands/"


def _skill_copies() -> list[list[str]]:
    """gen_skills' outputs grouped by the template each one renders."""
    gen_skills = _agent_script("gen_skills")
    groups: dict[str, list[str]] = defaultdict(list)
    for (skill, harness), out in gen_skills.OUTPUT_PATHS.items():
        groups[gen_skills.template_path_for(skill, harness)].append(out)
    return list(groups.values())


def _hidden_copies(groups: list[list[str]]) -> list[str]:
    """Every copy in ``groups`` but the one a diff review reads per template."""
    hidden: list[str] = []
    for outs in groups:
        reviewed = [o for o in outs if o.startswith(REVIEWED_COPY_DIR)] or sorted(outs)
        hidden += [o for o in outs if o != reviewed[0]]
    return hidden


def review_hidden_outputs(
    repo: Path,
    table: dict[str, Generator] | None = None,
    marked: Sequence[str] | None = None,
) -> list[str]:
    """Problems with .gitattributes' linguist-generated list, which diff reviews skip.

    It must name exactly the generators' ``review_hidden`` outputs, which keep
    one rendered copy of each template for review: more would hide
    hand-written text from review, fewer would send copies to the reviewer.
    """
    table = GENERATORS if table is None else table
    if marked is None:
        marked = _ls_files(repo, ":(attr:linguist-generated)")
    expected = {out for gen in table.values() for out in gen.review_hidden()}
    problems = [
        f"{rel}: marked linguist-generated in .gitattributes, so diff reviews "
        "would skip it, but it is hand-written or its template's reviewed copy"
        for rel in sorted(set(marked) - expected)
    ]
    problems += [
        f"{rel}: generated copy not marked linguist-generated in .gitattributes, "
        "so diff reviews would read it"
        for rel in sorted(expected - set(marked))
    ]
    return problems


def _link_destinations(repo: Path) -> frozenset[str]:
    data = tomllib.loads((repo / "links.toml").read_text())
    return frozenset(
        e["dest"] for e in data.get("link", []) if isinstance(e.get("dest"), str)
    )


def generated_legacy_references(
    repo: Path, table: dict[str, Generator] | None = None
) -> list[str]:
    """Toolkit-owned ``.claude`` paths a generator still emits.

    Harness-owned and foreign references pass, as in the ownership check. A
    line the row's ``link_lines`` pattern matches passes when it names an
    actual links.toml destination.
    """
    table = GENERATORS if table is None else table
    dests = _link_destinations(repo)
    problems: list[str] = []
    for name, gen in table.items():
        for rel in gen.outputs():
            try:
                text = (repo / rel).read_text()
            except FileNotFoundError:
                continue
            lines = text.splitlines()
            for ref in references_in(rel, text):
                if ref.cls != "toolkit":
                    continue
                line = lines[ref.line - 1] if 0 < ref.line <= len(lines) else ""
                m = gen.link_lines.match(line) if gen.link_lines else None
                if m and m.group(1) in dests:
                    continue
                shown = "/".join((".claude",) + ref.segments)
                problems.append(
                    f"{rel}:{ref.line}: {shown}: legacy toolkit path emitted by "
                    f"{name} -- route it through harness_spec.TOOLKIT_PATH_TOKENS"
                )
    return problems


# ── hand-authored check ──────────────────────────────────────────────────────


LEGACY_PATH_EXEMPT: dict[str, str] = {
    # One tracked file per row, so each row's owner and staleness are exact.
    # Permanent: this file names the legacy layout on purpose (it classifies
    # the ``.claude`` references every other file must avoid).
    "scripts/check_toolkit_paths.py": "classifies legacy paths",
}


def hand_authored_legacy_references(
    repo: Path,
    files: Sequence[str] | None = None,
    exempt: dict[str, str] | None = None,
    table: dict[str, Generator] | None = None,
) -> list[str]:
    """Toolkit-owned ``.claude`` paths in files no generator emits.

    Scans every tracked file except generator outputs (the ``generators``
    check's) and test trees. A file an exemption row covers is skipped; a
    row that covers no file with a legacy reference is reported as stale.
    """
    exempt = LEGACY_PATH_EXEMPT if exempt is None else exempt
    table = GENERATORS if table is None else table
    generated = {out for gen in table.values() for out in gen.outputs()}
    used: set[str] = set()
    problems: list[str] = []
    for rel in tracked_files(repo) if files is None else files:
        if rel in generated or rel.startswith(TEST_TREES):
            continue
        try:
            text = (repo / rel).read_text()
        except (UnicodeDecodeError, IsADirectoryError, FileNotFoundError):
            continue
        if ".claude" not in text:
            continue
        legacy = [r for r in references_in(rel, text) if r.cls == "toolkit"]
        if not legacy:
            continue
        if rel in exempt:
            used.add(rel)
            continue
        for ref in legacy:
            shown = "/".join((".claude",) + ref.segments)
            problems.append(
                f"{rel}:{ref.line}: {shown}: legacy toolkit path in a "
                "hand-authored file -- use ~/.agent-toolkit/" + "/".join(ref.segments)
            )
    for pattern in sorted(set(exempt) - used):
        problems.append(
            f"LEGACY_PATH_EXEMPT[{pattern!r}]: stale -- it covers no legacy "
            "reference any more; delete the row"
        )
    return problems


# ── CLI ──────────────────────────────────────────────────────────────────────


def cmd_ownership(args: argparse.Namespace) -> int:
    refs, problems = ownership(REPO)
    for p in problems:
        print(p)
    if args.report:
        by_class: dict[str, set[str]] = defaultdict(set)
        counts: Counter[str] = Counter()
        for r in refs:
            key = r.cls or "unclassified"
            counts[key] += 1
            by_class[key].add(r.path)
        print("\n# ownership report")
        for key in (*CLASSES, "unclassified"):
            print(f"{key}: {counts[key]} references in {len(by_class[key])} files")
        marked = [r for r in refs if r.marked]
        print(f"marked lines: {len(marked)}")
        for r in marked:
            print(f"  {r.path}:{r.line} -> {r.cls}")
        print("\n# toolkit-owned files (release-1 conversion work list)")
        for f in sorted(by_class["toolkit"]):
            print(f"  {f}")
    return 1 if problems else 0


def cmd_inventory(args: argparse.Namespace) -> int:
    counts, problems = inventory(REPO)
    for p in problems:
        print(p)
    if args.report:
        print("\n# inventory report")
        for key, n in sorted(counts.items()):
            print(f"{key}: {n}")
    return 1 if problems else 0


def cmd_generators(args: argparse.Namespace) -> int:
    problems = (
        generators(REPO)
        + generated_legacy_references(REPO)
        + review_hidden_outputs(REPO)
    )
    for p in problems:
        print(p)
    if args.report:
        print("\n# generator inventory")
        for name, gen in GENERATORS.items():
            check = gen.check or "(no check mode)"
            print(f"{name}: {len(gen.outputs())} outputs; check: {check}")
    return 1 if problems else 0


def cmd_hand_authored(args: argparse.Namespace) -> int:
    problems = hand_authored_legacy_references(REPO)
    for p in problems:
        print(p)
    if args.report:
        print("\n# legacy-path exemptions")
        for pattern, reason in LEGACY_PATH_EXEMPT.items():
            print(f"{pattern}: {reason}")
    return 1 if problems else 0


# ── links: harness homes ─────────────────────────────────────────────────────

# The authority for where each harness keeps its own configuration, as the
# migration plan's target model lists them. Keys must match
# harness_spec.ALL_NAMES (the test suite asserts it), so a new harness cannot
# slip past this check with no home declared.
HARNESS_HOMES: dict[str, str] = {
    "claude": "~/.claude",
    "copilot": "~/.copilot",
    "opencode": "~/.config/opencode",
    "pi": "~/.pi",
    "agy": "~/.gemini",
    "codex": "~/.codex",
}


def harness_home_violations(links: Sequence[LinkSpec]) -> list[str]:
    """Rows whose destination lies in a harness home they do not serve.

    Judges each configuration row by its own ``dest`` (a directory row's
    children all lie under it), regardless of platform or profile gates.
    Paths compare by component in their literal ``~/...`` form, so
    ``~/.claude-other`` is not under ``~/.claude``.
    """
    homes = {h: PurePosixPath(p).parts for h, p in HARNESS_HOMES.items()}
    problems = []
    for spec in links:
        parts = PurePosixPath(spec.dest).parts
        for harness, home in homes.items():
            if harness != spec.harness and parts[: len(home)] == home:
                problems.append(
                    f"links.toml: {spec.src} -> {spec.dest}: installs into "
                    f'{harness}\'s home without harness = "{harness}"'
                )
    return problems


def links_check(repo: Path) -> list[str]:
    """Run :func:`harness_home_violations` over ``repo``'s links.toml."""
    link_inspect = _agent_script("link_inspect")
    return harness_home_violations(link_inspect.load_links(repo / "links.toml"))


def cmd_links(args: argparse.Namespace) -> int:
    problems = links_check(REPO)
    for p in problems:
        print(p)
    if args.report:
        print("\n# harness homes")
        for harness, home in HARNESS_HOMES.items():
            print(f"{harness}: {home}")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Toolkit-home migration repository checks."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, help_text in (
        ("ownership", "classify every .claude path reference"),
        ("inventory", "check every links.toml entry's declared kind"),
        ("generators", "check the generator inventory and its emitted paths"),
        ("hand-authored", "check files no generator emits for legacy paths"),
        ("links", "check no links.toml row installs into another harness's home"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument(
            "--report", action="store_true", help="print counts and work lists"
        )
    args = parser.parse_args(argv)
    return {
        "ownership": cmd_ownership,
        "inventory": cmd_inventory,
        "generators": cmd_generators,
        "hand-authored": cmd_hand_authored,
        "links": cmd_links,
    }[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
