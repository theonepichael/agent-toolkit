#!/usr/bin/env python3
"""Tests for permission_matrix.py — the shared bash-permission policy.

Run with: python3 test/test_permission_matrix.py or uv run pytest test/test_permission_matrix.py
"""

from __future__ import annotations

import sys
import re
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402,F401
import gen_interfaces  # noqa: E402
import gen_permissions  # noqa: E402
import link_inspect  # noqa: E402
import permission_matrix as pm  # noqa: E402
from permission_matrix import (  # noqa: E402
    PatternException,
    Rule,
    Tier,
    TokenException,
)

GOOD_REASON = "a real capability difference, written out in full"
SCRIPT_INVOCATION_RE = re.compile(
    r"(?<![A-Za-z0-9_])python3\s+(~/\.agent-toolkit/scripts/|agent-scripts/)"
    r"(\w+\.py)(?![A-Za-z0-9_.-])"
)


def _rules(*patterns: str, tier: Tier = Tier.ALLOW) -> tuple[Rule, ...]:
    return tuple(Rule(p, tier, "g") for p in patterns)


def _collect_skill_script_references(
    text: str,
    source: str,
) -> dict[str, set[tuple[str, str]]]:
    references: dict[str, set[tuple[str, str]]] = {}
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    text = re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.DOTALL)
    for match in SCRIPT_INVOCATION_RE.finditer(text):
        prefix, script = match.groups()
        exact_invocation = "python3 " + prefix + script
        references.setdefault(script, set()).add((exact_invocation, source))
    return references


def _skill_script_references(
    repo_root: Path,
    extra_paths: tuple[Path, ...] = (),
) -> dict[str, set[tuple[str, str]]]:
    references: dict[str, set[tuple[str, str]]] = {}
    doc_paths = list(gen_interfaces.discover_doc_paths(repo_root))
    doc_paths += sorted((repo_root / "pi/prompts").glob("*.md"))
    doc_paths += list(extra_paths)

    for path in sorted(set(doc_paths)):
        if not path.is_file():
            continue
        relative = (
            path.relative_to(repo_root).as_posix()
            if path.is_relative_to(repo_root)
            else str(path)
        )
        found = _collect_skill_script_references(
            path.read_text(encoding="utf-8", errors="replace"),
            relative,
        )
        for script, entries in found.items():
            references.setdefault(script, set()).update(entries)
    return references


def _uncovered_skill_scripts(
    references: dict[str, set[tuple[str, str]]],
    rules: tuple[Rule, ...] | None = None,
) -> list[tuple[str, str, str]]:
    prompt_on_purpose = pm.PROMPT_ON_PURPOSE
    checked_rules = pm.RULES if rules is None else rules
    uncovered: set[tuple[str, str, str]] = set()
    for script, entries in sorted(references.items()):
        if script in prompt_on_purpose:
            continue
        for exact_invocation, source in entries:
            covered = any(
                rule.pattern == exact_invocation
                or rule.pattern.startswith(exact_invocation + " ")
                for rule in checked_rules
            )
            if not covered:
                uncovered.add((script, source, exact_invocation))
    return sorted(uncovered)


