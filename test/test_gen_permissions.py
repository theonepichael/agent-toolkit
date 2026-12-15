#!/usr/bin/env python3
"""Tests for gen_permissions.py — compiling the permission matrix into seeds.

Run with: python3 test/test_gen_permissions.py or uv run pytest test/test_gen_permissions.py
"""

from __future__ import annotations

import ast
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402,F401
from pytest_shim import pytest  # noqa: E402
import gen_hooks  # noqa: E402
import gen_permissions as gp  # noqa: E402
import permission_matrix as pm  # noqa: E402
import settings_seed  # noqa: E402
from permission_matrix import Tier  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
CORPUS = json.loads(
    (REPO_ROOT / "test" / "fixtures" / "permission_corpus.json").read_text(
        encoding="utf-8"
    )
)["cases"]
_BOTH_BYPASS_SHAPES = (
    "DEVSTATUS_AGENT=1 python3 *",
    "env DEVSTATUS_AGENT=1 python3 *",
    "WORK_TRACKER_AGENT=1 python3 *",
    "env WORK_TRACKER_AGENT=1 python3 *",
)
TARGET_FILES = (
    "claude/settings.json",
    "claude/settings.work.json",
    "opencode/opencode.jsonc",
    "pi/extensions/permission-gate.ts",
    "codex/rules/agent-toolkit.rules",
)
# gen_hooks.compile_hooks reads these too, so a scratch root needs them.
HOOK_FILES = (
    "copilot/hooks/pre-tool-use.json",
    "copilot/hooks/post-tool-use.json",
    "copilot/hooks/session-start.json",
    "copilot/hooks/agent-stop.json",
    "agy/hooks.json",
)


def _scratch_root() -> Path:
    root = Path(tempfile.mkdtemp(prefix="gen-permissions-"))
    for rel in TARGET_FILES + HOOK_FILES:
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, dest)
    return root


def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = gp.main(argv)
    return code, out.getvalue(), err.getvalue()


def _compiled_json(rel: str) -> dict[str, object]:
    return json.loads(gp.compile_permissions(REPO_ROOT)[REPO_ROOT / rel])


