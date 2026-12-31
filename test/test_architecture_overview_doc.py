from pathlib import Path
import re

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_readme_harness_tiers_not_stale():
    readme = (REPO_ROOT / "README.md").read_text()
    # Ensure no best-effort label attached to Codex CLI or Copilot/AGY in harness tiers
    assert "Codex CLI (OpenAI) — best-effort tier" not in readme
    assert "best-effort tier, like Copilot/AGY" not in readme
    assert "docs/architecture/overview.md" in readme
    assert any("unknown key" in line and "refused" in line for line in readme.splitlines())


def test_readme_explains_repo_dirs_are_shared_source():
    readme = (REPO_ROOT / "README.md").read_text()
    # The repo's per-harness top-level dirs are source for all six harnesses,
    # not a report of what got installed into the home.
    assert "### Repo layout vs. your home" in readme
    assert "shared source" in readme


def test_readme_quick_start_passes_a_harness():
    readme = (REPO_ROOT / "README.md").read_text()
    # A normal install rejects a bare `./install.sh` (no --harness), so the
    # Quick Start example must select one. Assert on the Quick Start code
    # block's own context (not the Options & Flags examples further down,
    # which already pass --harness).
    assert "agent-toolkit\n./install.sh --harness=claude\n" in readme
    assert "agent-toolkit\n./install.sh\n" not in readme
    # The Options & Flags install examples must also pass --harness (a bare
    # install without one is rejected by parse_args).
    assert "./install.sh --profile=work --harness=claude" in readme
    assert "./install.sh --dry-run --harness=claude" in readme


def test_agents_md_links_overview_doc():
    agents = (REPO_ROOT / "AGENTS.md").read_text()
    assert "docs/architecture/overview.md" in agents


def test_overview_architecture_doc_exists_and_covers_lifecycles():
    overview_path = REPO_ROOT / "docs" / "architecture" / "overview.md"
    assert overview_path.exists(), "docs/architecture/overview.md must exist"

    content = overview_path.read_text()
    # Check mermaid diagrams
    assert "```mermaid" in content
    # Check 4 key lifecycle flows by their headings, not by a case variant
    # anywhere in the document: the body prose already mentions these terms.
    assert "backlog-item" in content
    lifecycle_headings: list[str] = []
    in_fence = False
    for line in content.splitlines():
        if line.startswith(("```", "~~~")):
            in_fence = not in_fence
        elif not in_fence and line.startswith("### Lifecycle "):
            lifecycle_headings.append(line)
    for topic in ("Guard Rails", "Settings Drift", "Code Generation"):
        assert topic in "\n".join(lifecycle_headings)

    # Check that referenced repository files in markdown links exist
    link_pattern = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
    for text, link in link_pattern.findall(content):
        # ignore external links or section anchors
        if link.startswith("http") or link.startswith("#") or link.startswith("mailto:"):
            continue
        # handle file path (strip anchor if present)
        target_path_str = link.split("#")[0]
        if not target_path_str:
            continue
        target = (overview_path.parent / target_path_str).resolve()
        assert target.exists(), f"Broken link in overview.md: {link} -> {target}"