class MatrixIsSoundTests(unittest.TestCase):
    def test_shipped_matrix_validates_clean(self) -> None:
        self.assertEqual(pm.validate(), [])

    def test_targets_map_to_registered_harnesses(self) -> None:
        import harness_spec

        self.assertLessEqual(set(pm.TARGETS.values()), set(harness_spec.HARNESSES))

    def test_prompt_on_purpose_scripts_resolve_from_links(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        links = link_inspect.load_links(repo_root / "links.toml")
        known = set()
        for spec in links:
            known.add(Path(spec.src).name)
            known.add(Path(spec.dest).name)
        for script in pm.PROMPT_ON_PURPOSE:
            self.assertIn(script, known, script)


class SkillScriptCoverageTests(unittest.TestCase):
    def test_real_tree_references_notify_script(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        references = _skill_script_references(repo_root)
        self.assertIn("notify.py", references)

    def test_collector_finds_both_scripts_in_chained_command(self) -> None:
        text = (
            "```sh\n"
            "python3 ~/.agent-toolkit/scripts/grill.py list "
            "&& python3 ~/.agent-toolkit/scripts/ci_status.py "
            "--repo . --branch main\n"
            "```\n"
        )
        references = _collect_skill_script_references(text, "synthetic.md")
        entries = {
            entry
            for script_entries in references.values()
            for entry in script_entries
        }
        exact = {
            ("python3 ~/.agent-toolkit/scripts/grill.py", "synthetic.md"),
            ("python3 ~/.agent-toolkit/scripts/ci_status.py", "synthetic.md"),
        }
        self.assertTrue(exact.issubset(entries))

    def test_collector_strips_html_comments(self) -> None:
        text = "<!-- python3 agent-scripts/comment_only.py -->"
        references = _collect_skill_script_references(text, "synthetic.md")
        self.assertNotIn("comment_only.py", references)

    def test_collector_matches_wrapped_python_invocation(self) -> None:
        text = "python3\n ~/.agent-toolkit/scripts/wrapped.py --check"
        references = _collect_skill_script_references(text, "synthetic.md")
        self.assertIn("wrapped.py", references)

    def test_collector_accepts_one_letter_and_rejects_script_suffix(self) -> None:
        text = (
            "python3 ~/.agent-toolkit/scripts/x.py --check\n"
            "python3 ~/.agent-toolkit/scripts/ci_status.py2 --repo .\n"
        )
        references = _collect_skill_script_references(text, "synthetic.md")
        self.assertIn("x.py", references)
        self.assertNotIn("ci_status.py", references)


    def test_every_real_skill_script_invocation_has_a_decision(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        references = _skill_script_references(repo_root)
        uncovered = _uncovered_skill_scripts(references)
        self.assertEqual(
            uncovered,
            [],
            f"skill-script invocations lack a matrix rule or prompt reason: {uncovered}",
        )

    def test_injected_uncovered_skill_script_is_reported(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "synthetic-skill.md"
            source.write_text(
                "```sh\n"
                "python3 ~/.agent-toolkit/scripts/synthetic_uncovered.py --check\n"
                "```\n",
                encoding="utf-8",
            )
            references = _skill_script_references(
                repo_root,
                extra_paths=(source,),
            )
            uncovered = _uncovered_skill_scripts(references)
            self.assertEqual(
                [(script, found_source) for script, found_source, _exact in uncovered],
                [("synthetic_uncovered.py", str(source))],
            )

    def test_repo_relative_invocation_is_not_covered_by_installed_rule(self) -> None:
        references = {
            "only_asked.py": [
                (
                    "python3 agent-scripts/only_asked.py",
                    "synthetic.md",
                )
            ]
        }
        installed_rule = Rule(
            "python3 ~/.agent-toolkit/scripts/only_asked.py *",
            Tier.ALLOW,
            "g",
        )
        self.assertNotEqual(
            _uncovered_skill_scripts(references, (installed_rule,)),
            [],
        )


class GrammarTests(unittest.TestCase):
    def test_question_mark_is_rejected(self) -> None:
        self.assertTrue(pm.validate(_rules("ls ?"), ()))

    def test_legacy_colon_star_is_rejected(self) -> None:
        self.assertTrue(pm.validate(_rules("git log:*"), ()))

    def test_surrounding_whitespace_is_rejected(self) -> None:
        self.assertTrue(pm.validate(_rules(" ls *"), ()))
        self.assertTrue(pm.validate(_rules("ls * "), ()))

    def test_dir_token_only_after_leading_git_c(self) -> None:
        self.assertEqual(pm.pattern_violations("git -C <dir> log*"), [])
        self.assertTrue(pm.pattern_violations("ls <dir>"))
        self.assertTrue(pm.pattern_violations("git log <dir>"))
        self.assertTrue(pm.pattern_violations("git -C <dir> -C <dir> log*"))

    def test_trailing_space_star_must_be_sole_wildcard(self) -> None:
        self.assertTrue(pm.pattern_violations("git * main *"))
        self.assertEqual(pm.pattern_violations("git -C <dir> branch --list *"), [])

    def test_redundant_bare_rule_is_rejected(self) -> None:
        problems = pm.validate(_rules("head *", "head"), ())
        self.assertTrue(any("redundant bare" in p for p in problems), problems)

    def test_duplicate_rule_is_rejected(self) -> None:
        problems = pm.validate(_rules("ls*", "ls*"), ())
        self.assertTrue(any("duplicate" in p for p in problems), problems)


class ExceptionTests(unittest.TestCase):
    def test_exception_without_reason_fails(self) -> None:
        for reason in ("", "   ", "too short"):
            problems = pm.validate(
                _rules("ls*"), (PatternException("pi", "ls*", reason),)
            )
            self.assertTrue(any("written reason" in p for p in problems), problems)

    def test_shipped_exceptions_all_carry_reasons(self) -> None:
        for exc in pm.EXCEPTIONS:
            self.assertGreaterEqual(len(exc.reason.strip()), pm.MIN_REASON_LEN, exc)

    def test_prompt_on_purpose_entries_are_reasoned_and_not_allowed(self) -> None:
        for script, reason in pm.PROMPT_ON_PURPOSE.items():
            self.assertGreaterEqual(len(reason.strip()), pm.MIN_REASON_LEN, script)
            for rule in pm.RULES:
                if rule.tier is not Tier.ALLOW:
                    continue
                for command in (
                    f"python3 ~/.agent-toolkit/scripts/{script} x",
                    f"python3 agent-scripts/{script} x",
                ):
                    self.assertFalse(
                        gen_permissions.claude_match(command, rule.pattern),
                        (script, rule.pattern),
                    )

    def test_exception_on_ask_or_deny_is_rejected(self) -> None:
        rules = _rules("git commit*", tier=Tier.ASK) + _rules(
            "rm *", tier=Tier.DENY
        )
        for pattern in ("git commit*", "rm *"):
            problems = pm.validate(
                rules, (PatternException("pi", pattern, GOOD_REASON),)
            )
            self.assertTrue(any("only remove allows" in p for p in problems), problems)

    def test_unknown_target_is_rejected(self) -> None:
        problems = pm.validate(
            _rules("ls*"), (PatternException("emacs", "ls*", GOOD_REASON),)
        )
        self.assertTrue(any("unknown target" in p for p in problems), problems)

    def test_unknown_token_is_rejected(self) -> None:
        problems = pm.validate(_rules("ls*"), (TokenException("pi", "<x>", GOOD_REASON),))
        self.assertTrue(any("unknown token" in p for p in problems), problems)

    def test_duplicate_exception_is_rejected(self) -> None:
        exc = PatternException("pi", "ls*", GOOD_REASON)
        problems = pm.validate(_rules("ls*"), (exc, exc))
        self.assertTrue(any("duplicate" in p for p in problems), problems)

    def test_dir_allow_needs_token_exception_on_glob_targets(self) -> None:
        problems = pm.validate(_rules("git -C <dir> log*"), ())
        for target in ("claude", "claude-work", "opencode"):
            self.assertTrue(any(repr(target) in p for p in problems), problems)
        self.assertFalse(any("'pi'" in p for p in problems), problems)


class RulesForTests(unittest.TestCase):
    def test_exceptions_only_remove_allows(self) -> None:
        for target in pm.TARGETS:
            got = pm.rules_for(target)
            all_ask = tuple(r.pattern for r in pm.RULES if r.tier is Tier.ASK)
            all_deny = tuple(r.pattern for r in pm.RULES if r.tier is Tier.DENY)
            self.assertEqual(got[Tier.ASK], all_ask, target)
            self.assertEqual(got[Tier.DENY], all_deny, target)
            self.assertLessEqual(set(got[Tier.ALLOW]), pm.shared_allow())

    def test_git_commit_is_ask_everywhere(self) -> None:
        for target in pm.TARGETS:
            ask = pm.rules_for(target)[Tier.ASK]
            self.assertIn("git commit*", ask, target)
            self.assertIn("git -C <dir> commit*", ask, target)

    def test_glob_targets_get_no_dir_allows(self) -> None:
        for target in ("claude", "claude-work", "opencode"):
            allow = pm.rules_for(target)[Tier.ALLOW]
            self.assertFalse([p for p in allow if "<dir>" in p], target)
        self.assertTrue([p for p in pm.rules_for("pi")[Tier.ALLOW] if "<dir>" in p])

    def test_pi_omits_native_tool_scripts(self) -> None:
        allow = pm.rules_for("pi")[Tier.ALLOW]
        for script in (
            "dev_status.py",
            "work_tracker.py",
            "grill.py",
            "adversarial_review.py",
            "decision_registry.py",
            "standup.py",
        ):
            self.assertFalse([p for p in allow if script in p], script)

    def test_per_target_counts(self) -> None:
        counts = {
            t: tuple(len(pm.rules_for(t)[tier]) for tier in Tier) for t in pm.TARGETS
        }
        self.assertEqual(len(pm.shared_allow()), 101)
        self.assertEqual(counts["claude"], (82, 9, 4))
        self.assertEqual(counts["claude-work"], (82, 9, 4))
        self.assertEqual(counts["opencode"], (81, 9, 4))
        self.assertEqual(counts["pi"], (89, 9, 4))
        self.assertEqual(counts["codex"], (81, 9, 4))

    def test_work_profile_matches_personal(self) -> None:
        self.assertEqual(pm.rules_for("claude"), pm.rules_for("claude-work"))

    def test_dropped_bypass_shapes_stay_dropped(self) -> None:
        shared = pm.shared_allow()
        for pattern in (
            "find *",
            "sed -n *",
            "DEVSTATUS_AGENT=1 python3 *",
            "WORK_TRACKER_AGENT=1 python3 *",
            "env WORK_TRACKER_AGENT=1 python3 *",
            "git checkout*",
            "git branch*",
            "git worktree*",
        ):
            self.assertNotIn(pattern, shared)


if __name__ == "__main__":
    test_bootstrap.run_unittest_main(verbosity=2)