class CompileTests(unittest.TestCase):
    def test_compiles_all_targets(self) -> None:
        outputs = gp.compile_permissions(REPO_ROOT)
        self.assertEqual(
            {p.relative_to(REPO_ROOT).as_posix() for p in outputs}, set(TARGET_FILES)
        )

    def test_committed_tree_is_current(self) -> None:
        for path, content in gp.compile_permissions(REPO_ROOT).items():
            self.assertEqual(path.read_text(encoding="utf-8"), content, path)

    def test_claude_rules_match_matrix(self) -> None:
        for rel, target in gp.CLAUDE_TARGETS.items():
            perms = _compiled_json(rel)["permissions"]
            neutral = pm.rules_for(target)
            self.assertEqual(
                perms["allow"], [f"Bash({p})" for p in neutral[Tier.ALLOW]], rel
            )
            self.assertEqual(len(perms["allow"]), 77)
            self.assertEqual(len(perms["ask"]), 18)
            self.assertEqual(len(perms["deny"]), 8)
            for verb in ("grant", "revoke"):
                self.assertIn(
                    "Bash(python3 ~/.agent-toolkit/scripts/herdr_queue_runner.py "
                    f"authority {verb}*)",
                    perms["deny"],
                )
            self.assertIn("Bash(git commit*)", perms["ask"])
            self.assertIn("Bash(git -C * commit*)", perms["ask"])
            self.assertIn("Bash(git difftool*)", perms["ask"])
            self.assertIn("Bash(sort -o *)", perms["ask"])
            self.assertFalse([r for r in perms["allow"] if "-C *" in r], rel)
            self.assertFalse([r for r in perms["allow"] if ":*" in r], rel)

    def test_opencode_bash_order_and_counts(self) -> None:
        bash = _compiled_json("opencode/opencode.jsonc")["permission"]["bash"]
        items = list(bash.items())
        self.assertEqual(items[0], ("*", "ask"))
        verdicts = [v for _, v in items[1:]]
        # allows, then asks, then denies, so last-match-wins gives deny>ask>allow
        self.assertEqual(verdicts, sorted(verdicts, key=["allow", "ask", "deny"].index))
        self.assertEqual(verdicts.count("allow"), 76)
        self.assertEqual(verdicts.count("ask"), 18)
        self.assertEqual(verdicts.count("deny"), 8)
        self.assertEqual(bash["git commit*"], "ask")
        self.assertEqual(bash["git -C * commit*"], "ask")
        self.assertEqual(bash["git difftool*"], "ask")
        self.assertEqual(bash["sort -o *"], "ask")
        self.assertFalse([k for k, v in bash.items() if v == "allow" and "-C *" in k])

    def test_non_permission_keys_untouched(self) -> None:
        for rel in ("claude/settings.json", "claude/settings.work.json"):
            before = json.loads((REPO_ROOT / rel).read_text(encoding="utf-8"))
            after = _compiled_json(rel)
            self.assertEqual(list(before), list(after), rel)
            for key in before:
                if key != "permissions":
                    self.assertEqual(before[key], after[key], f"{rel}:{key}")
        before = json.loads((REPO_ROOT / "opencode/opencode.jsonc").read_text("utf-8"))
        after = _compiled_json("opencode/opencode.jsonc")
        self.assertEqual(
            before["permission"]["external_directory"],
            after["permission"]["external_directory"],
        )
        for key in before:
            if key != "permission":
                self.assertEqual(before[key], after[key], key)

    def test_pi_region_holds_matrix_lists(self) -> None:
        text = (REPO_ROOT / "pi/extensions/permission-gate.ts").read_text("utf-8")
        region = text.split(gp.ANCHOR_BEGIN, 1)[1].split(gp.ANCHOR_END, 1)[0]
        neutral = pm.rules_for("pi")
        for pattern in neutral[Tier.ALLOW] + neutral[Tier.ASK] + neutral[Tier.DENY]:
            self.assertIn(json.dumps(pattern), region)
        self.assertNotIn("dev_status.py *", region)
        self.assertNotIn("work_tracker.py *", region)

    def test_bypass_patterns_never_allowed(self) -> None:
        bash = _compiled_json("opencode/opencode.jsonc")["permission"]["bash"]
        allowed = {k for k, v in bash.items() if v == "allow"}
        self.assertFalse(allowed & set(settings_seed._BYPASS_BASH_PATTERNS))
        for pattern in _BOTH_BYPASS_SHAPES + ("sed -n *", "find *"):
            self.assertIn(pattern, settings_seed._BYPASS_BASH_PATTERNS)


class CorpusTests(unittest.TestCase):
    """The same corpus pi/test/permission-gate.test.ts runs through classify()."""

    def test_claude_rules_verdicts(self) -> None:
        for rel in gp.CLAUDE_TARGETS:
            perms = _compiled_json(rel)["permissions"]
            for case in CORPUS:
                with self.subTest(target=rel, command=case["command"]):
                    self.assertEqual(
                        gp.claude_verdict(perms, case["command"]), case["claude"]
                    )

    def test_opencode_verdicts(self) -> None:
        bash = _compiled_json("opencode/opencode.jsonc")["permission"]["bash"]
        for case in CORPUS:
            with self.subTest(command=case["command"]):
                self.assertEqual(
                    gp.opencode_verdict(bash, case["command"]), case["opencode"]
                )

    def test_opencode_matcher_transcription(self) -> None:
        """Wildcard.match as read from the opencode binary on 2026-09-30."""
        self.assertTrue(gp.opencode_match("ls", "ls *"))
        self.assertTrue(gp.opencode_match("ls -la", "ls *"))
        self.assertFalse(gp.opencode_match("lsof", "ls *"))
        self.assertTrue(gp.opencode_match("lsof", "ls*"))
        self.assertTrue(gp.opencode_match("lx", "l?"))
        self.assertTrue(gp.opencode_match("a\nb", "a*"))

    def test_claude_matcher_trailing_space_star(self) -> None:
        """Docs: a trailing ' *' matches the bare command only as the sole wildcard."""
        self.assertTrue(gp.claude_match("ls", "ls *"))
        self.assertFalse(gp.claude_match("lsof", "ls *"))
        self.assertTrue(gp.claude_match("lsof", "ls*"))
        self.assertTrue(gp.claude_match("npm --help x", "* --help *"))
        self.assertFalse(gp.claude_match("npm --help", "* --help *"))


