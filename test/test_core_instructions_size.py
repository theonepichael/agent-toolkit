"""The shared instructions stay inside Codex's instruction budget.

Codex loads at most ``project_doc_max_bytes`` (32 KiB by default) of its
whole instruction chain: the global file this repo installs, plus a personal
overlay composed onto it, plus every project ``AGENTS.md`` on the way to the
working directory. Past the cap it drops instructions, and nothing else
notices. The shared file grew from about 27 KB to 37.6 KB unnoticed, which put
the global file alone past the cap in every repository. This budget makes that
growth a failing test instead.
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CORE = REPO_ROOT / "claude" / "CORE_INSTRUCTIONS.md"

# Codex's default project_doc_max_bytes is 32,768. This leaves about 2.7 KB for
# a personal overlay; a repo's own AGENTS.md needs the cap raised in
# ~/.codex/config.toml (codex/CLAUDE_CODE_PARITY.md).
CORE_BUDGET_BYTES = 30_000


def test_core_instructions_fit_the_codex_budget() -> None:
    size = len(CORE.read_bytes())
    assert size <= CORE_BUDGET_BYTES, (
        f"claude/CORE_INSTRUCTIONS.md is {size} bytes, over its "
        f"{CORE_BUDGET_BYTES}-byte budget: move task-specific mechanics to a "
        "doc the instructions point at (docs/work-tracker-lifecycle.md is the "
        "model) rather than raising the budget"
    )
