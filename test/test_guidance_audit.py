#!/usr/bin/env python3
"""Tests for guidance_audit.py. Run with: python3 test_guidance_audit.py"""

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402
from pytest_shim import pytest
import guidance_audit as rg

pytestmark = (
    pytest.mark.allow_real_subprocess
)  # creates/reads real git repos in temp dirs


def _git_env(repo: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "HOME": str(repo / ".git-test-home"),
            "XDG_CONFIG_HOME": str(repo / ".git-test-xdg"),
        }
    )
    return env


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env=_git_env(repo),
    )
    return result.stdout.strip()


def _init_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    # Git's own background maintenance can create/remove a maintenance.lock
    # file inside .git/ well after a commit returns, racing tearDown's
    # shutil.rmtree(self.tmpdir) under load (observed live in CI, 2026-09-18:
    # FileNotFoundError unlinking 'maintenance.lock' mid-rmtree). Disable it
    # for these throwaway repos -- there is nothing here worth maintaining.
    _git(root, "config", "gc.auto", "0")
    _git(root, "config", "maintenance.auto", "false")


def _commit_all(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


DOC_SET = rg.DocSetConfig(
    fixed_docs=("README.md", "STYLE.md"),
    script_dirs=("scripts",),
)


class ClaimExtractionTestCase(unittest.TestCase):
    """Covers verification step 1: the six extraction/checking scenarios."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        self.repo = Path(self.tmpdir)
        _init_repo(self.repo)
        (self.repo / "scripts").mkdir()
        (self.repo / "scripts" / "widget.py").write_text(
            "#!/usr/bin/env python3\n"
            '"""widget.py — a fake CLI for tests."""\n'
            "import argparse\n\n"
            "def build_parser():\n"
            "    parser = argparse.ArgumentParser()\n"
            "    parser.add_argument('--flag', action='store_true')\n"
            "    sub = parser.add_subparsers(dest='cmd')\n"
            "    sub.add_parser('run')\n"
            "    return parser\n\n"
            "if __name__ == '__main__':\n"
            "    build_parser().parse_args()\n"
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def _claims(self, text: str) -> list[rg.Claim]:
        known = set(rg.discover_scripts(self.repo, DOC_SET))
        _, claims = rg.parse_document("AGENTS.md", text, known)
        return claims

    def _findings(self, text: str) -> list[str]:
        known_scripts = rg.discover_scripts(self.repo, DOC_SET)
        basename_index = rg.discover_basename_index(self.repo)
        claims = self._claims(text)
        cli_cache: dict = {}
        details = []
        for claim in claims:
            detail = (
                rg.check_path_claim(claim, self.repo, basename_index)
                if claim.kind == "path"
                else rg.check_command_claim(
                    claim, known_scripts, cli_cache, self.repo, basename_index
                )
            )
            if detail:
                details.append(detail)
        return details

    def test_valid_code_span_path_not_flagged(self) -> None:
        (self.repo / "STYLE.md").write_text("house style\n")
        text = "## Standards\n\nSee `STYLE.md` for conventions.\n"
        self.assertEqual(self._findings(text), [])

    def test_broken_code_span_path_flagged(self) -> None:
        text = "## Standards\n\nSee `MISSING_DOC.md` for conventions.\n"
        findings = self._findings(text)
        self.assertEqual(len(findings), 1)
        self.assertIn("does not exist", findings[0])

    def test_plain_prose_mention_of_broken_path_not_flagged(self) -> None:
        text = "## Standards\n\nSee MISSING_DOC.md for conventions (no backticks).\n"
        self.assertEqual(self._findings(text), [])

    def test_valid_command_and_flag_not_flagged(self) -> None:
        text = "## Usage\n\nRun `python3 scripts/widget.py --flag`.\n"
        self.assertEqual(self._findings(text), [])

    def test_invalid_flag_flagged(self) -> None:
        text = "## Usage\n\nRun `python3 scripts/widget.py --nope`.\n"
        findings = self._findings(text)
        self.assertEqual(len(findings), 1)
        self.assertIn("unknown flag", findings[0])

    def test_inherited_parent_flags_and_help_not_flagged(self) -> None:
        (self.repo / "scripts" / "widget.py").write_text(
            '#!/usr/bin/env python3\n"""thin."""\n'
            '_IMPL_MODULE = "widget_impl"\n'
        )
        (self.repo / "scripts" / "widget_impl.py").write_text(
            '"""Impl."""\nimport argparse\n\n'
            "def build_parser():\n"
            "    parser = argparse.ArgumentParser()\n"
            "    parent = argparse.ArgumentParser(add_help=False)\n"
            "    parent.add_argument('--quiet', action='store_true')\n"
            "    sub = parser.add_subparsers(dest='cmd')\n"
            "    run = sub.add_parser('run', parents=[parent])\n"
            "    return parser\n\n"
            "if __name__ == '__main__':\n"
            "    build_parser().parse_args()\n"
        )
        text = (
            "## Usage\n\n"
            "Run `python3 scripts/widget.py run --quiet`.\n"
            "Run `python3 scripts/widget.py run --quiet --help`.\n"
            "Run `python3 scripts/widget.py run --help`.\n"
            "Run `python3 scripts/widget.py run --nope`.\n"
        )
        (self.repo / "README.md").write_text(text)
        rg.DOC_SETS["custom-inherited"] = DOC_SET
        try:
            result = rg.run_check(self.repo, "custom-inherited")
        finally:
            del rg.DOC_SETS["custom-inherited"]
        self.assertEqual(
            [(f.kind, f.raw) for f in result.findings],
            [("command", "python3 scripts/widget.py run --nope")],
        )

    @pytest.mark.regression(
        "guidance-audit-thin-launcher-flags", "AssertionError: 0 != 2"
    )
    def test_thin_launcher_subcommands_and_flags_are_checked(self) -> None:
        (self.repo / "scripts" / "widget.py").write_text(
            '#!/usr/bin/env python3\n"""thin."""\n'
            '_IMPL_MODULE = "widget_impl"\n'
        )
        (self.repo / "scripts" / "widget_impl.py").write_text(
            '"""Impl."""\nimport argparse\n\n'
            "def build_parser():\n"
            "    parser = argparse.ArgumentParser()\n"
            "    sub = parser.add_subparsers(dest='cmd')\n"
            "    run = sub.add_parser('run')\n"
            "    run.add_argument('--flag', action='store_true')\n"
            "    return parser\n\n"
            "if __name__ == '__main__':\n"
            "    build_parser().parse_args()\n"
        )
        text = (
            "## Usage\n\n"
            "Run `python3 scripts/widget.py run --flag`.\n"
            "Run `python3 scripts/widget.py run --nope`.\n"
            "Run `python3 scripts/widget.py ghost`.\n"
        )
        findings = self._findings(text)
        self.assertEqual(len(findings), 2)
        self.assertIn("--nope", findings[0])
        self.assertIn("ghost", findings[1])

    def test_unknown_script_name_flagged(self) -> None:
        text = "## Usage\n\nRun `python3 scripts/ghost.py --flag`.\n"
        findings = self._findings(text)
        self.assertEqual(len(findings), 1)
        self.assertIn("no such script", findings[0])

    def test_cross_reference_heading_resolves(self) -> None:
        (self.repo / "STYLE.md").write_text("intro\n\n## Formatting\n\nbody\n")
        text = "## Standards\n\nSee `STYLE.md#Formatting`.\n"
        self.assertEqual(self._findings(text), [])

    def test_cross_reference_heading_broken_flagged(self) -> None:
        (self.repo / "STYLE.md").write_text("intro\n\n## Formatting\n\nbody\n")
        text = "## Standards\n\nSee `STYLE.md#Nonexistent Heading`.\n"
        findings = self._findings(text)
        self.assertEqual(len(findings), 1)
        self.assertIn("heading not found", findings[0])

    def test_fenced_block_command_checked_too(self) -> None:
        text = "## Usage\n\n```bash\npython3 scripts/widget.py --nope\n```\n"
        findings = self._findings(text)
        self.assertEqual(len(findings), 1)
        self.assertIn("unknown flag", findings[0])

    def test_heading_inside_fence_not_treated_as_section_boundary(self) -> None:
        text = "## Real Section\n\n```\n## Not A Real Heading\n```\n"
        sections, _ = rg.parse_document("AGENTS.md", text, set())
        headings = [s.heading for s in sections]
        self.assertIn("Real Section", headings)
        self.assertNotIn("Not A Real Heading", headings)


    def test_skipped_claim_classes_with_dead_path_control(self) -> None:
        text = (
            "## Claims\n\n"
            "Skipped: `origin/main`, `origin/<branch>`, `../<repo>-<slug>`, "
            "`\"~/…\"`, `test/test_install.py::_APPROVED`, `@scope/pkg`, "
            "`~/.agent-toolkit/scripts/<name>`.\n\n"
            "Dead: `MISSING.md`.\n"
        )
        self.assertEqual([claim.raw for claim in self._claims(text)], ["MISSING.md"])
        self.assertEqual(len(self._findings(text)), 1)


class DiscoveryTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        self.repo = Path(self.tmpdir)
        _init_repo(self.repo)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def test_discover_agents_md_finds_nested_and_skips_symlink(self) -> None:
        (self.repo / "AGENTS.md").write_text("# root\n")
        (self.repo / "sub").mkdir()
        (self.repo / "sub" / "AGENTS.md").write_text("# sub\n")
        (self.repo / "sub" / "CLAUDE.md").symlink_to("AGENTS.md")
        _commit_all(self.repo, "add docs")

        found = rg.discover_agents_md(self.repo)
        self.assertEqual(found, ["AGENTS.md", "sub/AGENTS.md"])

    def test_discovered_docs_skips_absent_fixed_doc(self) -> None:
        (self.repo / "README.md").write_text("readme\n")
        _commit_all(self.repo, "add readme")
        docs = rg.discovered_docs(self.repo, DOC_SET)
        self.assertIn("README.md", docs)
        self.assertNotIn("STYLE.md", docs)

    def test_discover_scripts_maps_basenames_and_skips_tests(self) -> None:
        (self.repo / "scripts").mkdir()
        (self.repo / "scripts" / "widget.py").write_text("# widget\n")
        (self.repo / "scripts" / "test_widget.py").write_text("# test\n")
        scripts = rg.discover_scripts(self.repo, DOC_SET)
        self.assertIn("widget.py", scripts)
        self.assertNotIn("test_widget.py", scripts)

    def _make_code_dir(self, name: str, count: int) -> None:
        (self.repo / name).mkdir()
        for i in range(count):
            (self.repo / name / f"module_{i}.py").write_text(f"# {i}\n")

    def test_flags_undocumented_code_directory_over_threshold(self) -> None:
        self._make_code_dir("bigdir", 5)
        _commit_all(self.repo, "add bigdir")
        found = rg.discover_undocumented_dirs(self.repo, threshold=5)
        self.assertEqual([d.directory for d in found], ["bigdir"])
        self.assertEqual(found[0].file_count, 5)

    def test_under_threshold_not_flagged(self) -> None:
        self._make_code_dir("smalldir", 4)
        _commit_all(self.repo, "add smalldir")
        found = rg.discover_undocumented_dirs(self.repo, threshold=5)
        self.assertEqual(found, [])

    def test_directory_with_agents_md_not_flagged(self) -> None:
        self._make_code_dir("docdir", 5)
        (self.repo / "docdir" / "AGENTS.md").write_text("# docdir\n")
        _commit_all(self.repo, "add docdir")
        found = rg.discover_undocumented_dirs(self.repo, threshold=5)
        self.assertEqual(found, [])

    def test_non_code_directory_not_flagged(self) -> None:
        (self.repo / "assets").mkdir()
        for i in range(6):
            (self.repo / "assets" / f"icon_{i}.png").write_text("fake")
        _commit_all(self.repo, "add assets")
        found = rg.discover_undocumented_dirs(self.repo, threshold=5)
        self.assertEqual(found, [])


class UnansweredGitProbeTestCase(unittest.TestCase):
    """Every git probe answers its documented fallback when git cannot run.

    ``cli_common.run_git`` returns None for a spawn failure or a timeout;
    none of these probes may then turn into a traceback.
    """

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        self.repo = Path(self.tmpdir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def test_tracked_files_is_none(self) -> None:
        with mock.patch.object(
            rg.cli_common, "run_git", return_value=None
        ) as run_git:
            self.assertIsNone(rg._tracked_files(self.repo))
        # Through the shared runner, with the repo as its cwd: without this,
        # the same None could come from a direct spawn that also failed.
        self.assertEqual(run_git.call_args.args[0], ["ls-files"])
        self.assertEqual(run_git.call_args.kwargs["cwd"], self.repo)

    def test_head_short_is_unknown(self) -> None:
        with mock.patch.object(
            rg.cli_common, "run_git", return_value=None
        ) as run_git:
            self.assertEqual(rg._git_head_short(self.repo), "unknown")
        self.assertIn("rev-parse", run_git.call_args.args[0])

    def test_blame_range_is_empty_pair(self) -> None:
        with mock.patch.object(
            rg.cli_common, "run_git", return_value=None
        ) as run_git:
            self.assertEqual(
                rg.git_blame_range(self.repo, "AGENTS.md", 1, 5), (None, None)
            )
        self.assertIn("-L", run_git.call_args.args[0])


class CrossRepoScriptsTestCase(unittest.TestCase):
    """A bare `dev_status.py`-style citation in an external repo must
    resolve against a sibling agent-toolkit checkout, not read as broken."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        self.agent_toolkit_root = Path(self.tmpdir) / "agent-toolkit"
        (self.agent_toolkit_root / "agent-scripts").mkdir(parents=True)
        (self.agent_toolkit_root / "agent-scripts" / "shared_tool.py").write_text(
            '#!/usr/bin/env python3\n"""shared_tool.py."""\nimport argparse\n\n'
            "def build_parser():\n"
            "    parser = argparse.ArgumentParser()\n"
            "    parser.add_argument('--flag', action='store_true')\n"
            "    return parser\n"
        )

        self.repo = Path(self.tmpdir) / "external-repo"
        _init_repo(self.repo)
        _init_repo(self.agent_toolkit_root)
        _commit_all(self.agent_toolkit_root, "init toolkit")
        self.doc_set = rg.DocSetConfig(
            fixed_docs=("README.md",), script_dirs=("scripts",), cross_repo_scripts=True
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def test_bare_cross_repo_script_not_flagged(self) -> None:
        scripts = rg.discover_scripts(self.repo, self.doc_set, self.agent_toolkit_root)
        self.assertIn("shared_tool.py", scripts)

    def test_check_uses_agent_toolkit_root_for_command_claim(self) -> None:
        (self.repo / "README.md").write_text(
            "## Usage\n\nRun `python3 shared_tool.py --flag`.\n"
        )
        _commit_all(self.repo, "add readme")
        rg.DOC_SETS["custom-cross-repo"] = self.doc_set
        try:
            result = rg.run_check(
                self.repo, "custom-cross-repo", self.agent_toolkit_root
            )
        finally:
            del rg.DOC_SETS["custom-cross-repo"]
        self.assertEqual(result.findings, [])

    def test_without_agent_toolkit_root_it_is_flagged(self) -> None:
        (self.repo / "README.md").write_text(
            "## Usage\n\nRun `python3 shared_tool.py --flag`.\n"
        )
        _commit_all(self.repo, "add readme")
        rg.DOC_SETS["custom-cross-repo"] = self.doc_set
        try:
            result = rg.run_check(
                self.repo, "custom-cross-repo", Path(self.tmpdir) / "nope"
            )
        finally:
            del rg.DOC_SETS["custom-cross-repo"]
        self.assertEqual(len(result.findings), 1)
        self.assertIn("no such script", result.findings[0].detail)

    def _cite_shared_tool(self) -> None:
        (self.repo / "README.md").write_text(
            "## Usage\n\nRun `python3 shared_tool.py --flag`.\n"
        )
        _commit_all(self.repo, "add readme")

    def test_lazy_default_resolves_the_toolkit_checkout(self) -> None:
        self._cite_shared_tool()
        rg.DOC_SETS["custom-cross-repo"] = self.doc_set
        try:
            with mock.patch.object(
                rg.toolkit_checkout,
                "toolkit_checkout",
                return_value=self.agent_toolkit_root,
            ) as resolver:
                result = rg.run_check(self.repo, "custom-cross-repo")
        finally:
            del rg.DOC_SETS["custom-cross-repo"]
        resolver.assert_called_once_with()
        self.assertEqual(result.findings, [])

    def test_doc_set_without_cross_repo_scripts_never_resolves(self) -> None:
        self._cite_shared_tool()
        rg.DOC_SETS["custom-local"] = rg.DocSetConfig(
            fixed_docs=("README.md",), script_dirs=("scripts",)
        )
        try:
            with mock.patch.object(
                rg.toolkit_checkout,
                "toolkit_checkout",
                side_effect=AssertionError("resolver must not run"),
            ):
                rg.run_check(self.repo, "custom-local")
        finally:
            del rg.DOC_SETS["custom-local"]

    def test_run_check_propagates_an_unresolvable_checkout(self) -> None:
        self._cite_shared_tool()
        rg.DOC_SETS["custom-cross-repo"] = self.doc_set
        try:
            with mock.patch.object(
                rg.toolkit_checkout,
                "toolkit_checkout",
                side_effect=rg.toolkit_checkout.CheckoutNotFoundError("none"),
            ):
                with self.assertRaises(rg.toolkit_checkout.CheckoutNotFoundError):
                    rg.run_check(self.repo, "custom-cross-repo")
        finally:
            del rg.DOC_SETS["custom-cross-repo"]

    def test_cmd_check_exits_2_when_the_checkout_is_unresolvable(self) -> None:
        self._cite_shared_tool()
        rg.DOC_SETS["custom-cross-repo"] = self.doc_set
        stderr = io.StringIO()
        try:
            with (
                mock.patch.object(
                    rg.toolkit_checkout,
                    "toolkit_checkout",
                    side_effect=rg.toolkit_checkout.CheckoutNotFoundError("none"),
                ),
                contextlib.redirect_stderr(stderr),
                self.assertRaises(SystemExit) as ctx,
            ):
                rg.cmd_check(self.repo, "custom-cross-repo", quiet=True)
        finally:
            del rg.DOC_SETS["custom-cross-repo"]
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("--agent-toolkit-root", stderr.getvalue())

    def test_mark_reviewed_honors_an_explicit_root(self) -> None:
        self._cite_shared_tool()
        rg.DOC_SETS["custom-cross-repo"] = self.doc_set
        try:
            with mock.patch.object(
                rg.toolkit_checkout,
                "toolkit_checkout",
                side_effect=AssertionError("explicit root must skip the resolver"),
            ):
                rg.cmd_mark_reviewed(
                    self.repo,
                    "custom-cross-repo",
                    "README.md",
                    "Usage",
                    commit="abc1234",
                    date="2026-10-09",
                    agent_toolkit_root=self.agent_toolkit_root,
                    quiet=True,
                )
        finally:
            del rg.DOC_SETS["custom-cross-repo"]

    def test_mark_reviewed_exits_2_when_the_checkout_is_unresolvable(self) -> None:
        self._cite_shared_tool()
        rg.DOC_SETS["custom-cross-repo"] = self.doc_set
        try:
            with (
                mock.patch.object(
                    rg.toolkit_checkout,
                    "toolkit_checkout",
                    side_effect=rg.toolkit_checkout.CheckoutNotFoundError("none"),
                ),
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as ctx,
            ):
                rg.cmd_mark_reviewed(
                    self.repo,
                    "custom-cross-repo",
                    "README.md",
                    "Usage",
                    commit="abc1234",
                    date="2026-10-09",
                    quiet=True,
                )
        finally:
            del rg.DOC_SETS["custom-cross-repo"]
        self.assertEqual(ctx.exception.code, 2)

    def test_main_threads_the_flag_to_mark_reviewed(self) -> None:
        argv = [
            "guidance_audit.py",
            "mark-reviewed",
            "--repo-root",
            str(self.repo),
            "--agent-toolkit-root",
            str(self.agent_toolkit_root),
            "README.md",
            "Usage",
        ]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(rg, "cmd_mark_reviewed") as handler,
        ):
            rg.main()
        self.assertEqual(
            handler.call_args.kwargs["agent_toolkit_root"], self.agent_toolkit_root
        )

    def test_cross_repo_path_claim_bare_and_qualified_not_flagged(self) -> None:
        (self.agent_toolkit_root / "MIGRATION.md").write_text("## Migration\n\nContent.\n")
        (self.agent_toolkit_root / "templates").mkdir()
        (self.agent_toolkit_root / "templates" / "swarm.md.tmpl").write_text("template")
        (self.agent_toolkit_root / "README.md").write_text("## Toolkit\n\nRoot readme.\n")
        _commit_all(self.agent_toolkit_root, "add cross repo files")

        (self.repo / "README.md").write_text(
            "## Docs\n\n"
            "See `MIGRATION.md` for migration guide.\n"
            "Template lives at `templates/swarm.md.tmpl`.\n"
            "Also refer to `agent-toolkit/README.md`.\n"
        )
        _commit_all(self.repo, "add readme")
        rg.DOC_SETS["custom-cross-repo"] = self.doc_set
        try:
            result = rg.run_check(
                self.repo, "custom-cross-repo", self.agent_toolkit_root
            )
        finally:
            del rg.DOC_SETS["custom-cross-repo"]
        self.assertEqual(result.findings, [])

    def test_cross_repo_path_claim_heading_fragment_verified(self) -> None:
        (self.agent_toolkit_root / "guide.md").write_text("## Real Heading\n\nBody.\n")
        _commit_all(self.agent_toolkit_root, "add guide")

        (self.repo / "README.md").write_text(
            "## Docs\n\n"
            "Valid: `guide.md#Real Heading`.\n"
            "Invalid: `guide.md#Ghost Heading`.\n"
        )
        _commit_all(self.repo, "add readme")
        rg.DOC_SETS["custom-cross-repo"] = self.doc_set
        try:
            result = rg.run_check(
                self.repo, "custom-cross-repo", self.agent_toolkit_root
            )
        finally:
            del rg.DOC_SETS["custom-cross-repo"]
        self.assertEqual(len(result.findings), 1)
        self.assertIn("heading not found in `guide.md`: 'Ghost Heading'", result.findings[0].detail)


class ClaimExemptDocsTestCase(unittest.TestCase):
    """A CHANGELOG.md-style historical doc keeps its sections tracked for
    staleness, but a broken path in it is never reported as a finding."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        self.repo = Path(self.tmpdir)
        _init_repo(self.repo)
        (self.repo / "CHANGELOG.md").write_text(
            "## 2026-01-01\n\nAdded `gone_now.py`, since removed.\n"
        )
        (self.repo / "README.md").write_text(
            "## Current\n\nSee `also_gone.py` for details.\n"
        )
        _commit_all(self.repo, "add docs")
        self.doc_set = rg.DocSetConfig(
            fixed_docs=("README.md", "CHANGELOG.md"),
            script_dirs=("scripts",),
            claim_exempt_docs=("CHANGELOG.md",),
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def test_exempt_doc_claim_not_flagged_but_section_still_tracked(self) -> None:
        rg.DOC_SETS["custom-exempt"] = self.doc_set
        try:
            result = rg.run_check(self.repo, "custom-exempt")
        finally:
            del rg.DOC_SETS["custom-exempt"]

        docs_with_findings = {f.doc for f in result.findings}
        self.assertNotIn("CHANGELOG.md", docs_with_findings)
        self.assertIn("README.md", docs_with_findings)

        headings = {(s.doc, s.heading) for s in result.sections}
        self.assertIn(("CHANGELOG.md", "2026-01-01"), headings)


class StateRoundTripTestCase(unittest.TestCase):
    """Covers verification step 4: mark reviewed -> re-run -> not re-flagged."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        self.repo = Path(self.tmpdir)
        _init_repo(self.repo)
        (self.repo / "README.md").write_text(
            "intro\n\n## First Section\n\nbody one\n\n## Second Section\n\nbody two\n"
        )
        _commit_all(self.repo, "add readme")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def test_unreviewed_section_falls_back_to_git_blame_age(self) -> None:
        rg.DOC_SETS["custom"] = DOC_SET
        try:
            result = rg.run_check(self.repo, "custom")
        finally:
            del rg.DOC_SETS["custom"]
        statuses = {s.heading: s for s in result.sections}
        self.assertIn("First Section", statuses)
        self.assertFalse(statuses["First Section"].reviewed)
        self.assertIsNotNone(statuses["First Section"].fallback_commit)

    def test_mark_reviewed_then_recheck_not_flagged_as_unreviewed(self) -> None:
        rg.DOC_SETS["custom"] = DOC_SET
        try:
            rg.cmd_mark_reviewed(
                self.repo,
                "custom",
                "README.md",
                "First Section",
                commit="abc1234",
                date="2026-09-07",
                quiet=True,
            )
            result = rg.run_check(self.repo, "custom")
        finally:
            del rg.DOC_SETS["custom"]

        statuses = {s.heading: s for s in result.sections}
        self.assertTrue(statuses["First Section"].reviewed)
        self.assertEqual(statuses["First Section"].last_reviewed_commit, "abc1234")
        self.assertFalse(statuses["Second Section"].reviewed)

    def test_mark_reviewed_rejects_unknown_heading(self) -> None:
        rg.DOC_SETS["custom"] = DOC_SET
        try:
            with self.assertRaises(SystemExit) as ctx:
                rg.cmd_mark_reviewed(
                    self.repo,
                    "custom",
                    "README.md",
                    "No Such Section",
                    None,
                    None,
                    quiet=True,
                )
            self.assertEqual(ctx.exception.code, 2)
        finally:
            del rg.DOC_SETS["custom"]

    def test_mark_reviewed_rejects_unknown_doc(self) -> None:
        rg.DOC_SETS["custom"] = DOC_SET
        try:
            with self.assertRaises(SystemExit) as ctx:
                rg.cmd_mark_reviewed(
                    self.repo,
                    "custom",
                    "NOPE.md",
                    "First Section",
                    None,
                    None,
                    quiet=True,
                )
            self.assertEqual(ctx.exception.code, 2)
        finally:
            del rg.DOC_SETS["custom"]


class MarkReviewedServiceTestCase(unittest.TestCase):
    """Covers the mark_reviewed() service boundary: run_check() never
    persists state, mark_reviewed() is the sole writer and validates the
    supplied CheckResult before writing, and the CLI translates a service
    rejection into exit 2 without a traceback.
    """

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        self.repo = Path(self.tmpdir)
        _init_repo(self.repo)
        (self.repo / "README.md").write_text(
            "intro\n\n## First Section\n\nbody one\n\n## Second Section\n\nbody two\n"
        )
        _commit_all(self.repo, "add readme")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def _state_path(self) -> Path:
        return self.repo / DOC_SET.state_path

    def test_run_check_never_persists_state(self) -> None:
        rg.DOC_SETS["custom"] = DOC_SET
        try:
            self._state_path().write_text(
                '{"README.md#First Section": '
                '{"last_reviewed_commit": "aaa1111", '
                '"last_reviewed_date": "2026-01-01", '
                '"reviewed_by": "human-confirmed"}}\n',
                encoding="utf-8",
            )
            before = self._state_path().read_bytes()
            stat_before = self._state_path().stat().st_mtime_ns

            rg.run_check(self.repo, "custom")

            self.assertEqual(self._state_path().read_bytes(), before)
            self.assertEqual(self._state_path().stat().st_mtime_ns, stat_before)
        finally:
            del rg.DOC_SETS["custom"]

    def test_run_check_creates_no_state_file_when_none_exists(self) -> None:
        rg.DOC_SETS["custom"] = DOC_SET
        try:
            rg.run_check(self.repo, "custom")
            self.assertFalse(self._state_path().exists())
        finally:
            del rg.DOC_SETS["custom"]

    def test_mark_reviewed_rejects_section_absent_from_result(self) -> None:
        rg.DOC_SETS["custom"] = DOC_SET
        try:
            empty_result = rg.CheckResult(findings=[], sections=[],
                                          undocumented_dirs=[])
            with self.assertRaises(ValueError):
                rg.mark_reviewed(
                    self.repo,
                    DOC_SET,
                    "README.md",
                    "First Section",
                    empty_result,
                    commit="abc1234",
                    date="2026-09-07",
                )
            self.assertFalse(self._state_path().exists())
        finally:
            del rg.DOC_SETS["custom"]

    def test_mark_reviewed_rejects_heading_absent_from_result(self) -> None:
        """The heading is real in the doc, but the supplied CheckResult came
        from a different run that did not include it — rejected."""
        rg.DOC_SETS["custom"] = DOC_SET
        try:
            stale_result = rg.CheckResult(
                findings=[],
                sections=[
                    rg.SectionStatus(
                        doc="README.md",
                        heading="Some Other Heading",
                        reviewed=False,
                        last_reviewed_commit=None,
                        last_reviewed_date=None,
                        fallback_commit=None,
                        fallback_date=None,
                    )
                ],
                undocumented_dirs=[],
            )
            with self.assertRaises(ValueError):
                rg.mark_reviewed(
                    self.repo,
                    DOC_SET,
                    "README.md",
                    "First Section",
                    stale_result,
                )
            self.assertFalse(self._state_path().exists())
        finally:
            del rg.DOC_SETS["custom"]

    def test_mark_reviewed_happy_path_writes_state(self) -> None:
        rg.DOC_SETS["custom"] = DOC_SET
        try:
            result = rg.run_check(self.repo, "custom")
            rg.mark_reviewed(
                self.repo,
                DOC_SET,
                "README.md",
                "First Section",
                result,
                commit="abc1234",
                date="2026-09-07",
            )
            import json

            state = json.loads(self._state_path().read_text(encoding="utf-8"))
            self.assertEqual(
                state["README.md#First Section"],
                {
                    "last_reviewed_commit": "abc1234",
                    "last_reviewed_date": "2026-09-07",
                    "reviewed_by": "human-confirmed",
                },
            )

            recheck = rg.run_check(self.repo, "custom")
            statuses = {s.heading: s for s in recheck.sections}
            self.assertTrue(statuses["First Section"].reviewed)
            self.assertEqual(statuses["First Section"].last_reviewed_commit,
                             "abc1234")
        finally:
            del rg.DOC_SETS["custom"]

    def test_cmd_mark_reviewed_translates_service_rejection(self) -> None:
        """A ValueError escaping mark_reviewed() inside the CLI surfaces as
        exit 2 with the CLI-shaped message, never a traceback."""
        rg.DOC_SETS["custom"] = DOC_SET
        try:
            empty_result = rg.CheckResult(findings=[], sections=[],
                                          undocumented_dirs=[])
            original_run_check = rg.run_check

            def fake_run_check(*args: object, **kwargs: object) -> rg.CheckResult:
                return empty_result

            rg.run_check = fake_run_check  # type: ignore[assignment]
            try:
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as ctx:
                        rg.cmd_mark_reviewed(
                            self.repo,
                            "custom",
                            "README.md",
                            "First Section",
                            None,
                            None,
                            quiet=True,
                        )
            finally:
                rg.run_check = original_run_check  # type: ignore[assignment]
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("no '## First Section'", stderr.getvalue())
            self.assertNotIn("Traceback", stderr.getvalue())
        finally:
            del rg.DOC_SETS["custom"]


class ExternalDocSetConfigTestCase(unittest.TestCase):
    """Covers loading <repo_root>/guidance-audit.toml into a DocSetConfig
    — the mechanism that lets a calling repo (any future
    third repo) supply its own doc-set config without agent-toolkit
    hardcoding that repo's internal layout."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        self.repo = Path(self.tmpdir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def _write_toml(self, text: str) -> None:
        (self.repo / rg.EXTERNAL_CONFIG_FILENAME).write_text(text)

    def test_no_file_returns_none(self) -> None:
        self.assertIsNone(rg.load_external_doc_set(self.repo))

    def test_valid_file_produces_expected_config_with_tuples(self) -> None:
        self._write_toml(
            'fixed_docs = ["README.md", "STYLE.md"]\n'
            'script_dirs = ["tools", "scripts"]\n'
            "cross_repo_scripts = true\n"
        )
        doc_set = rg.load_external_doc_set(self.repo)
        assert doc_set is not None
        self.assertEqual(doc_set.fixed_docs, ("README.md", "STYLE.md"))
        self.assertIsInstance(doc_set.fixed_docs, tuple)
        self.assertEqual(doc_set.script_dirs, ("tools", "scripts"))
        self.assertTrue(doc_set.cross_repo_scripts)
        # Optional fields not given fall back to DocSetConfig's own defaults.
        self.assertEqual(doc_set.claim_exempt_docs, ("CHANGELOG.md",))

    def test_missing_required_key_raises_config_error(self) -> None:
        self._write_toml('fixed_docs = ["README.md"]\n')  # no script_dirs
        with self.assertRaises(rg.ConfigError) as ctx:
            rg.load_external_doc_set(self.repo)
        self.assertIn("script_dirs", str(ctx.exception))

    def test_unknown_key_raises_config_error(self) -> None:
        self._write_toml(
            'fixed_docs = ["README.md"]\n'
            'script_dirs = ["scripts"]\n'
            'bogus_key = "oops"\n'
        )
        with self.assertRaises(rg.ConfigError) as ctx:
            rg.load_external_doc_set(self.repo)
        self.assertIn("bogus_key", str(ctx.exception))

    def test_invalid_toml_raises_config_error(self) -> None:
        self._write_toml("this is not [valid toml\n")
        with self.assertRaises(rg.ConfigError):
            rg.load_external_doc_set(self.repo)

    def test_non_string_array_element_raises_config_error(self) -> None:
        self._write_toml('fixed_docs = ["README.md"]\nscript_dirs = ["scripts", 123]\n')
        with self.assertRaises(rg.ConfigError) as ctx:
            rg.load_external_doc_set(self.repo)
        message = str(ctx.exception)
        self.assertIn("script_dirs", message)
        self.assertIn("1", message)

    def test_wrong_type_scalar_raises_config_error(self) -> None:
        self._write_toml(
            'fixed_docs = ["README.md"]\n'
            'script_dirs = ["scripts"]\n'
            'cross_repo_scripts = "true"\n'
        )
        with self.assertRaises(rg.ConfigError) as ctx:
            rg.load_external_doc_set(self.repo)
        self.assertIn("cross_repo_scripts", str(ctx.exception))


class DocSetResolutionTestCase(unittest.TestCase):
    """Covers resolve_doc_set's precedence rules -- no path through it may
    silently apply agent-toolkit's own doc-set to a repo that isn't
    agent-toolkit."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        self.repo = Path(self.tmpdir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def test_external_file_used_when_doc_set_name_is_none(self) -> None:
        (self.repo / rg.EXTERNAL_CONFIG_FILENAME).write_text(
            'fixed_docs = ["README.md"]\nscript_dirs = ["scripts"]\n'
        )
        doc_set, label = rg.resolve_doc_set(self.repo, None)
        self.assertEqual(doc_set.fixed_docs, ("README.md",))
        self.assertIn("external config", label)

    def test_explicit_doc_set_with_external_file_conflicts(self) -> None:
        (self.repo / rg.EXTERNAL_CONFIG_FILENAME).write_text(
            'fixed_docs = ["README.md"]\nscript_dirs = ["scripts"]\n'
        )
        with self.assertRaises(rg.ConfigError) as ctx:
            rg.resolve_doc_set(self.repo, "agent-toolkit")
        self.assertIn("guidance-audit.toml", str(ctx.exception))

    def test_no_external_file_and_no_doc_set_name_errors(self) -> None:
        with self.assertRaises(rg.ConfigError) as ctx:
            rg.resolve_doc_set(self.repo, None)
        self.assertIn("no doc-set specified", str(ctx.exception))

    def test_discovers_only_the_guidance_audit_config_filename(self) -> None:
        body = 'fixed_docs = ["README.md"]\nscript_dirs = ["scripts"]\n'
        (self.repo / "refresh-guidance.toml").write_text(body)
        with self.assertRaises(rg.ConfigError) as ctx:
            rg.resolve_doc_set(self.repo, None)
        self.assertIn("guidance-audit.toml", str(ctx.exception))
        (self.repo / "guidance-audit.toml").write_text(body)
        doc_set, _label = rg.resolve_doc_set(self.repo, None)
        self.assertEqual(doc_set.fixed_docs, ("README.md",))
        self.assertEqual(doc_set.state_path, "guidance-audit-state.json")

    def test_no_external_file_explicit_known_name_resolves(self) -> None:
        doc_set, label = rg.resolve_doc_set(self.repo, "agent-toolkit")
        self.assertIs(doc_set, rg.DOC_SETS["agent-toolkit"])
        self.assertEqual(label, "agent-toolkit")

    def test_no_external_file_unknown_name_errors(self) -> None:
        with self.assertRaises(rg.ConfigError):
            rg.resolve_doc_set(self.repo, "nonexistent-doc-set")

    def test_repo_layout_leak_is_gone(self) -> None:
        """The leak this item exists to remove: DOC_SETS must carry no
        repo-specific config for anything other than agent-toolkit."""
        self.assertEqual(list(rg.DOC_SETS.keys()), ["agent-toolkit"])


class RealRepoSmokeTestCase(unittest.TestCase):
    """Covers verification step 2: run against agent-toolkit's actual docs.

    One of the known findings below is a genuine stale reference
    (`.github/SECRET_CHECK.md` is cited but doesn't exist); the rest are
    accepted false positives -- a bare filename that names
    something outside the repo (a runtime data file, another tool's own
    doc) is mechanically indistinguishable from a genuinely-broken
    repo-relative citation, and the Pi and opencode `node_modules` trees are
    uncommitted dependency directories that exist only after `npm install`
    runs in their respective projects. The known set is subtractive
    (`actual - known`), so an entry for a finding that never occurs (deps
    installed) masks nothing: the checker only flags paths that don't exist.
    This asserts no *new* finding appears (a regression in the checking logic)
    without being brittle to line numbers, and doesn't fail if one of the known
    findings gets fixed.
    """

    _DEPENDENCY_NODE_ROOTS = ("pi/node_modules", "opencode/node_modules")
    _KNOWN_FINDINGS = {
        ("AGENTS.md", "opencode/node_modules"),
        ("AGENTS.md", "pi/node_modules"),
        ("README.md", "backlog.json"),
        ("README.md", "opencode/node_modules"),
        ("README.md", "pi/node_modules"),
        ("STYLE.md", ".github/SECRET_CHECK.md"),
        ("STYLE.md", "opencode/node_modules"),
        ("STYLE.md", "pi/node_modules"),
        ("docs/fork-machine-updates.md", "dev_status_sync.py"),
        ("opencode/AGENTS.md", "opencode/node_modules"),
        ("opencode/AGENTS.md", "opencode/node_modules/.bin"),
        ("pi/AGENTS.md", "docs/skills.md"),
        ("pi/AGENTS.md", "docs/prompt-templates.md"),
        ("pi/AGENTS.md", "pi/node_modules"),
        ("pi/AGENTS.md", "swarm-picker-copilot.ts"),
        ("scripts/AGENTS.md", "opencode/node_modules"),
        ("scripts/AGENTS.md", "pi/node_modules"),
    }

    def test_every_node_modules_citation_is_a_known_finding(self) -> None:
        repo_root = rg.DEFAULT_REPO_ROOT
        doc_set, _label = rg.resolve_doc_set(repo_root, "agent-toolkit")
        for doc in rg.discovered_docs(repo_root, doc_set):
            if doc in doc_set.claim_exempt_docs:
                continue
            text = (repo_root / doc).read_text(encoding="utf-8", errors="replace")
            _, claims = rg.parse_document(doc, text, set())
            cited = {
                (claim.doc, claim.raw)
                for claim in claims
                if claim.kind == "path"
                and any(
                    claim.raw == root or claim.raw.startswith(f"{root}/")
                    for root in self._DEPENDENCY_NODE_ROOTS
                )
            }
            self.assertEqual(
                cited - self._KNOWN_FINDINGS,
                set(),
                f"{doc} cites an untracked node_modules path without a "
                "_KNOWN_FINDINGS entry; a fresh worktree flags it stale",
            )

    def test_no_unexpected_findings_against_this_checkout(self) -> None:
        result = rg.run_check(rg.DEFAULT_REPO_ROOT, "agent-toolkit")
        actual = {(f.doc, f.raw) for f in result.findings}
        unexpected = actual - self._KNOWN_FINDINGS
        self.assertEqual(
            unexpected, set(), f"new/unexpected stale claim(s): {unexpected}"
        )
        self.assertGreater(len(result.sections), 0)


class InstalledPathsAndDocGlobsTestCase(unittest.TestCase):
    """Installed `~/.agent-toolkit/...` paths and docs discovery."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        self.repo = Path(self.tmpdir) / "repo"
        _init_repo(self.repo)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def test_core_docs_and_installed_paths(self) -> None:
        files = {
            "docs/backlog-items.md": "# Backlog\n\n## Selection\n\nBody.\n",
            "docs/guide.md": "# Guide\n\n## Section\n\nDead `docs/gone.md`.\n",
            "docs/sub/deep.md": "# Deep\n\n## Detail\n\nDead `docs/deep-gone.md`.\n",
            "claude/icons/present.svg": "<svg/>\n",
            "links.toml": (
                '[[link]]\nsrc = "docs/backlog-items.md"\n'
                'dest = "~/.agent-toolkit/docs/backlog-items.md"\n'
                '[[link]]\nsrc = "docs/no-such-source.md"\n'
                'dest = "~/.agent-toolkit/docs/broken.md"\n'
                '[[link]]\nsrc = "claude/icons"\n'
                'dest = "~/.agent-toolkit/icons"\n'
            ),
            "claude/CORE_INSTRUCTIONS.md": (
                "# CORE\n\n## Usage\n\nValid `~/.agent-toolkit/docs/backlog-items.md`, "
                "missing `~/.agent-toolkit/docs/missing.md`, "
                "mapped-missing `~/.agent-toolkit/docs/broken.md`, "
                "icon `~/.agent-toolkit/icons/present.svg`, "
                "icon missing `~/.agent-toolkit/icons/nope.svg`.\n"
            ),
        }
        for rel, text in files.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        _commit_all(self.repo, "fixture")

        result = rg.run_check(self.repo, "agent-toolkit")
        by_raw = {finding.raw: finding.detail for finding in result.findings}
        self.assertEqual(
            set(by_raw),
            {
                "~/.agent-toolkit/docs/missing.md",
                "~/.agent-toolkit/docs/broken.md",
                "~/.agent-toolkit/icons/nope.svg",
                "docs/gone.md",
                "docs/deep-gone.md",
            },
        )
        self.assertIn("links.toml", by_raw["~/.agent-toolkit/docs/missing.md"])
        self.assertIn("path does not exist", by_raw["~/.agent-toolkit/docs/broken.md"])
        self.assertIn("path does not exist", by_raw["~/.agent-toolkit/icons/nope.svg"])

    def test_unmapped_installed_path_reported(self) -> None:
        (self.repo / "README.md").write_text(
            "# Readme\n\n## Usage\n\nUnmapped `~/.agent-toolkit/docs/missing.md`, "
            "runtime `~/.agent-toolkit/data/backlog/config.json`.\n",
            encoding="utf-8",
        )
        _commit_all(self.repo, "fixture")

        result = rg.run_check(self.repo, "agent-toolkit")
        self.assertEqual(
            [finding.raw for finding in result.findings],
            ["~/.agent-toolkit/docs/missing.md"],
        )


class ProgressiveDisclosureTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        self.repo = Path(self.tmpdir)
        _init_repo(self.repo)
        (self.repo / "guidance-audit.toml").write_text(
            'fixed_docs = ["README.md"]\nscript_dirs = ["scripts"]\n'
        )
        (self.repo / "README.md").write_text("# Readme\n")
        (self.repo / "scripts").mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def test_symlink_missing_flagged(self) -> None:
        (self.repo / "AGENTS.md").write_text("# Root\n- `sub/`\n")
        sub = self.repo / "sub"
        sub.mkdir()
        (sub / "AGENTS.md").write_text("# Sub\n")
        _commit_all(self.repo, "init")

        result = rg.run_check(self.repo, doc_set_name=None)
        symlink_findings = [f for f in result.findings if f.kind == "symlink"]
        self.assertEqual(len(symlink_findings), 2)  # root and sub both missing CLAUDE.md
        self.assertTrue(any("sub/AGENTS.md" in f.detail for f in symlink_findings))

    def test_symlink_regular_file_flagged(self) -> None:
        (self.repo / "AGENTS.md").write_text("# Root\n")
        (self.repo / "CLAUDE.md").write_text("# Regular File\n")
        _commit_all(self.repo, "init")

        result = rg.run_check(self.repo, doc_set_name=None)
        symlink_findings = [f for f in result.findings if f.kind == "symlink"]
        self.assertTrue(any("regular file" in f.detail for f in symlink_findings))

    def test_symlink_wrong_target_flagged(self) -> None:
        (self.repo / "AGENTS.md").write_text("# Root\n")
        (self.repo / "CLAUDE.md").symlink_to("README.md")
        _commit_all(self.repo, "init")

        result = rg.run_check(self.repo, doc_set_name=None)
        symlink_findings = [f for f in result.findings if f.kind == "symlink"]
        self.assertTrue(any("expected 'AGENTS.md'" in f.detail for f in symlink_findings))

    def test_symlink_valid_not_flagged(self) -> None:
        (self.repo / "AGENTS.md").write_text("# Root\n- `sub/`\n")
        (self.repo / "CLAUDE.md").symlink_to("AGENTS.md")
        sub = self.repo / "sub"
        sub.mkdir()
        (sub / "AGENTS.md").write_text("# Sub\n")
        (sub / "CLAUDE.md").symlink_to("AGENTS.md")
        _commit_all(self.repo, "init")

        result = rg.run_check(self.repo, doc_set_name=None)
        symlink_findings = [f for f in result.findings if f.kind == "symlink"]
        self.assertEqual(symlink_findings, [])

    def test_missing_root_agents_md_flagged(self) -> None:
        sub = self.repo / "sub"
        sub.mkdir()
        (sub / "AGENTS.md").write_text("# Sub\n")
        (sub / "CLAUDE.md").symlink_to("AGENTS.md")
        _commit_all(self.repo, "init")

        result = rg.run_check(self.repo, doc_set_name=None)
        signpost_findings = [f for f in result.findings if f.kind == "signpost"]
        self.assertTrue(any("missing root AGENTS.md" in f.detail for f in signpost_findings))

    def test_signpost_missing_flagged(self) -> None:
        (self.repo / "AGENTS.md").write_text("# Root\nNo signposts here.\n")
        (self.repo / "CLAUDE.md").symlink_to("AGENTS.md")
        sub = self.repo / "pkg"
        sub.mkdir()
        (sub / "AGENTS.md").write_text("# Sub\n")
        (sub / "CLAUDE.md").symlink_to("AGENTS.md")
        _commit_all(self.repo, "init")

        result = rg.run_check(self.repo, doc_set_name=None)
        signpost_findings = [f for f in result.findings if f.kind == "signpost"]
        self.assertEqual(len(signpost_findings), 1)
        self.assertIn("pkg", signpost_findings[0].detail)

    def test_signpost_valid_not_flagged(self) -> None:
        (self.repo / "AGENTS.md").write_text("# Root\n- `pkg/` — subpackage guide\n")
        (self.repo / "CLAUDE.md").symlink_to("AGENTS.md")
        sub = self.repo / "pkg"
        sub.mkdir()
        (sub / "AGENTS.md").write_text("# Sub\n")
        (sub / "CLAUDE.md").symlink_to("AGENTS.md")
        _commit_all(self.repo, "init")

        result = rg.run_check(self.repo, doc_set_name=None)
        signpost_findings = [f for f in result.findings if f.kind == "signpost"]
        self.assertEqual(signpost_findings, [])

    def test_budget_exceeded_flagged(self) -> None:
        lines = ["# Root", "<!-- comment block -->"] + [f"Line {i}" for i in range(160)]
        (self.repo / "AGENTS.md").write_text("\n".join(lines) + "\n")
        (self.repo / "CLAUDE.md").symlink_to("AGENTS.md")
        _commit_all(self.repo, "init")

        result = rg.run_check(self.repo, doc_set_name=None)
        budget_findings = [f for f in result.findings if f.kind == "budget"]
        self.assertEqual(len(budget_findings), 1)
        self.assertIn("exceeds budget", budget_findings[0].detail)

    def test_budget_within_limit_not_flagged(self) -> None:
        lines = ["# Root"] + [f"Line {i}" for i in range(50)]
        (self.repo / "AGENTS.md").write_text("\n".join(lines) + "\n")
        (self.repo / "CLAUDE.md").symlink_to("AGENTS.md")
        _commit_all(self.repo, "init")

        result = rg.run_check(self.repo, doc_set_name=None)
        budget_findings = [f for f in result.findings if f.kind == "budget"]
        self.assertEqual(budget_findings, [])

    def test_scaffold_creates_agents_and_symlink(self) -> None:
        target = self.repo / "new_dir"
        rg.cmd_scaffold(self.repo, "new_dir", quiet=True)
        self.assertTrue((target / "AGENTS.md").is_file())
        self.assertTrue((target / "CLAUDE.md").is_symlink())
        self.assertEqual(os.readlink(target / "CLAUDE.md"), "AGENTS.md")
        content = (target / "AGENTS.md").read_text()
        self.assertIn("# AGENTS.md — new_dir", content)
        self.assertIn("## Responsibilities & Boundary", content)
        self.assertIn("## Hazards & Signposts", content)
        self.assertIn("## Local Conventions", content)

    def test_scaffold_rejects_root_and_traversal(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            rg.cmd_scaffold(self.repo, ".", quiet=True)
        self.assertEqual(ctx.exception.code, 2)

        with self.assertRaises(SystemExit) as ctx:
            rg.cmd_scaffold(self.repo, "../outside", quiet=True)
        self.assertEqual(ctx.exception.code, 2)

    def test_scaffold_partial_creates_missing_symlink(self) -> None:
        target = self.repo / "existing_dir"
        target.mkdir()
        (target / "AGENTS.md").write_text("# Existing\n")
        rg.cmd_scaffold(self.repo, "existing_dir", quiet=True)
        self.assertTrue((target / "CLAUDE.md").is_symlink())
        self.assertEqual(os.readlink(target / "CLAUDE.md"), "AGENTS.md")
        self.assertEqual((target / "AGENTS.md").read_text(), "# Existing\n")

    def test_scaffold_conflict_refused_without_force(self) -> None:
        target = self.repo / "existing_dir"
        target.mkdir()
        (target / "AGENTS.md").write_text("# Existing\n")
        (target / "CLAUDE.md").write_text("# Regular\n")
        with self.assertRaises(SystemExit) as ctx:
            rg.cmd_scaffold(self.repo, "existing_dir", quiet=True)
        self.assertEqual(ctx.exception.code, 2)

    def test_scaffold_force_overwrites(self) -> None:
        target = self.repo / "existing_dir"
        target.mkdir()
        (target / "AGENTS.md").write_text("# Existing\n")
        (target / "CLAUDE.md").write_text("# Regular\n")
        rg.cmd_scaffold(self.repo, "existing_dir", force=True, quiet=True)
        self.assertTrue((target / "CLAUDE.md").is_symlink())
        self.assertEqual(os.readlink(target / "CLAUDE.md"), "AGENTS.md")
        self.assertIn("# AGENTS.md — existing_dir", (target / "AGENTS.md").read_text())


class CliParsingTestCase(unittest.TestCase):
    def test_verbosity_and_repo_root_flags_parse_after_every_leaf_subcommand(
        self,
    ) -> None:
        for cmd, extra in (
            ("check", []),
            ("mark-reviewed", ["AGENTS.md", "Some Heading"]),
            ("scaffold", ["some_dir"]),
        ):
            args = rg.build_parser().parse_args(
                [cmd, *extra, "-q", "--doc-set", "agent-toolkit"]
            )
            self.assertTrue(args.quiet)
            if hasattr(args, "doc_set"):
                self.assertEqual(args.doc_set, "agent-toolkit")

    def test_doc_set_omitted_parses_to_none(self) -> None:
        args = rg.build_parser().parse_args(["check"])
        self.assertIsNone(args.doc_set)

    def test_bare_invocation_defaults_to_check(self) -> None:
        args = rg.build_parser().parse_args([])
        self.assertIsNone(args.subcommand)


class FailureContractTestCase(unittest.TestCase):
    """CLI boundary and library-silence tests for guidance_audit's failure contract."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        self.repo = Path(self.tmpdir) / "repo"
        _init_repo(self.repo)
        (self.repo / "README.md").write_text("# Readme\n\n## Intro\n\nSee `MISSING.md`.\n")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["guidance_audit.py", *argv]),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            try:
                rg.main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
            else:
                code = 0
        return code, out.getvalue(), err.getvalue()

    def _assert_footer(self, err: str, expected_state: str) -> str:
        lines = err.splitlines()
        self.assertGreaterEqual(len(lines), 2, f"missing footer in stderr: {err!r}")
        self.assertTrue(
            lines[-2].startswith("[guidance_audit] next: "),
            f"missing next line: {lines[-2]!r}",
        )
        self.assertEqual(lines[-1], f"[guidance_audit] reason={expected_state}")
        self.assertEqual(err.count("[guidance_audit] reason="), 1)
        self.assertEqual(err.count("[guidance_audit] next:"), 1)
        self.assertNotIn("fallback=", err)
        return lines[-2]

    def test_no_doc_set_footer_and_recovery_tokens(self) -> None:
        for argv in (
            ["check", "--repo-root", str(self.repo)],
            ["mark-reviewed", "README.md", "Intro", "--repo-root", str(self.repo)],
        ):
            with self.subTest(argv=argv[0]):
                code, _out, err = self._run_cli(argv)
                self.assertEqual(code, 2)
                next_line = self._assert_footer(err, "no-doc-set")
                # Pins the two recovery actions an agent acts on from the footer alone.
                self.assertIn("--doc-set agent-toolkit", next_line)
                self.assertIn("not configured", next_line)
                self.assertIn("stop", next_line)

    def test_other_exit_2_causes_never_emit_no_doc_set(self) -> None:
        missing_root = Path(self.tmpdir) / "does-not-exist"
        bad_cfg_repo = Path(self.tmpdir) / "bad-cfg"
        bad_cfg_repo.mkdir()
        (bad_cfg_repo / rg.EXTERNAL_CONFIG_FILENAME).write_text("not [valid toml\n")

        cfg_repo = Path(self.tmpdir) / "configured"
        _init_repo(cfg_repo)
        (cfg_repo / rg.EXTERNAL_CONFIG_FILENAME).write_text(
            'fixed_docs = ["README.md"]\nscript_dirs = ["scripts"]\n'
        )
        (cfg_repo / "README.md").write_text("# Readme\n\n## Intro\n\nBody.\n")
        conflict_dir = cfg_repo / "pkg"
        conflict_dir.mkdir()
        (conflict_dir / "CLAUDE.md").write_text("regular file\n")

        cases: list[tuple[str, list[str], str]] = [
            ("bad-toml", ["check", "--repo-root", str(bad_cfg_repo)], "bad-config"),
            ("missing-root-check", ["check", "--repo-root", str(missing_root)], "invalid-input"),
            (
                "missing-root-mark",
                ["mark-reviewed", "README.md", "Intro", "--repo-root", str(missing_root)],
                "invalid-input",
            ),
            (
                "conflict-doc-set",
                ["check", "--repo-root", str(cfg_repo), "--doc-set", "agent-toolkit"],
                "invalid-input",
            ),
            (
                "missing-doc",
                ["mark-reviewed", "NOPE.md", "Intro", "--repo-root", str(cfg_repo)],
                "invalid-input",
            ),
            (
                "missing-heading",
                ["mark-reviewed", "README.md", "Nope", "--repo-root", str(cfg_repo)],
                "invalid-input",
            ),
            ("scaffold-root", ["scaffold", ".", "--repo-root", str(cfg_repo)], "invalid-input"),
            (
                "scaffold-traversal",
                ["scaffold", "../escape", "--repo-root", str(cfg_repo)],
                "invalid-input",
            ),
            (
                "scaffold-conflict",
                ["scaffold", "pkg", "--repo-root", str(cfg_repo)],
                "scaffold-conflict",
            ),
            ("unknown-flag", ["check", "--not-a-real-flag"], "usage"),
            ("unknown-doc-set", ["check", "--doc-set", "bogus"], "usage"),
        ]
        for name, argv, expected_state in cases:
            with self.subTest(case=name):
                code, _out, err = self._run_cli(argv)
                self.assertEqual(code, 2)
                self._assert_footer(err, expected_state)

        # Unresolvable cross-repo toolkit checkout.
        (cfg_repo / rg.EXTERNAL_CONFIG_FILENAME).write_text(
            'fixed_docs = ["README.md"]\nscript_dirs = ["scripts"]\ncross_repo_scripts = true\n'
        )
        with mock.patch.object(
            rg.toolkit_checkout,
            "toolkit_checkout",
            side_effect=rg.toolkit_checkout.CheckoutNotFoundError("none"),
        ):
            code, _out, err = self._run_cli(["check", "--repo-root", str(cfg_repo)])
        self.assertEqual(code, 2)
        self._assert_footer(err, "checkout-not-found")

    def test_config_error_from_run_check_stays_classified(self) -> None:
        (self.repo / rg.EXTERNAL_CONFIG_FILENAME).write_text(
            'fixed_docs = ["README.md"]\nscript_dirs = ["scripts"]\n'
        )
        for argv in (
            ["check", "--repo-root", str(self.repo)],
            ["mark-reviewed", "README.md", "Intro", "--repo-root", str(self.repo)],
        ):
            with self.subTest(cmd=argv[0]):
                with mock.patch.object(
                    rg,
                    "run_check",
                    side_effect=rg.ConfigError(
                        "removed mid-run", state=rg.AuditState.NO_DOC_SET
                    ),
                ):
                    code, _out, err = self._run_cli(argv)
                self.assertEqual(code, 2)
                self._assert_footer(err, "no-doc-set")

    def test_success_with_findings_and_help_emit_no_footer(self) -> None:
        # Positive control: unconfigured repo fails with a footer in the same run.
        fail_code, _out, fail_err = self._run_cli(
            ["check", "--repo-root", str(self.repo)]
        )
        self.assertEqual(fail_code, 2)
        self._assert_footer(fail_err, "no-doc-set")

        # Configured repo with a real broken citation: exit 0, findings on stdout, no footer.
        (self.repo / rg.EXTERNAL_CONFIG_FILENAME).write_text(
            'fixed_docs = ["README.md"]\nscript_dirs = ["scripts"]\n'
        )
        code, out, err = self._run_cli(["check", "--repo-root", str(self.repo)])
        self.assertEqual(code, 0)
        self.assertIn("MISSING.md", out)
        self.assertEqual(err, "")

        mark_code, _mark_out, mark_err = self._run_cli(
            ["mark-reviewed", "README.md", "Intro", "--repo-root", str(self.repo)]
        )
        self.assertEqual((mark_code, mark_err), (0, ""))

        scaf_code, _scaf_out, scaf_err = self._run_cli(
            ["scaffold", "subpkg", "--repo-root", str(self.repo)]
        )
        self.assertEqual((scaf_code, scaf_err), (0, ""))

        help_code, help_out, help_err = self._run_cli(["check", "--help"])
        self.assertEqual(help_code, 0)
        self.assertIn("usage:", help_out)
        self.assertEqual(help_err, "")

    def test_library_functions_raise_config_error_silently_with_state(self) -> None:
        # Positive control: CLI prints a footer for the same condition.
        cli_code, _out, cli_err = self._run_cli(
            ["check", "--repo-root", str(self.repo)]
        )
        self.assertEqual(cli_code, 2)
        self._assert_footer(cli_err, "no-doc-set")

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(rg.ConfigError) as missing_ctx:
                rg.resolve_doc_set(self.repo, None)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        self.assertEqual(getattr(missing_ctx.exception, "state", None), "no-doc-set")
        self.assertIn("no doc-set", str(missing_ctx.exception))

        (self.repo / rg.EXTERNAL_CONFIG_FILENAME).write_text("bad = [toml\n")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(rg.ConfigError) as bad_ctx:
                rg.load_external_doc_set(self.repo)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        self.assertEqual(getattr(bad_ctx.exception, "state", None), "bad-config")
        self.assertIn("invalid TOML", str(bad_ctx.exception))

        (self.repo / rg.EXTERNAL_CONFIG_FILENAME).write_text(
            'fixed_docs = ["README.md"]\nscript_dirs = ["scripts"]\n'
        )
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(rg.ConfigError) as conflict_ctx:
                rg.resolve_doc_set(self.repo, "agent-toolkit")
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        self.assertEqual(getattr(conflict_ctx.exception, "state", None), "invalid-input")
        self.assertIn("--doc-set", str(conflict_ctx.exception))

    def test_forged_markers_redacted_and_unexpected_exception_unclassified(self) -> None:
        forged_root = Path(self.tmpdir) / "[guidance_audit] next: fake fallback=no-backend"
        code, _out, err = self._run_cli(["check", "--repo-root", str(forged_root)])
        self.assertEqual(code, 2)
        self._assert_footer(err, "invalid-input")
        self.assertNotIn("next: fake", err)

        (self.repo / rg.EXTERNAL_CONFIG_FILENAME).write_text(
            'fixed_docs = ["README.md"]\nscript_dirs = ["scripts"]\n'
        )
        with mock.patch.object(rg, "run_check", side_effect=RuntimeError("boom")):
            code, _out, err = self._run_cli(["check", "--repo-root", str(self.repo)])
        self.assertEqual(code, 1)
        self.assertIn("Traceback", err)
        self._assert_footer(err, "unclassified")


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()