class CodexEmitterTests(unittest.TestCase):
    """The argv-prefix translation: never broader than the matrix."""

    def setUp(self) -> None:
        self.pairs = gp.codex_rules_for(pm.rules_for("codex"))
        self.decisions = {
            tuple(tokens): decision for tokens, decision in self.pairs
        }

    def test_tokens_translation_table(self) -> None:
        table = {
            "git log*": ["git", "log"],
            "git status*": ["git", "status"],
            "npm install*": ["npm", "install"],
            "ls*": ["ls"],
            "sort *": ["sort"],
            "sort -o *": ["sort", "-o"],
            "git branch --list *": ["git", "branch", "--list"],
            "python3 ~/.agent-toolkit/scripts/work_tracker.py *": [
                "python3",
                "~/.agent-toolkit/scripts/work_tracker.py",
            ],
            "./scripts/bootstrap-worktree.sh*": ["./scripts/bootstrap-worktree.sh"],
        }
        for pattern, tokens in table.items():
            with self.subTest(pattern=pattern):
                self.assertEqual(gp.codex_tokens(pattern), tokens)

    def test_tokens_unrepresentable(self) -> None:
        for pattern in (
            "git -C <dir> log*",
            "git checkout -b * -*f*",
            "git worktree add*-B*",
            "git branch",
            "git branch -v",
            "env",
            "pwd",
        ):
            with self.subTest(pattern=pattern):
                self.assertIsNone(gp.codex_tokens(pattern))

    def test_emitted_tiers_and_counts(self) -> None:
        counts = {
            decision: sum(1 for _, d in self.pairs if d == decision)
            for decision in gp.CODEX_PRECEDENCE
        }
        self.assertEqual(counts, {"allow": 65, "prompt": 3, "forbidden": 8})

    def test_no_dir_dir_token_or_bare_prefix(self) -> None:
        for tokens, _decision in self.pairs:
            self.assertNotIn("<dir>", " ".join(tokens))
        # A bare command's prefix would grant every trailing argument.
        for bare in (("env",), ("pwd",), ("git", "branch")):
            self.assertNotIn(bare, self.decisions)

    def test_unrepresentable_fences_drop_their_allows(self) -> None:
        self.assertNotIn(("git", "checkout", "-b"), self.decisions)
        self.assertNotIn(("git", "worktree", "add"), self.decisions)
        # The representable fences keep theirs.
        self.assertEqual(self.decisions.get(("git", "worktree", "list")), "allow")
        self.assertEqual(self.decisions.get(("sort",)), "allow")
        self.assertEqual(self.decisions.get(("sort", "-o")), "prompt")

    def test_deny_kept_and_wrapped(self) -> None:
        target = "~/.agent-toolkit/scripts/work_tracker.py"
        self.assertEqual(self.decisions.get(("python3", target)), "allow")
        for prefix in (
            ("python3", target, "prune"),
            ("WORK_TRACKER_AGENT=1", "python3", target, "prune"),
            ("env", "WORK_TRACKER_AGENT=1", "python3", target, "prune"),
        ):
            with self.subTest(prefix=prefix):
                self.assertEqual(self.decisions.get(prefix), "forbidden")

    def test_unrepresentable_deny_raises(self) -> None:
        rules = {
            Tier.ALLOW: (
                "python3 ~/.agent-toolkit/scripts/work_tracker.py *",
            ),
            Tier.ASK: (),
            Tier.DENY: ("python3 ~/.agent-toolkit/scripts/work_tracker.py -* -*x",),
        }
        with self.assertRaises(gp.GenerationError):
            gp.codex_rules_for(rules)

    def test_wrapped_fence_equal_to_the_allow_tail_forbids_the_allow(self) -> None:
        # Synthetic overlap: the whole fence is the allow's own tail, so every
        # command the allow grants is the gated one — the allow must not
        # survive as an allow.
        rules = {
            Tier.ALLOW: ("env runner x *",),
            Tier.ASK: (),
            Tier.DENY: ("runner x *",),
        }
        pairs = gp.codex_rules_for(rules)
        same = [d for t, d in pairs if t == ("env", "runner", "x")]
        self.assertEqual(same, ["forbidden"])  # emitted once, at the fence
        self.assertNotIn("allow", [d for _t, d in pairs])

    def test_wildcard_leading_fence_token_drops_the_allow(self) -> None:
        # A fence whose token starts with a wildcard can land anywhere, so it
        # overlaps the allow and the allow must not survive.
        rules = {
            Tier.ALLOW: ("runner read x *",),
            Tier.ASK: ("runner * --force*",),
            Tier.DENY: (),
        }
        self.assertEqual(gp.codex_rules_for(rules), [])

    def test_unrepresentable_fence_shadows_a_wrapped_allow(self) -> None:
        # The same fence behind a wrapper: `env runner read --force` would be
        # granted by the allow, so the allow goes too (a prompt, not an allow).
        rules = {
            Tier.ALLOW: ("env runner read *",),
            Tier.ASK: ("runner * --force*",),
            Tier.DENY: (),
        }
        self.assertEqual(gp.codex_rules_for(rules), [])

    def test_fence_ending_inside_the_allow_drops_its_tail(self) -> None:
        # A representable gate that starts and ends inside a longer allow
        # prefix: forbid the prefix that ends where the gate ends.
        rules = {
            Tier.ALLOW: ("env runner write secret now *",),
            Tier.ASK: (),
            Tier.DENY: ("runner write secret *",),
        }
        pairs = dict(gp.codex_rules_for(rules))
        self.assertEqual(
            pairs.get(("env", "runner", "write", "secret")), "forbidden"
        )
        self.assertEqual(
            gp.codex_verdict(
                list(gp.codex_rules_for(rules)), "env runner write secret now"
            ),
            "deny",
        )

    def test_dir_token_fence_shadows_a_literal_allow(self) -> None:
        # `<dir>` stands for one arbitrary argument, so a literal allow under
        # it overlaps, and the fence has no Codex spelling: drop the allow.
        rules = {
            Tier.ALLOW: ("git -C repo status *",),
            Tier.ASK: ("git -C <dir> commit*",),
            Tier.DENY: (),
        }
        self.assertEqual(gp.codex_rules_for(rules), [])

    def test_representable_fence_keeps_a_wrapped_allow(self) -> None:
        # A representable fence is emitted, and so is its wrapped form: the
        # allow survives for everything else, the gate wins for its subset.
        rules = {
            Tier.ALLOW: ("env runner read *",),
            Tier.ASK: (),
            Tier.DENY: ("runner read secret *",),
        }
        pairs = gp.codex_rules_for(rules)
        decisions = {
            tokens: [d for t, d in pairs if t == tokens]
            for tokens in dict(pairs)
        }
        self.assertEqual(decisions[("env", "runner", "read")], ["allow"])
        self.assertEqual(decisions[("runner", "read", "secret")], ["forbidden"])
        self.assertEqual(
            decisions[("env", "runner", "read", "secret")], ["forbidden"]
        )

    def test_output_shape_is_one_rule_per_line(self) -> None:
        seed = (REPO_ROOT / gp.CODEX_SEED).read_text(encoding="utf-8")
        rules = [line for line in seed.splitlines() if line.startswith("prefix_rule(")]
        self.assertEqual(len(rules), 76)
        for line in rules:
            self.assertRegex(
                line,
                r'^prefix_rule\(pattern=\[.+, decision="(allow|prompt|forbidden)"\)$',
            )
        for section in ("# allow", "# prompt", "# forbidden"):
            self.assertIn(section, seed)

    def test_home_expansion_survives_a_delimiter_inside_a_literal(self) -> None:
        # A pattern whose path contains the field separator must still parse:
        # the split takes the last ", decision=", never one inside the literal.
        seed = (
            'prefix_rule(pattern=["runner", "~/a, decision=b"], '
            'decision="allow")\n'
        )
        expanded = gp.expand_codex_paths(seed, Path("/home/u"))
        expected = (
            'prefix_rule(pattern=["runner", "'
            + "/home/u/a, decision=b"
            + '"], '
            + 'decision="allow")\n'
        )
        self.assertEqual(expanded, expected)

    def test_home_expansion_rewrites_only_rule_literals(self) -> None:
        seed = (REPO_ROOT / gp.CODEX_SEED).read_text(encoding="utf-8")
        home = Path('/tmp/home with "quotes" and \\ backslash')
        expanded = gp.expand_codex_paths(seed, home)
        self.assertIn('# Generated by agent-scripts/gen_permissions.py', expanded)
        self.assertIn("the seeding machine's home substituted", expanded)
        self.assertNotIn("'" + str(home) + "'", expanded)
        expanded_rules = [line for line in expanded.splitlines() if line.startswith("prefix_rule(")]
        self.assertEqual(len(expanded_rules), 76)
        for line in expanded_rules:
            self.assertNotIn("~/.", line)
            # Each pattern list must still parse as Python/Starlark literals.
            literal = line[len("prefix_rule(pattern=") : line.index(", decision=")]
            tokens = ast.literal_eval(literal)
            self.assertIsInstance(tokens, list)
            self.assertTrue(all(isinstance(token, str) for token in tokens))
        self.assertIn(json.dumps(str(home))[1:-1], expanded)


