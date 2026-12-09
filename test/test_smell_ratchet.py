#!/usr/bin/env python3
"""Ratchet guard: no new test smells without an allowlist entry.

Enforces the mechanical half of test/AGENTS.md's "A test must be able to
fail": no real sleeps (time.sleep / asyncio.sleep / setTimeout used to
wait), no wall-clock reads (time.time / monotonic / perf_counter), no
assertion against a 40+ character string literal, and no ``patch.dict``
that clears ``os.environ`` without keeping the sandbox ``HOME`` (the
sandbox exists only because ``HOME`` is redirected, so dropping it makes
``Path.home()`` resolve to the real home). Every current hit is
frozen in ``test_smell_allowlist.json`` keyed by relative file path and a
stable fingerprint (normalized matched text, never line numbers); the check
fails on any hit without an entry, and on any entry whose hit no longer
exists, so the list only shrinks as hits are fixed.

It also carries one production-code rule: a git argv literal (a list or tuple
whose first element is the string ``"git"``) under ``agent-scripts/`` outside
``cli_common.py``. ``cli_common.run_git`` is the shared bounded runner the
migrated scripts call, so a *new* place that builds a ``git`` argv needs to be
looked at: it is either a duplicate of the runner or a git call whose budget
nothing enforces. Counting literals (rather than the ``subprocess`` call that
consumes one) is deliberate: it also catches argv built in a variable, a tuple,
or a ``+`` concatenation.

It also carries a second production-code rule: an atomic whole-file publish
(a literal ``os.replace``/``os.rename``, the same through an import alias, or a
``pathlib``-shaped ``Path.replace``/``Path.rename``) under ``agent-scripts/``,
``install.py`` or ``uninstall_state.py``. ``cli_common.atomic_write_bytes`` is
the one shared writer those scripts are supposed to call, so a new hand-rolled
copy needs an allowlist entry and a reason — that is what keeps a
privately-implemented atomic write from reappearing beside the shared one.

The scanner excludes its own file (by exact resolved path) because its
detector pattern strings and short-token assertions are not test subjects, and
excludes ``agent-scripts/cli_common.py`` because that file *is* the atomic
writer's (and the bounded git runner's) home.
The allowlist is ``.json``, which none of the scan globs selects.
"""

from __future__ import annotations

import ast
import json
import re
import sys
import tokenize
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ALLOWLIST_PATH = REPO_ROOT / "test" / "test_smell_allowlist.json"
_SELF = Path(__file__).resolve()

# (glob, language) scan surface, relative to REPO_ROOT.
_SCAN_TARGETS = (
    ("test/*.py", "python"),
    ("pi/test/*.ts", "typescript"),
    ("opencode/test/*.ts", "typescript"),
)

# Production scripts: only the production rules apply (a script legitimately
# calls time.monotonic or asserts a long message; those rules are for tests).
_GIT_SCAN_TARGETS = ("agent-scripts/*.py",)
_GIT_SURFACE_PREFIX = "agent-scripts/"
# The runner itself owns the one legitimate `["git", ...]`. Resolved against
# REPO_ROOT at call time, so a test can point the discovery at a tmp tree.
_GIT_RUNNER_REL = "agent-scripts/cli_common.py"

# The atomic-write rule: every atomic whole-file publish in the shipped
# scripts goes through cli_common's writer. install.py and its installer
# sibling uninstall_state.py are scanned too — they are not under
# agent-scripts/, but they are the same "shipped scripts" surface.
_ATOMIC_WRITE_SCAN_TARGETS = (
    "agent-scripts/*.py",
    "install.py",
    "uninstall_state.py",
)
_ATOMIC_WRITE_ROOT_FILES = ("install.py", "uninstall_state.py")
# cli_common.py is the writer's home and is excluded from discovery entirely
# (see _GIT_RUNNER_REL); that exclusion covers this rule too.
_ATOMIC_WRITE_FUNCS = ("replace", "rename")

_SLEEP_MODULES = {"time", "asyncio"}
_CLOCK_ATTRS = {"time", "monotonic", "perf_counter"}
_CLOCK_BARE = {"monotonic", "perf_counter"}

# unittest assertion methods grouped by which operands are "asserted text"
# (so diagnostic `msg` args and callable inputs are not misread as hits).
_VALUE_COMPARE_METHODS = {
    "assertEqual",
    "assertNotEqual",
    "assertIs",
    "assertIsNot",
    "assertIsInstance",
    "assertNotIsInstance",
    "assertCountEqual",
    "assertLess",
    "assertLessEqual",
    "assertGreater",
    "assertGreaterEqual",
    "assertAlmostEqual",
    "assertNotAlmostEqual",
    "assertRegex",
    "assertNotRegex",
    "assertSequenceEqual",
    "assertListEqual",
    "assertTupleEqual",
    "assertSetEqual",
    "assertDictEqual",
    "assertMultiLineEqual",
    "assertIn",
    "assertNotIn",
}
_CONDITION_METHODS = {"assertTrue", "assertFalse"}
# Single-value assertions (obj, msg=None): scanning both args would read the
# diagnostic message as asserted text.
_SINGLE_VALUE_METHODS = {"assertIsNone", "assertIsNotNone"}
_REGEX_RAISE_METHODS = {"assertRaisesRegex", "assertWarnsRegex"}

