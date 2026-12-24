"""The hook scripts must fail closed, not open, under a python3 older than 3.12.

Hooks run bare ``python3``. guard_rails.py and sessionstart_checks.py check
the interpreter version near the top and answer for themselves; that only
works while (a) an old interpreter can still compile the whole file and
(b) nothing that needs a newer Python runs before the check.
"""

import ast
import io
import json
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "agent-scripts"
GUARD = SCRIPTS / "guard_rails.py"
SESSIONSTART = SCRIPTS / "sessionstart_checks.py"
FLOOR_SCRIPTS = [GUARD, SESSIONSTART]
OLD_VERSION = (3, 9, 6, "final", 0)


def _is_version_check(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.If)
        and isinstance(node.test, ast.Compare)
        and ast.unparse(node.test) == "sys.version_info < (3, 12)"
    )


@pytest.mark.parametrize("script", FLOOR_SCRIPTS, ids=lambda p: p.name)
def test_whole_file_compiles_under_python39_grammar(script: Path) -> None:
    # A SyntaxError on an old interpreter exits 1 before the check runs.
    ast.parse(script.read_text(), filename=str(script), feature_version=(3, 9))


@pytest.mark.parametrize("script", FLOOR_SCRIPTS, ids=lambda p: p.name)
def test_version_check_precedes_everything_but_imports(script: Path) -> None:
    body = ast.parse(script.read_text()).body
    checks = [i for i, node in enumerate(body) if _is_version_check(node)]
    assert checks, f"{script.name} has no top-level python3 floor check"
    for node in body[: checks[0]]:
        is_docstring = isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
        assert isinstance(node, (ast.Import, ast.ImportFrom)) or is_docstring, (
            f"{script.name}:{node.lineno} runs before the floor check"
        )


def _run_as_old_python(
    script: Path, argv: list[str], monkeypatch: pytest.MonkeyPatch
) -> tuple[int, str]:
    """Execute ``script`` as __main__ with sys.version_info faked to 3.9."""
    out = io.StringIO()
    monkeypatch.setattr(sys, "version_info", OLD_VERSION)
    monkeypatch.setattr(sys, "argv", [str(script), *argv])
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.syspath_prepend(str(SCRIPTS))
    code = compile(script.read_text(), str(script), "exec")
    with pytest.raises(SystemExit) as exc:
        exec(code, {"__name__": "__main__", "__file__": str(script)})
    return int(exc.value.code or 0), out.getvalue()


def _claude_decision(payload: dict[str, object]) -> object:
    block = payload["hookSpecificOutput"]
    assert isinstance(block, dict)
    return block["permissionDecision"]


DECISION: dict[str, Callable[[dict[str, object]], object]] = {
    "claude": _claude_decision,
    "copilot": lambda p: p["permissionDecision"],
    "agy": lambda p: p["decision"],
    "pi": lambda p: p["decision"],
}
# Copilot honours the exit code only (copilot/CLAUDE_CODE_PARITY.md).
EXPECTED_EXIT = {"claude": 0, "copilot": 2, "agy": 0, "pi": 0}


@pytest.mark.regression(
    "guard-fails-open-under-old-python3",
    "AssertionError: assert 'allow' == 'deny'",
)
@pytest.mark.parametrize("harness", sorted(DECISION))
def test_guard_denies_under_old_python(
    harness: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    exit_code, stdout = _run_as_old_python(GUARD, ["--harness", harness], monkeypatch)

    assert exit_code == EXPECTED_EXIT[harness]
    assert DECISION[harness](json.loads(stdout)) == "deny"
    assert "3.12" in stdout


def test_sessionstart_reports_old_python_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exit_code, stdout = _run_as_old_python(SESSIONSTART, [], monkeypatch)

    assert exit_code == 0
    assert "3.9" in stdout and "3.12" in stdout