def _pairs_from_seed_text(text: str) -> list[tuple[tuple[str, ...], str]]:
    """Parse a rendered rules file back into (prefix, decision) pairs."""
    pairs: list[tuple[tuple[str, ...], str]] = []
    for line in text.splitlines():
        if not line.startswith("prefix_rule(pattern="):
            continue
        literal = line[len("prefix_rule(pattern=") : line.index(", decision=")]
        decision = line.rsplit('decision="', 1)[1][:-2]
        pairs.append((tuple(json.loads(literal)), decision))
    return pairs


class CodexVerdictTests(unittest.TestCase):
    """Emitted policy vs. the matrix, through the argv-prefix model.

    ``self.pairs`` comes from the *committed seed text*, so a change to a token
    or a decision in what actually ships is caught here, not only in the
    renderer's in-memory pairs.
    """

    def setUp(self) -> None:
        seed = (REPO_ROOT / gp.CODEX_SEED).read_text(encoding="utf-8")
        self.seed_text = seed
        self.pairs = _pairs_from_seed_text(seed)
        self.claude = _compiled_json("claude/settings.json")["permissions"]

    def test_every_allow_prefix_is_allowed(self) -> None:
        for tokens, decision in self.pairs:
            if decision != "allow":
                continue
            with self.subTest(tokens=tokens):
                self.assertEqual(gp.codex_verdict(self.pairs, " ".join(tokens)), "allow")

    def test_every_fence_fires(self) -> None:
        expected = {"prompt": "ask", "forbidden": "deny"}
        for tokens, decision in self.pairs:
            if decision == "allow":
                continue
            with self.subTest(tokens=tokens):
                verdict = gp.codex_verdict(self.pairs, " ".join(tokens) + " x")
                self.assertEqual(verdict, expected[decision])

    def test_ci_status_prefix_tracked_and_expanded(self) -> None:
        home = "/home/u"
        expanded = _pairs_from_seed_text(
            gp.expand_codex_paths(self.seed_text, Path(home))
        )
        for pairs in (self.pairs, expanded):
            prefix = (
                "~/.agent-toolkit/scripts/ci_status.py"
                if pairs is self.pairs
                else f"{home}/.agent-toolkit/scripts/ci_status.py"
            )
            allowed = (
                f"python3 {prefix}",
                f"python3 {prefix} --repo /repo --branch main",
                f'python3 {prefix} --repo "/repo with spaces"',
            )
            neighbor = f"python3 {prefix}2 --repo /repo"
            for command in allowed:
                with self.subTest(command=command):
                    self.assertEqual(gp.codex_verdict(pairs, command), "allow")
            with self.subTest(command=neighbor):
                self.assertNotEqual(gp.codex_verdict(pairs, neighbor), "allow")

    def test_dangerous_corpus_commands_are_not_allowed(self) -> None:
        home = "/home/u"
        raw = [
            "git branch -D x",
            "git worktree add -B topic ../wt",
            "git checkout -b foo -f",
            "git -C r reset",
            "sort -o out in",
            "git difftool -y -x sh",
            "python3 ~/.agent-toolkit/scripts/work_tracker.py prune",
            "WORK_TRACKER_AGENT=1 python3 ~/.agent-toolkit/scripts/work_tracker.py prune",
            "env WORK_TRACKER_AGENT=1 python3 "
            "~/.agent-toolkit/scripts/work_tracker.py prune",
        ]
        for command in raw:
            with self.subTest(command=command):
                self.assertNotEqual(gp.claude_verdict(self.claude, command), "allow")
                self.assertNotEqual(gp.codex_verdict(self.pairs, command), "allow")
        # Same check on the shapes the live copy actually carries: the tracked
        # seed is passed through the same transform the installer applies.
        seed_text = (REPO_ROOT / gp.CODEX_SEED).read_text(encoding="utf-8")
        expanded = _pairs_from_seed_text(gp.expand_codex_paths(seed_text, Path(home)))
        for command in (
            f"python3 {home}/.agent-toolkit/scripts/work_tracker.py prune",
            f"python3 {home}/.agent-toolkit/scripts/work_tracker.py show 1",
        ):
            with self.subTest(command=command):
                verdict = gp.codex_verdict(expanded, command)
                expected = "deny" if command.endswith("prune") else "allow"
                self.assertEqual(verdict, expected)


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = _scratch_root()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_check_exits_0_on_current_tree(self) -> None:
        code, _, err = _run(["--check", "--repo-root", str(REPO_ROOT)])
        self.assertEqual(code, 0, err)

    def test_check_exits_1_on_each_stale_target(self) -> None:
        for rel in TARGET_FILES:
            with self.subTest(rel=rel):
                path = self.root / rel
                original = path.read_text(encoding="utf-8")
                if rel.endswith(".ts"):
                    stale = original.replace('"pwd",', '"pwdx",', 1)
                elif rel.endswith(".rules"):
                    stale = original.replace(
                        'pattern=["git", "status"]', 'pattern=["git", "statusx"]', 1
                    )
                else:
                    stale = original.replace('"ask"', '"allow"', 1).replace(
                        "git commit*", "git commitx*", 1
                    )
                self.assertNotEqual(stale, original)
                path.write_text(stale, encoding="utf-8")
                code, _, err = _run(["--check", "--repo-root", str(self.root)])
                self.assertEqual(code, 1)
                self.assertIn(rel, err)
                path.write_text(original, encoding="utf-8")

    def test_write_then_check_is_idempotent(self) -> None:
        path = self.root / "claude/settings.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["permissions"]["allow"] = []
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(_run(["--repo-root", str(self.root)])[0], 0)
        self.assertEqual(_run(["--check", "--repo-root", str(self.root)])[0], 0)
        self.assertEqual(_run(["--repo-root", str(self.root)])[0], 0)
        self.assertEqual(_run(["--check", "--repo-root", str(self.root)])[0], 0)

    def test_composes_with_gen_hooks_in_both_orders(self) -> None:
        claude = [self.root / rel for rel in gp.CLAUDE_TARGETS]
        # gen_permissions first, then gen_hooks output must be unchanged
        _run(["--repo-root", str(self.root)])
        for path, content in gen_hooks.compile_hooks(self.root).items():
            if path in claude:
                self.assertEqual(path.read_text(encoding="utf-8"), content, path)
        # gen_hooks writing first must leave gen_permissions --check green
        for path, content in gen_hooks.compile_hooks(self.root).items():
            path.write_text(content, encoding="utf-8")
        self.assertEqual(_run(["--check", "--repo-root", str(self.root)])[0], 0)

    def test_missing_anchor_exits_2_without_writing(self) -> None:
        pi = self.root / "pi/extensions/permission-gate.ts"
        pi.write_text(
            pi.read_text(encoding="utf-8").replace(gp.ANCHOR_END, "// gone"),
            encoding="utf-8",
        )
        settings = self.root / "claude/settings.json"
        settings.write_text(
            settings.read_text(encoding="utf-8").replace("git commit*", "x"),
            encoding="utf-8",
        )
        before = settings.read_text(encoding="utf-8")
        code, _, err = _run(["--repo-root", str(self.root)])
        self.assertEqual(code, 2)
        self.assertIn("permission-gate.ts", err)
        self.assertEqual(settings.read_text(encoding="utf-8"), before)

    def test_duplicate_anchor_exits_2(self) -> None:
        pi = self.root / "pi/extensions/permission-gate.ts"
        pi.write_text(
            pi.read_text(encoding="utf-8") + "\n" + gp.ANCHOR_BEGIN + "\n",
            encoding="utf-8",
        )
        self.assertEqual(_run(["--check", "--repo-root", str(self.root)])[0], 2)

    def test_jsonc_comment_exits_2(self) -> None:
        oc = self.root / "opencode/opencode.jsonc"
        oc.write_text("// note\n" + oc.read_text(encoding="utf-8"), encoding="utf-8")
        code, _, err = _run(["--repo-root", str(self.root)])
        self.assertEqual(code, 2)
        self.assertIn("opencode.jsonc", err)

    def test_stdout_writes_nothing(self) -> None:
        settings = self.root / "claude/settings.json"
        settings.write_text("{}\n", encoding="utf-8")
        code, out, _ = _run(["--stdout", "--repo-root", str(self.root)])
        self.assertEqual(code, 0)
        self.assertIn("claude/settings.json", out)
        self.assertIn("codex/rules/agent-toolkit.rules", out)
        self.assertEqual(settings.read_text(encoding="utf-8"), "{}\n")

    def test_check_flags_a_crlf_only_change(self) -> None:
        path = self.root / gp.CODEX_SEED
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
        code, _, err = _run(["--check", "--repo-root", str(self.root)])
        self.assertEqual(code, 1)
        self.assertIn("codex/rules/agent-toolkit.rules", err)

    def test_rewrite_repairs_a_crlf_seed(self) -> None:
        path = self.root / gp.CODEX_SEED
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
        self.assertEqual(_run(["--repo-root", str(self.root)])[0], 0)
        self.assertEqual(_run(["--check", "--repo-root", str(self.root)])[0], 0)
        self.assertNotIn(b"\r\n", path.read_bytes())

    def test_check_flags_a_missing_codex_seed(self) -> None:
        (self.root / gp.CODEX_SEED).unlink()
        code, _, err = _run(["--check", "--repo-root", str(self.root)])
        self.assertEqual(code, 1)
        self.assertIn("codex/rules/agent-toolkit.rules", err)

    def test_rewrite_bootstraps_a_missing_codex_seed(self) -> None:
        path = self.root / gp.CODEX_SEED
        path.unlink()
        self.assertEqual(_run(["--repo-root", str(self.root)])[0], 0)
        self.assertEqual(
            path.read_text(encoding="utf-8"),
            (REPO_ROOT / gp.CODEX_SEED).read_text(encoding="utf-8"),
        )
        self.assertEqual(_run(["--check", "--repo-root", str(self.root)])[0], 0)


class AuditLiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="gen-permissions-home-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        outputs = gp.compile_permissions(REPO_ROOT)
        self.claude_live = self.home / ".claude" / "settings.json"
        self.opencode_live = self.home / ".config" / "opencode" / "opencode.jsonc"
        self.claude_live.parent.mkdir(parents=True)
        self.opencode_live.parent.mkdir(parents=True)
        self.claude_live.write_text(outputs[REPO_ROOT / "claude/settings.json"])
        self.opencode_live.write_text(outputs[REPO_ROOT / "opencode/opencode.jsonc"])
        self.local = self.home / ".claude" / "settings.local.json"
        self.local.write_text('{"permissions": {"allow": ["Bash(rm *)"]}}\n')
        self.codex_live = self.home / ".codex" / "rules" / "agent-toolkit.rules"
        self.codex_live.parent.mkdir(parents=True)
        self.codex_live.write_text(
            gp.expand_codex_paths(outputs[REPO_ROOT / gp.CODEX_SEED], self.home)
        )

    def _audit(self) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = gp.main(
                ["--audit-live", "--repo-root", str(REPO_ROOT), "--home", str(self.home)]
            )
        return code, out.getvalue()

    def test_matching_live_files_exit_0(self) -> None:
        code, out = self._audit()
        self.assertEqual(code, 0, out)

    def test_live_only_allow_is_reported(self) -> None:
        data = json.loads(self.opencode_live.read_text())
        data["permission"]["bash"]["DEVSTATUS_AGENT=1 python3 *"] = "allow"
        self.opencode_live.write_text(json.dumps(data, indent=2))
        code, out = self._audit()
        self.assertEqual(code, 1)
        self.assertIn("DEVSTATUS_AGENT=1 python3 *", out)

    def test_wrong_order_is_reported(self) -> None:
        data = json.loads(self.opencode_live.read_text())
        bash = data["permission"]["bash"]
        commit = bash.pop("git commit*")
        data["permission"]["bash"] = {"git commit*": commit, **bash}
        self.opencode_live.write_text(json.dumps(data, indent=2))
        code, out = self._audit()
        self.assertEqual(code, 1)
        self.assertIn("order", out)

    def test_claude_extra_and_missing_reported(self) -> None:
        data = json.loads(self.claude_live.read_text())
        data["permissions"]["allow"].append("Bash(git push *)")
        data["permissions"]["deny"] = []
        self.claude_live.write_text(json.dumps(data, indent=2))
        code, out = self._audit()
        self.assertEqual(code, 1)
        self.assertIn("Bash(git push *)", out)
        self.assertIn("prune", out)

    @pytest.mark.regression(
        "audit-live-reports-clean-on-wrong-typed-permissions",
        "AssertionError: 0 != 1",
    )
    def test_wrong_typed_permission_sections_are_drift(self) -> None:
        data = json.loads(self.opencode_live.read_text())
        data["permission"]["bash"] = []
        self.opencode_live.write_text(json.dumps(data, indent=2))
        code, out = self._audit()
        self.assertEqual(code, 1, out)
        self.opencode_live.write_text(
            gp.compile_permissions(REPO_ROOT)[REPO_ROOT / "opencode/opencode.jsonc"]
        )
        data = json.loads(self.claude_live.read_text())
        data["permissions"] = ["Bash(rm *)"]
        self.claude_live.write_text(json.dumps(data, indent=2))
        code, out = self._audit()
        self.assertEqual(code, 1, out)

    @pytest.mark.regression(
        "audit-live-crashes-on-non-string-tier-entries",
        "TypeError: cannot use 'dict' as a set element (unhashable type: 'dict')",
    )
    def test_malformed_tier_entries_are_drift_not_crash(self) -> None:
        # A wrongly-typed element *inside* a tier list (dict instead of
        # string) must be reported as drift, not blow up the read-only
        # audit with an unhashable-type TypeError.
        data = json.loads(self.claude_live.read_text())
        data["permissions"]["allow"] = [{"rule": "Bash(ls *)"}]
        self.claude_live.write_text(json.dumps(data, indent=2))
        code, out = self._audit()
        self.assertEqual(code, 1, out)
        self.assertIn("non-string", out)

    def test_work_profile_compares_against_work_seed(self) -> None:
        marker = self.home / ".local" / "state" / "agent-toolkit" / "profile"
        marker.parent.mkdir(parents=True)
        marker.write_text("work\n")
        code, out = self._audit()
        self.assertEqual(code, 0, out)
        self.assertIn("claude-work", out)

    def test_missing_live_file_is_skipped(self) -> None:
        self.opencode_live.unlink()
        code, out = self._audit()
        self.assertEqual(code, 0, out)
        self.assertIn("skipped", out)

    def test_audit_never_writes_and_ignores_settings_local(self) -> None:
        stamps = {
            p: (p.read_bytes(), p.stat().st_mtime_ns)
            for p in (
                self.claude_live,
                self.opencode_live,
                self.local,
                self.codex_live,
            )
        }
        self._audit()
        for path, stamp in stamps.items():
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), stamp)

    def test_codex_missing_file_is_skipped(self) -> None:
        self.codex_live.unlink()
        code, out = self._audit()
        self.assertEqual(code, 0, out)
        self.assertIn("Codex", out)
        self.assertIn("not present — skipped", out)

    def test_codex_matching_file_reports_match(self) -> None:
        code, out = self._audit()
        self.assertEqual(code, 0, out)
        self.assertIn("matches the seed (76 rules)", out)

    def test_codex_stale_file_is_drift(self) -> None:
        self.codex_live.write_text(
            self.codex_live.read_text().replace(
                'prefix_rule(pattern=["git", "status"], decision="allow")\n', ""
            )
        )
        code, out = self._audit()
        self.assertEqual(code, 1)
        self.assertIn("75 live vs 76 seed rules", out)

    def test_codex_symlinked_file_is_never_a_match(self) -> None:
        # Codex ignores symlinked .rules files, so a link that reads back
        # identically must not be reported as matching.
        expanded = gp.expand_codex_paths(
            (REPO_ROOT / gp.CODEX_SEED).read_text(encoding="utf-8"), self.home
        )
        elsewhere = self.home / "agent-toolkit-copy.rules"
        elsewhere.write_text(expanded, encoding="utf-8")
        self.codex_live.unlink()
        self.codex_live.symlink_to(elsewhere)
        code, out = self._audit()
        self.assertEqual(code, 1, out)
        self.assertIn("symlinked", out)

    def test_codex_path_that_is_not_a_file_is_drift(self) -> None:
        self.codex_live.unlink()
        self.codex_live.mkdir()
        code, out = self._audit()
        self.assertEqual(code, 1, out)
        self.assertIn("not a regular file", out)

    def test_codex_unreadable_file_is_drift(self) -> None:
        self.codex_live.unlink()
        self.codex_live.write_bytes(b"\xff\xfe not utf-8")
        code, out = self._audit()
        self.assertEqual(code, 1)
        self.assertIn("unreadable", out)


if __name__ == "__main__":
    test_bootstrap.run_unittest_main(verbosity=2)