# String-predicate methods whose literal argument is asserted text, e.g.
# ``assertTrue(x.startswith("..."))``. Distinct from input-producing calls
# like ``self.cli(...)``, which are deliberately not descended into.
_PREDICATE_METHODS = {
    "startswith",
    "endswith",
    "find",
    "rfind",
    "index",
    "rindex",
    "count",
    "match",
    "fullmatch",
    "search",
}

_JEST_MATCHERS = (
    "toContain",
    "toContainEqual",
    "toEqual",
    "toBe",
    "toStrictEqual",
    "toMatch",
    "toThrow",
    "toThrowError",
    "toMatchObject",
    "toHaveBeenCalledWith",
    "toHaveBeenCalled",
)
_NODE_ASSERT_MATCHERS = (
    "equal",
    "strictEqual",
    "deepEqual",
    "notEqual",
    "notStrictEqual",
    "notDeepEqual",
    "match",
    "doesNotMatch",
)
_TS_SLEEP_RE = re.compile(r"\bsetTimeout\b")
# A Jest/Vitest matcher (``.toX(``) or a node:assert comparison
# (``assert.equal(`` etc.) followed -- possibly across lines -- by a 40+
# character string literal in any of the three JS quote styles. The literal
# must come after the matcher's opening paren, so an input string passed to a
# nested call is not flagged. ``.`` matches embedded quotes of a different
# style (e.g. an apostrophe inside a double-quoted string); the backreference
# requires the same quote to terminate. The content is in group ``lit``.
_TS_PROSE_RE = re.compile(
    r"(?:\.(?P<jest>"
    + "|".join(_JEST_MATCHERS)
    + r")|assert\.(?P<node>"
    + "|".join(_NODE_ASSERT_MATCHERS)
    + r"))\s*\([^)]*?(?P<q>['\"`])(?P<lit>.{40,}?)(?P=q)",
)

_WS_RE = re.compile(r"\s+")


def _normalize(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _literal_text(node: ast.AST) -> str | None:
    """The full literal text of a string-literal expression, else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value
            for part in node.values
            if isinstance(part, ast.Constant) and isinstance(part.value, str)
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _literal_text(node.left)
        right = _literal_text(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _is_predicate_call(node: ast.Call) -> bool:
    func = node.func
    return isinstance(func, ast.Attribute) and func.attr in _PREDICATE_METHODS


def _assertion_literals(expr: ast.AST) -> list[str]:
    """Normalized 40+ char string literals asserted against within ``expr``."""
    found: list[str] = []

    def visit(node: ast.AST) -> None:
        text = _literal_text(node)
        if text is not None:
            if len(text) >= 40:
                found.append(_normalize(text))
            return
        if isinstance(node, ast.Compare):
            visit(node.left)
            for comp in node.comparators:
                visit(comp)
            return
        if isinstance(node, ast.BoolOp):
            for value in node.values:
                visit(value)
            return
        if isinstance(node, ast.UnaryOp):
            visit(node.operand)
            return
        if isinstance(node, ast.Call) and _is_predicate_call(node):
            for arg in node.args:
                visit(arg)
            for kw in node.keywords:
                visit(kw.value)
            return
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            for elt in node.elts:
                visit(elt)
            return
        if isinstance(node, ast.Dict):
            for key in node.keys:
                if key is not None:
                    visit(key)
            for value in node.values:
                visit(value)
            return
        # Anything else (Name, Attribute, Subscript, a non-predicate Call,
        # etc.) is not descended into: a long string there is test input.

    visit(expr)
    return found


def _home_clearing_fingerprint(node: ast.Call) -> str | None:
    """Fingerprint for a ``patch.dict`` that clears HOME out of ``os.environ``.

    The sandbox redirects ``os.environ["HOME"]``; ``clear=True`` removes that
    key, after which ``Path.home()``/``expanduser("~")`` resolve to the real
    home. Two rules: a cleared environ whose mapping never binds ``HOME``
    (``home-missing``), and one that binds it *before* a ``**`` unpacking that
    can override it (``home-overridable``). A mapping that is not a literal is
    not judged — no such call exists here, and guessing at it is worse than
    leaving it to review.
    """
    func = node.func
    if not isinstance(func, ast.Attribute) or func.attr != "dict":
        return None
    receiver = func.value
    is_patch = (isinstance(receiver, ast.Name) and receiver.id == "patch") or (
        isinstance(receiver, ast.Attribute) and receiver.attr == "patch"
    )
    if not is_patch or not node.args:
        return None
    target = node.args[0]
    # Exactly os.environ, a bare `environ` import, or the dotted-string form
    # `patch.dict("os.environ", ...)`; `fake.environ` is some fixture
    # dictionary, not the process environment.
    is_environ = (
        (isinstance(target, ast.Name) and target.id == "environ")
        or (
            isinstance(target, ast.Attribute)
            and target.attr == "environ"
            and isinstance(target.value, ast.Name)
            and target.value.id == "os"
        )
        or (isinstance(target, ast.Constant) and target.value == "os.environ")
    )
    if not is_environ:
        return None
    clear = next(
        (keyword.value for keyword in node.keywords if keyword.arg == "clear"), None
    )
    if clear is None and len(node.args) > 2:
        clear = node.args[2]
    if not (isinstance(clear, ast.Constant) and clear.value is True):
        return None
    if any(keyword.arg == "HOME" for keyword in node.keywords):
        return None
    call = _normalize(ast.unparse(node))
    if any(keyword.arg is None for keyword in node.keywords):
        # kwargs are applied after `values`, so a `**extra` could overwrite
        # the HOME the mapping binds.
        return f"home-overridable: {call}"
    values = node.args[1] if len(node.args) > 1 else None
    if values is None:
        values = next(
            (keyword.value for keyword in node.keywords if keyword.arg == "values"),
            None,
        )
    if not isinstance(values, ast.Dict):
        # patch.dict(os.environ, clear=True): values defaults to (), so the
        # environment is cleared and nothing puts HOME back.
        return f"home-missing: {call}" if values is None else None
    home = [
        position
        for position, key in enumerate(values.keys)
        if isinstance(key, ast.Constant) and key.value == "HOME"
    ]
    if not home:
        return f"home-missing: {call}"
    if any(key is None for key in values.keys[home[-1] + 1 :]):
        return f"home-overridable: {call}"
    return None


def _sleep_fingerprint(node: ast.Call) -> str | None:
    func = node.func
    if (
        isinstance(func, ast.Attribute)
        and func.attr == "sleep"
        and isinstance(func.value, ast.Name)
        and func.value.id in _SLEEP_MODULES
    ):
        return f"{func.value.id}.sleep"
    return None


def _clock_fingerprint(node: ast.Call) -> str | None:
    func = node.func
    if (
        isinstance(func, ast.Attribute)
        and func.attr in _CLOCK_ATTRS
        and isinstance(func.value, ast.Name)
        and func.value.id == "time"
    ):
        return f"time.{func.attr}"
    if isinstance(func, ast.Name) and func.id in _CLOCK_BARE:
        return func.id
    return None


def _starts_with_git(node: ast.List | ast.Tuple) -> bool:
    """Whether a literal's first element is the string ``git``."""
    if not node.elts:
        return False
    first = node.elts[0]
    return isinstance(first, ast.Constant) and first.value == "git"


def _git_argv_fingerprint(node: ast.List | ast.Tuple) -> str:
    """``git-call: git -C … rev-parse --show-toplevel`` — literals kept, the
    rest elided, so a moved line keeps its fingerprint and the entry says what
    the command is."""
    parts = [
        element.value
        if isinstance(element, ast.Constant) and isinstance(element.value, str)
        else "…"
        for element in node.elts
    ]
    return f"git-call: {' '.join(parts)}"


def scan_git_file(path: Path) -> Counter[str]:
    """Return a Counter of git-argv fingerprints for one shipped script."""
    hits: Counter[str] = Counter()
    # tokenize.open, not read_text("utf-8"): a BOM or a PEP 263 coding line is
    # legal in a Python source file, and reading either as plain utf-8 would
    # exempt the file from this rule — the one thing it must not do.
    try:
        with tokenize.open(path) as handle:
            tree = ast.parse(handle.read(), filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError, LookupError):
        return hits
    for node in ast.walk(tree):
        if isinstance(node, ast.List | ast.Tuple) and _starts_with_git(node):
            hits[_git_argv_fingerprint(node)] += 1
    return hits


def _enclosing_qualname(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    """The dotted chain of enclosing function names (``<module>`` at top)."""
    names: list[str] = []
    current = node
    while current in parents:
        current = parents[current]
        if isinstance(current, ast.FunctionDef | ast.AsyncFunctionDef):
            names.append(current.name)
    return ".".join(reversed(names)) or "<module>"


def _atomic_write_fingerprint(node: ast.Call) -> str | None:
    """Classify one call as an atomic-publish shape, or ``None``.

    Recognized: a literal ``os.replace``/``os.rename`` call, and a
    ``pathlib``-shaped ``.replace``/``.rename`` — exactly one positional
    argument or a ``target=`` keyword, which is what distinguishes it from
    ``str.replace(old, new)`` and ``datetime.replace(year=...)``. A call
    reached through a rebound name or an import alias (``from os import
    replace``, ``import os as o``) is not recognized; the rule's claim is
    exactly the shapes above.
    """
    func = node.func
    if not (isinstance(func, ast.Attribute) and func.attr in _ATOMIC_WRITE_FUNCS):
        return None
    if isinstance(func.value, ast.Name) and func.value.id == "os":
        return f"os.{func.attr}"
    path_shaped = len(node.args) == 1 or any(
        kw.arg == "target" for kw in node.keywords
    )
    return f"Path.{func.attr}" if path_shaped else None


def scan_atomic_write_file(path: Path) -> Counter[str]:
    """Count atomic-write fingerprints for one shipped script.

    One fingerprint per call: ``os.replace in <qualname>``,
    ``Path.rename in <qualname>``, and so on, where ``<qualname>`` is the
    enclosing function chain. Counting per enclosing function (rather than per
    file) means a *second* call added inside an allowlisted function still
    changes the count and is reported.
    """
    hits: Counter[str] = Counter()
    # tokenize.open, not read_text: a BOM or PEP 263 coding line is legal and
    # would otherwise silently exempt the whole file from the rule.
    try:
        with tokenize.open(path) as handle:
            tree = ast.parse(handle.read(), filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError, LookupError):
        return hits
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        shape = _atomic_write_fingerprint(node)
        if shape is not None:
            hits[f"{shape} in {_enclosing_qualname(node, parents)}"] += 1
    return hits


def scan_python_file(path: Path) -> Counter[str]:
    """Return a Counter of smell fingerprints for one Python test file."""
    hits: Counter[str] = Counter()
    # tokenize.open for the same reason as scan_git_file: a BOM or coding line
    # must not turn a scanned file into a silent zero-hit skip.
    try:
        with tokenize.open(path) as handle:
            tree = ast.parse(handle.read(), filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError, LookupError):
        return hits
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            home = _home_clearing_fingerprint(node)
            if home is not None:
                hits[home] += 1
            sleep = _sleep_fingerprint(node)
            if sleep is not None:
                hits[sleep] += 1
            clock = _clock_fingerprint(node)
            if clock is not None:
                hits[clock] += 1
            func = node.func
            name = (
                func.attr
                if isinstance(func, ast.Attribute)
                else (func.id if isinstance(func, ast.Name) else None)
            )
            if name in _VALUE_COMPARE_METHODS:
                operands = node.args[:2]
            elif name in _CONDITION_METHODS or name in _SINGLE_VALUE_METHODS:
                operands = node.args[:1]
            elif name in _REGEX_RAISE_METHODS:
                operands = node.args[1:2]
            else:
                operands = ()
            for operand in operands:
                for literal in _assertion_literals(operand):
                    hits[literal] += 1
        elif isinstance(node, ast.Assert):
            for literal in _assertion_literals(node.test):
                hits[literal] += 1
    return hits


def _strip_ts_comments(text: str) -> str:
    """Remove ``//`` and ``/* */`` comments, leaving string contents intact."""
    out: list[str] = []
    i = 0
    n = len(text)
    quote: str | None = None
    while i < n:
        ch = text[i]
        if quote is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        out.append(ch)
        i += 1
    return "".join(out)


def scan_typescript_file(path: Path) -> Counter[str]:
    """Return a Counter of smell fingerprints for one TypeScript test file."""
    hits: Counter[str] = Counter()
    try:
        text = _strip_ts_comments(path.read_text(encoding="utf-8"))
    except OSError:
        return hits
    n_sleep = len(_TS_SLEEP_RE.findall(text))
    if n_sleep:
        hits["setTimeout"] += n_sleep
    for match in _TS_PROSE_RE.finditer(text):
        hits[_normalize(match.group("lit"))] += 1
    return hits


def collect_targets() -> dict[str, Path]:
    """Map relative path -> Path for every scanned file (self and runner out)."""
    targets: dict[str, Path] = {}
    excluded = {_SELF, (REPO_ROOT / _GIT_RUNNER_REL).resolve()}
    patterns = [pattern for pattern, _lang in _SCAN_TARGETS]
    patterns.extend(_GIT_SCAN_TARGETS)
    patterns.extend(_ATOMIC_WRITE_SCAN_TARGETS)
    for pattern in patterns:
        for path in sorted(REPO_ROOT.glob(pattern)):
            if path.resolve() in excluded:
                continue
            targets[path.relative_to(REPO_ROOT).as_posix()] = path
    return targets


def scan_surface(targets: dict[str, Path] | None = None) -> dict[str, Counter[str]]:
    """Scan the real surface (or an explicit target map) into rel path -> hits."""
    if targets is None:
        targets = collect_targets()
    result: dict[str, Counter[str]] = {}
    for rel, path in sorted(targets.items()):
        if rel.startswith(_GIT_SURFACE_PREFIX):
            result[rel] = scan_git_file(path)
            result[rel] += scan_atomic_write_file(path)
        elif rel in _ATOMIC_WRITE_ROOT_FILES:
            result[rel] = scan_atomic_write_file(path)
        elif rel.endswith(".ts"):
            result[rel] = scan_typescript_file(path)
        else:
            result[rel] = scan_python_file(path)
    return result


def validate_allowlist(data: dict[str, list[dict[str, str]]]) -> list[str]:
    """Return a list of problems; empty means the allowlist is well-formed."""
    problems: list[str] = []
    for rel, entries in data.items():
        if not isinstance(entries, list):
            problems.append(f"{rel}: expected a list of entries")
            continue
        for entry in entries:
            fp = entry.get("fingerprint") if isinstance(entry, dict) else None
            reason = entry.get("reason") if isinstance(entry, dict) else None
            if not isinstance(fp, str) or not fp:
                problems.append(f"{rel}: entry with a missing/blank fingerprint")
            if not isinstance(reason, str) or not reason.strip():
                problems.append(f"{rel}: entry {fp!r} has a blank reason")
    return problems


def load_allowlist(path: Path = ALLOWLIST_PATH) -> dict[str, list[dict[str, str]]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    problems = validate_allowlist(data)
    if problems:
        raise ValueError("invalid allowlist:\n" + "\n".join(problems))
    return data


def diff(
    hits_by_file: dict[str, Counter[str]],
    allowlist: dict[str, list[dict[str, str]]],
) -> tuple[list[str], list[str]]:
    """Return (unlisted, stale) human-readable report lines."""
    unlisted: list[str] = []
    stale: list[str] = []
    for rel in sorted(set(hits_by_file) | set(allowlist)):
        hit_counts = Counter(hits_by_file.get(rel, Counter()))
        entry_counts = Counter(entry["fingerprint"] for entry in allowlist.get(rel, []))
        for fp, n in sorted((hit_counts - entry_counts).items()):
            unlisted.append(f"{rel}: {n}x {fp!r} not in the allowlist")
        for fp, n in sorted((entry_counts - hit_counts).items()):
            stale.append(f"{rel}: {n}x {fp!r} entry has no matching hit")
    return unlisted, stale


# --- tests ---

import pytest  # noqa: E402


def test_python_smells_are_detected() -> None:
    fixtures = REPO_ROOT / "test" / "fixtures" / "test_smell_ratchet"
    sleep_hits = scan_python_file(fixtures / "sleep_fixture.py")
    clock_hits = scan_python_file(fixtures / "wallclock_fixture.py")
    prose_hits = scan_python_file(fixtures / "longliteral_fixture.py")
    assert sleep_hits["time.sleep"] >= 1
    assert clock_hits["time.monotonic"] >= 1
    assert len(prose_hits) >= 5
    assert any(len(fp) >= 40 for fp in prose_hits)


def test_typescript_smells_are_detected() -> None:
    fixtures = REPO_ROOT / "test" / "fixtures" / "test_smell_ratchet"
    sleep_hits = scan_typescript_file(fixtures / "ts_sleep_fixture.ts")
    prose_hits = scan_typescript_file(fixtures / "ts_prose_fixture.ts")
    assert sleep_hits["setTimeout"] >= 1
    assert len(prose_hits) >= 1
    assert any(len(fp) >= 40 for fp in prose_hits)


def test_clean_fixture_has_no_hits() -> None:
    fixtures = REPO_ROOT / "test" / "fixtures" / "test_smell_ratchet"
    assert not scan_python_file(fixtures / "clean_fixture.py")


def test_home_clearing_is_detected() -> None:
    fixtures = REPO_ROOT / "test" / "fixtures" / "test_smell_ratchet"
    hits = scan_python_file(fixtures / "home_clearing_fixture.py")
    assert sorted(fp.split(":")[0] for fp in hits) == [
        "home-missing",
        "home-missing",
        "home-overridable",
    ]
    assert all(count == 1 for count in hits.values())


def test_home_clearing_clean_fixture_has_no_hits() -> None:
    fixtures = REPO_ROOT / "test" / "fixtures" / "test_smell_ratchet"
    assert not scan_python_file(fixtures / "home_clean_fixture.py")
    # Positive control: the same detector does fire on its offender.
    assert scan_python_file(fixtures / "home_clearing_fixture.py")


def test_planted_home_clearing_offender_reports_as_unlisted(tmp_path: Path) -> None:
    planted = tmp_path / "test_planted_home.py"
    planted.write_text(
        "import os\n\nfrom unittest.mock import patch\n\n\n"
        "def _probe() -> None:\n    patch.dict(os.environ, {}, clear=True)\n",
        encoding="utf-8",
    )
    hits = scan_surface({"test/test_planted_home.py": planted})
    unlisted, stale = diff(hits, {})
    assert len(unlisted) == 1
    assert "home-missing" in unlisted[0]
    assert not stale


def test_fixture_dictionary_named_environ_is_not_the_process_environ(
    tmp_path: Path,
) -> None:
    planted = tmp_path / "test_fake_environ.py"
    planted.write_text(
        "from unittest.mock import patch\n\n\n"
        "def _probe(fake: object) -> None:\n"
        "    patch.dict(fake.environ, {}, clear=True)\n",
        encoding="utf-8",
    )
    assert not scan_python_file(planted)
    # Positive control: the real os.environ target is still reported.
    planted.write_text(
        "import os\n\nfrom unittest.mock import patch\n\n\n"
        "def _probe() -> None:\n"
        "    patch.dict(os.environ, {}, clear=True)\n",
        encoding="utf-8",
    )
    assert scan_python_file(planted)


def test_forty_char_boundary(tmp_path: Path) -> None:
    under = "x" * 39
    over = "y" * 40
    path = tmp_path / "boundary.py"
    path.write_text(
        f'def _probe(out):\n    assert out == "{under}"\n    assert out == "{over}"\n',
        encoding="utf-8",
    )
    hits = scan_python_file(path)
    assert under not in hits
    assert over in hits
    assert hits[over] == 1


def test_ts_literal_with_embedded_other_quote_is_detected(tmp_path: Path) -> None:
    # Regression: an apostrophe inside a double-quoted matcher literal used to
    # stop the match and skip the whole assertion.
    literal = "this sentence isn't short and is comfortably over forty characters"
    assert len(literal) >= 40
    path = tmp_path / "apostrophe.ts"
    path.write_text(
        f'expect(out).toContain("{literal}");\n',
        encoding="utf-8",
    )
    hits = scan_typescript_file(path)
    assert _normalize(literal) in hits


def test_assert_is_none_msg_is_not_scanned(tmp_path: Path) -> None:
    # Regression: assertIsNone(value, msg) scans only the value, not the
    # diagnostic message.
    path = tmp_path / "msg.py"
    path.write_text(
        "def _probe(value):\n"
        '    assertIsNone(value, "this diagnostic message is over forty characters long")\n',
        encoding="utf-8",
    )
    assert not scan_python_file(path)


def test_ts_multiline_prose_is_detected(tmp_path: Path) -> None:
    # Regression: a matcher and its literal may sit on separate lines.
    literal = "candidate meta-a (selected earlier this wave)"
    assert len(literal) >= 40
    path = tmp_path / "multiline.ts"
    path.write_text(
        f'expect(res.reason).toContain(\n    "{literal}",\n);\n',
        encoding="utf-8",
    )
    assert _normalize(literal) in scan_typescript_file(path)


def test_ts_node_assert_prose_is_detected(tmp_path: Path) -> None:
    # Regression: opencode tests use node:assert rather than Jest matchers.
    literal = "this sentence is comfortably over forty characters long"
    path = tmp_path / "node-assert.ts"
    path.write_text(
        f'assert.equal(out, "{literal}");\n',
        encoding="utf-8",
    )
    assert _normalize(literal) in scan_typescript_file(path)


def test_ts_comment_is_not_a_sleep(tmp_path: Path) -> None:
    # Regression: a setTimeout mention in a comment is not a real sleep.
    path = tmp_path / "comment.ts"
    path.write_text(
        "// setTimeout is deliberately replaced by a fake clock\n",
        encoding="utf-8",
    )
    assert not scan_typescript_file(path)


def test_ts_nested_call_input_is_not_prose(tmp_path: Path) -> None:
    # Regression: a long string passed to a nested call before the matcher is
    # test input, not asserted prose.
    path = tmp_path / "input.ts"
    path.write_text(
        'expect(run("this sentence is comfortably over forty characters long")).toBe(0);\n',
        encoding="utf-8",
    )
    assert not scan_typescript_file(path)


def test_python_container_literal_is_detected(tmp_path: Path) -> None:
    # Regression: a 40+ char literal inside a list/tuple/set/dict comparison.
    literal = "this sentence is comfortably over forty characters long"
    path = tmp_path / "container.py"
    path.write_text(
        f'def _probe(out):\n    assert out == ["{literal}"]\n',
        encoding="utf-8",
    )
    assert _normalize(literal) in scan_python_file(path)


def test_unlisted_hit_is_reported() -> None:
    hits = {"test/a.py": Counter({"time.sleep": 1})}
    allowlist: dict[str, list[dict[str, str]]] = {}
    unlisted, stale = diff(hits, allowlist)
    assert any("time.sleep" in line for line in unlisted)
    assert not stale


def test_stale_entry_is_reported() -> None:
    hits: dict[str, Counter[str]] = {}
    allowlist = {"test/a.py": [{"fingerprint": "time.sleep", "reason": "gone"}]}
    unlisted, stale = diff(hits, allowlist)
    assert not unlisted
    assert any("time.sleep" in line for line in stale)


def test_multiset_duplicates_in_both_directions() -> None:
    two_hits_one_entry = diff(
        {"test/a.py": Counter({"time.sleep": 2})},
        {"test/a.py": [{"fingerprint": "time.sleep", "reason": "one"}]},
    )
    assert len(two_hits_one_entry[0]) == 1  # one unlisted
    assert not two_hits_one_entry[1]

    one_hit_two_entries = diff(
        {"test/a.py": Counter({"time.sleep": 1})},
        {
            "test/a.py": [
                {"fingerprint": "time.sleep", "reason": "one"},
                {"fingerprint": "time.sleep", "reason": "two"},
            ]
        },
    )
    assert not one_hit_two_entries[0]
    assert len(one_hit_two_entries[1]) == 1  # one stale


def test_blank_reason_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "allowlist.json"
    path.write_text(
        json.dumps({"test/a.py": [{"fingerprint": "time.sleep", "reason": "  "}]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="blank reason"):
        load_allowlist(path)


def _plant(rel: str, body: str, root: Path) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def test_git_argv_literals_are_detected_in_every_shape(
    tmp_path: Path,
) -> None:
    planted = _plant(
        "agent-scripts/planted.py",
        "def a(repo):\n"
        '    return subprocess.run(["git", "-C", repo, "status"])\n'
        "\n"
        "def b(cmd):\n"
        '    return subprocess.run(("git", "rev-parse", "HEAD"))\n'
        "\n"
        "def c():\n"
        '    return ["git", "-C", "/x"] + more\n'
        "\n"
        "def d():\n"
        '    return ["rev-parse", "HEAD"]\n',
        tmp_path,
    )
    hits = scan_git_file(planted)
    # The negative control: a non-git argv is not a hit.
    assert "git-call: rev-parse HEAD" not in hits
    assert hits["git-call: git -C … status"] == 1
    assert hits["git-call: git rev-parse HEAD"] == 1
    assert hits["git-call: git -C /x"] == 1

    # A byte-order mark is legal in a Python file: it must not read as a
    # SyntaxError skip and exempt the whole file from the rule.
    bom = _plant(
        "agent-scripts/bom.py", '\ufeffcmd = ["git", "status"]\n', tmp_path
    )
    assert scan_git_file(bom)["git-call: git status"] == 1

    # A PEP 263 coding line is legal too: reading it as utf-8 would raise, and
    # a scanner that swallowed the error would skip the file's literals.
    latin = tmp_path / "agent-scripts" / "latin.py"
    latin.write_bytes(
        b"# -*- coding: latin-1 -*-\n# caf\xe9\ncmd = [\"git\", \"status\"]\n"
    )
    assert scan_git_file(latin)["git-call: git status"] == 1


def test_planted_git_argv_outside_the_runner_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new git spawn under agent-scripts/ must be unlisted, not silent.

    The offender goes through discovery and the allowlist diff, so this also
    checks that the new rule is wired into both — a detector nothing calls
    would pass a scan-only test.
    """
    _plant(
        "agent-scripts/planted.py",
        "import subprocess\n"
        "\n"
        "\n"
        "def spawn(repo):\n"
        "    return subprocess.run(\n"
        '        ["git", "-C", repo, "status", "--porcelain"], capture_output=True\n'
        "    )\n",
        tmp_path,
    )
    # The runner itself is the one allowed place, and must stay excluded.
    _plant(
        "agent-scripts/cli_common.py",
        "import subprocess\n"
        "\n"
        "\n"
        "def run_git(args, *, cwd=None):\n"
        '    return subprocess.run(["git", *args], cwd=cwd)\n',
        tmp_path,
    )
    monkeypatch.setattr(sys.modules[__name__], "REPO_ROOT", tmp_path)

    targets = collect_targets()
    assert "agent-scripts/planted.py" in targets
    assert "agent-scripts/cli_common.py" not in targets

    hits = scan_surface(targets)
    unlisted, stale = diff(hits, {})
    assert any(
        "agent-scripts/planted.py" in line and "git-call: git -C … status" in line
        for line in unlisted
    ), unlisted
    assert not stale


def test_atomic_write_shapes_are_detected_in_every_form(tmp_path: Path) -> None:
    planted = _plant(
        "agent-scripts/planted.py",
        "import os\n"
        "from pathlib import Path\n"
        "\n"
        "\n"
        "def literal(tmp, dest):\n"
        "    os.replace(tmp, dest)\n"
        "\n"
        "\n"
        "def literal_rename(tmp, dest):\n"
        "    os.rename(tmp, dest)\n"
        "\n"
        "\n"
        "def path_method(tmp, dest):\n"
        "    tmp.replace(dest)\n"
        "\n"
        "\n"
        "def path_rename(tmp, dest):\n"
        "    Path(tmp).rename(target=dest)\n"
        "\n"
        "\n"
        "class Writer:\n"
        "    def save(self, path, text):\n"
        "        os.replace(path, path)\n"
        "\n"
        "\n"
        "if True:\n"
        "    def nested_in_if(tmp, dest):\n"
        "        os.replace(tmp, dest)\n"
        "\n"
        "\n"
        "def kw_default(*, out=os.replace('a', 'b')):\n"
        "    return out\n"
        "\n"
        "\n"
        "def not_a_hit(value, other, os_module, alias_fn):\n"
        "    label = 'abc'.replace('a', 'b')\n"
        "    when = value.replace(year=2020)\n"
        "    dest = other.with_name('x').replace('-', '_')\n"
        "    os_module.replace('a', 'b')\n"
        "    alias_fn(tmp=None, dest=None)\n"
        "    return label, when, dest\n",
        tmp_path,
    )
    hits = scan_atomic_write_file(planted)
    assert hits["os.replace in literal"] == 1
    assert hits["os.rename in literal_rename"] == 1
    assert hits["Path.replace in path_method"] == 1
    assert hits["Path.rename in path_rename"] == 1
    assert hits["os.replace in nested_in_if"] == 1
    assert hits["os.replace in kw_default"] == 1
    # Methods fingerprint by their own name (the spec's function-only chain).
    assert hits["os.replace in save"] == 1
    # The negative controls: str.replace / datetime.replace / a non-`os`
    # object's one-arg `.replace` / an aliased publish are not hits.
    assert sum(hits.values()) == 7, hits

    # A byte-order mark is legal in a Python file: it must not read as a
    # SyntaxError skip and exempt the whole file from the rule.
    bom = _plant(
        "agent-scripts/bom.py", '\ufeffimport os\nos.replace(1, 2)\n', tmp_path
    )
    assert scan_atomic_write_file(bom)["os.replace in <module>"] == 1


def test_planted_atomic_write_outside_the_writer_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new hand-rolled atomic publish must be unlisted, not silent.

    The offender goes through discovery and the allowlist diff, so this also
    checks that the new rule is wired into both — a detector nothing calls
    would pass a scan-only test.
    """
    _plant(
        "agent-scripts/planted.py",
        "import os\n"
        "from pathlib import Path\n"
        "\n"
        "\n"
        "def save(tmp, dest, other):\n"
        "    os.replace(tmp, dest)\n"
        "    os.replace(other, dest)\n"
        "\n"
        "\n"
        "def literal_rename(tmp, dest):\n"
        "    os.rename(tmp, dest)\n"
        "\n"
        "\n"
        "def path_method(tmp, dest):\n"
        "    tmp.replace(dest)\n"
        "\n"
        "\n"
        "def path_rename(tmp, dest):\n"
        "    Path(tmp).rename(dest)\n",
        tmp_path,
    )
    # A root-level installer sibling and install.py itself are scanned too.
    _plant(
        "install.py",
        "import os\n"
        "\n"
        "\n"
        "def publish(tmp, dest):\n"
        "    os.replace(tmp, dest)\n",
        tmp_path,
    )
    _plant(
        "uninstall_state.py",
        "from pathlib import Path\n"
        "\n"
        "\n"
        "def publish(tmp, dest):\n"
        "    Path(tmp).replace(dest)\n",
        tmp_path,
    )
    # The shared writer's home must stay excluded from discovery.
    _plant(
        "agent-scripts/cli_common.py",
        "import os\n"
        "\n"
        "\n"
        "def atomic_write_bytes(path, data):\n"
        "    os.replace(path, data)\n",
        tmp_path,
    )
    monkeypatch.setattr(sys.modules[__name__], "REPO_ROOT", tmp_path)

    targets = collect_targets()
    assert "agent-scripts/planted.py" in targets
    assert "install.py" in targets
    assert "uninstall_state.py" in targets
    assert "agent-scripts/cli_common.py" not in targets

    hits = scan_surface(targets)
    unlisted, stale = diff(hits, {})
    for shape in (
        "os.rename in literal_rename",
        "Path.replace in path_method",
        "Path.rename in path_rename",
    ):
        assert any(
            "agent-scripts/planted.py" in line and repr(shape) in line
            for line in unlisted
        ), (shape, unlisted)
    # Two calls in one function are two hits, reported as such.
    assert any(
        "agent-scripts/planted.py" in line and "2x 'os.replace in save'" in line
        for line in unlisted
    ), unlisted
    assert any("install.py" in line and "'os.replace in publish'" in line
               for line in unlisted), unlisted
    assert any(
        "uninstall_state.py" in line and "'Path.replace in publish'" in line
        for line in unlisted
    ), unlisted
    assert not stale

    # One allowlist entry for save's fingerprint still leaves its second call
    # unlisted: a new copy cannot inherit an existing exemption.
    one_entry = {
        "agent-scripts/planted.py": [
            {"fingerprint": "os.replace in save", "reason": "test fixture"}
        ]
    }
    partially_allowed, _stale = diff(hits, one_entry)
    assert any(
        "agent-scripts/planted.py" in line
        and "1x 'os.replace in save'" in line
        for line in partially_allowed
    ), partially_allowed


@pytest.mark.regression(
    "test-clears-sandbox-home",
    "test/test_adversarial_review.py: 4x 'home-missing: "
    "patch.dict(os.environ, {}, clear=True)' not in the allowlist\n"
    'test/test_adversarial_review.py: 1x "home-overridable: '
    "patch.dict(os.environ, {'HOME': os.environ['HOME'], **argv_env}, "
    'clear=True)" not in the allowlist\n'
    "test/test_work_tracker.py: 1x 'home-missing: "
    "patch.dict(os.environ, {}, clear=True)' not in the allowlist\n"
    "test/test_herdr_queue_runner.py: 1x 'home-missing: "
    "mock.patch.dict(os.environ, {}, clear=True)' not in the allowlist",
)
def test_real_tree_matches_allowlist() -> None:
    targets = collect_targets()
    # Positive control: discovery must find the surface — an empty scan
    # against an empty allowlist is not agreement. Detector coverage is the
    # fixture tests' job (above), so completing the allowlist workdown to
    # zero hits does not break this test.
    assert len(targets) > 50, "scan discovered no files"
    hits = scan_surface(targets)
    allowlist = load_allowlist()
    unlisted, stale = diff(hits, allowlist)
    assert not unlisted, "unlisted test smells:\n" + "\n".join(unlisted)
    assert not stale, "stale allowlist entries:\n" + "\n".join(stale)
