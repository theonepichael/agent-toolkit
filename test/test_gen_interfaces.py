#!/usr/bin/env python3
"""Tests for gen_interfaces.py. Run with: python3 test_gen_interfaces.py

Exercises the extraction layer against small synthetic modules parsed with
`ast`, rather than asserting on INTERFACES.md's byte output — the document's
wording changes far more often than the facts pulled out of the source. Two
end-to-end tests are the exception: one parses the repo's real work_tracker.py
(the module whose interface the hand-written INTERFACES.md got wrong), and one
asserts the committed INTERFACES.md is what the generator currently produces,
so a forgotten regeneration fails the suite instead of drifting quietly.

Nothing here imports or executes a harness module; every fixture is a string
parsed with ast.parse, exactly as the generator does it.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))
import test_bootstrap  # noqa: E402
from pytest_shim import pytest
import gen_interfaces as gi

REPO_ROOT = Path(__file__).resolve().parents[1]


def parse(source: str) -> ast.Module:
    """Parse a dedented source fixture."""
    return ast.parse(textwrap.dedent(source))


def cli_of(source: str) -> gi.CliSpec:
    """Extract the CLI spec from a source fixture, failing if there is none."""
    tree = parse(source)
    spec = gi.extract_cli(tree, gi.first_paragraph(ast.get_docstring(tree)))
    assert spec is not None, "fixture was expected to define an argparse CLI"
    return spec


def subcommand(spec: gi.CliSpec, name: str) -> gi.Subcommand:
    """Return the subcommand with the given space-joined name."""
    for candidate in spec.subcommands:
        if candidate.name == name:
            return candidate
    raise AssertionError(
        f"no subcommand {name!r} in {[s.name for s in spec.subcommands]}"
    )


def states_of(source: str) -> tuple[list[gi.DeclaredState], str | None]:
    """Extract declared failure states from a source fixture."""
    return gi.extract_declared_states(parse(source))


class GeneratorDeclarationTests(unittest.TestCase):
    def test_generator_states_and_exit_codes_are_extractable(self) -> None:
        links = gi.load_link_table(REPO_ROOT)
        for name in (
            "gen_interfaces", "gen_skills", "gen_adversarial_review", "gen_hooks",
            "gen_permissions", "gen_keybinds", "gen_shell_completion",
        ):
            with self.subTest(name=name):
                module = gi.analyze_module(REPO_ROOT / "agent-scripts" / f"{name}.py", REPO_ROOT, set(), links)
                self.assertIsNone(module.declared_states_error)
                self.assertTrue(module.declared_states)
                self.assertIn(1, module.exit_codes)
                self.assertIn(2, module.exit_codes)
                if name == "gen_interfaces":
                    self.assertIn(3, module.exit_codes)


class TextHelperTests(unittest.TestCase):
    def test_first_paragraph_collapses_only_the_first_block(self) -> None:
        text = "line one\nline two\n\nsecond paragraph"
        self.assertEqual(gi.first_paragraph(text), "line one line two")

    def test_first_paragraph_of_nothing_is_empty(self) -> None:
        self.assertEqual(gi.first_paragraph(None), "")
        self.assertEqual(gi.first_paragraph("   "), "")

    def test_first_sentence_stops_at_terminal_punctuation(self) -> None:
        self.assertEqual(
            gi.first_sentence("Do the thing. Then do another thing."),
            "Do the thing.",
        )

    def test_first_sentence_without_punctuation_returns_whole_line(self) -> None:
        self.assertEqual(gi.first_sentence("no full stop here"), "no full stop here")

    def test_first_sentence_of_nothing_is_none(self) -> None:
        self.assertIsNone(gi.first_sentence(""))


class LiteralResolutionTests(unittest.TestCase):
    def resolve(self, expression: str, **bindings: str) -> str | None:
        node = ast.parse(expression, mode="eval").body
        return gi.literal_str(node, bindings)

    def test_plain_string(self) -> None:
        self.assertEqual(self.resolve("'hello'"), "hello")

    def test_bound_name(self) -> None:
        self.assertEqual(self.resolve("target", target="id"), "id")

    def test_unbound_name_is_unresolvable(self) -> None:
        self.assertIsNone(self.resolve("target"))

    def test_fstring_substitutes_bindings(self) -> None:
        self.assertEqual(
            self.resolve("f'required when <{name}> is numeric'", name="old_slug"),
            "required when <old_slug> is numeric",
        )

    def test_fstring_with_unresolvable_hole_is_unresolvable(self) -> None:
        self.assertIsNone(self.resolve("f'value is {compute()}'"))

    def test_concatenated_literals(self) -> None:
        self.assertEqual(self.resolve("'left ' + 'right'"), "left right")

    def test_runtime_call_is_unresolvable(self) -> None:
        self.assertIsNone(self.resolve("','.join(NAMES)"))

    def test_literal_sequence_of_constants(self) -> None:
        node = ast.parse("['a', 'b']", mode="eval").body
        self.assertEqual(gi.literal_sequence(node), ["a", "b"])

    def test_literal_sequence_of_a_call_is_none(self) -> None:
        node = ast.parse("sorted(VALID)", mode="eval").body
        self.assertIsNone(gi.literal_sequence(node))


class ArgumentRenderingTests(unittest.TestCase):
    def build(self, call_source: str, **bindings: str) -> gi.CliArgument:
        node = ast.parse(call_source, mode="eval").body
        assert isinstance(node, ast.Call)
        argument = gi.build_argument(node, bindings)
        assert argument is not None
        return argument

    def test_positional_uses_metavar_verbatim(self) -> None:
        argument = self.build("p.add_argument('id', metavar='<slug|N>')")
        self.assertEqual(argument.usage, "<slug|N>")
        self.assertEqual(argument.label, "id")

    def test_positional_without_metavar_is_angle_bracketed(self) -> None:
        self.assertEqual(self.build("p.add_argument('path')").usage, "<path>")

    def test_optional_positional_is_square_bracketed(self) -> None:
        argument = self.build("p.add_argument('decision_id', nargs='?')")
        self.assertEqual(argument.usage, "[<decision_id>]")

    def test_store_true_flag_takes_no_value(self) -> None:
        argument = self.build("p.add_argument('--apply', action='store_true')")
        self.assertEqual(argument.usage, "[--apply]")

    def test_required_flag_is_not_bracketed_and_is_noted(self) -> None:
        argument = self.build(
            "p.add_argument('--force', action='store_true', required=True)"
        )
        self.assertEqual(argument.usage, "--force")
        self.assertIn("required", argument.notes)

    def test_flag_value_falls_back_to_uppercased_dest(self) -> None:
        argument = self.build("p.add_argument('--focus-file', default=None)")
        self.assertEqual(argument.usage, "[--focus-file <FOCUS_FILE>]")

    def test_short_and_long_names_are_both_labelled(self) -> None:
        argument = self.build("p.add_argument('--session', '-s', default=None)")
        self.assertEqual(argument.label, "--session/-s")
        self.assertTrue(argument.usage.startswith("[--session"))

    def test_literal_choices_are_listed(self) -> None:
        argument = self.build("p.add_argument('--mode', choices=['a', 'b'])")
        self.assertIn("choices: a, b", argument.notes)

    def test_runtime_choices_are_flagged_not_guessed(self) -> None:
        argument = self.build("p.add_argument('--status', choices=sorted(VALID))")
        self.assertIn("choices computed at runtime", argument.notes)

    def test_non_none_default_is_noted(self) -> None:
        argument = self.build("p.add_argument('--retries', type=int, default=3)")
        self.assertIn("default: 3", argument.notes)

    def test_none_default_is_not_noted(self) -> None:
        argument = self.build("p.add_argument('--host', default=None)")
        self.assertEqual(argument.notes, [])

    def test_help_is_captured(self) -> None:
        argument = self.build("p.add_argument('--x', help='do the thing')")
        self.assertEqual(argument.help_text, "do the thing")


CLI_FIXTURE = """
    \"\"\"fixture.py — a small CLI.\"\"\"

    import argparse


    def _add_id_arg(parser, name="id"):
        parser.add_argument(name, metavar="<slug|N>")


    def _add_if_rev_arg(parser, id_name="id"):
        parser.add_argument(
            "--if-rev", type=int, default=None, metavar="<N>",
            help=f"required when <{id_name}> is numeric",
        )


    def main():
        parser = argparse.ArgumentParser(description="a small CLI")
        parser.add_argument("--verbose", action="store_true", help="be loud")
        sub = parser.add_subparsers(dest="cmd")

        sub.add_parser("render", help="render it")

        p = sub.add_parser("show", help="show one")
        _add_id_arg(p)

        p = sub.add_parser("rename", help="rename one")
        _add_id_arg(p, "old_slug")
        p.add_argument("new_slug")
        _add_if_rev_arg(p, "old_slug")

        nested = sub.add_parser("pending", help="nested group")
        nested_sub = nested.add_subparsers(dest="pending_cmd")
        nested_sub.add_parser("list", help="list them")
        q = nested_sub.add_parser("update", help="patch one")
        _add_id_arg(q)
"""


class CliExtractionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.spec = cli_of(CLI_FIXTURE)

    def test_root_description_and_global_option(self) -> None:
        self.assertEqual(self.spec.description, "a small CLI")
        self.assertEqual([o.label for o in self.spec.options], ["--verbose"])

    def test_all_subcommands_are_found_in_source_order(self) -> None:
        self.assertEqual(
            [s.name for s in self.spec.subcommands],
            ["render", "show", "rename", "pending", "pending list", "pending update"],
        )

    def test_bare_add_parser_without_assignment_is_registered(self) -> None:
        self.assertEqual(subcommand(self.spec, "render").help_text, "render it")

    def test_helper_added_arguments_are_attributed_to_the_caller(self) -> None:
        show = subcommand(self.spec, "show")
        self.assertEqual([a.usage for a in show.arguments], ["<slug|N>"])

    def test_helper_call_site_overrides_parameter_default(self) -> None:
        rename = subcommand(self.spec, "rename")
        if_rev = next(a for a in rename.arguments if a.label == "--if-rev")
        self.assertEqual(if_rev.help_text, "required when <old_slug> is numeric")

    def test_helper_default_is_used_when_call_site_omits_it(self) -> None:
        update = subcommand(self.spec, "pending update")
        self.assertEqual([a.usage for a in update.arguments], ["<slug|N>"])

    def test_argument_order_follows_source_order(self) -> None:
        rename = subcommand(self.spec, "rename")
        self.assertEqual(
            [a.usage for a in rename.arguments],
            ["<slug|N>", "<new_slug>", "[--if-rev <N>]"],
        )

    def test_nested_subparsers_get_a_joined_path(self) -> None:
        self.assertEqual(
            subcommand(self.spec, "pending list").path, ("pending", "list")
        )

    def test_description_can_come_from_the_module_docstring(self) -> None:
        spec = cli_of(
            """
            \"\"\"fixture docstring.\"\"\"

            import argparse


            def main():
                parser = argparse.ArgumentParser(description=__doc__)
            """
        )
        self.assertEqual(spec.description, "fixture docstring.")

    def test_module_without_argparse_has_no_cli(self) -> None:
        tree = parse("def helper():\n    return 1\n")
        self.assertIsNone(gi.extract_cli(tree, ""))

    def test_argument_parser_subclass_is_recognised(self) -> None:
        spec = cli_of(
            """
            import argparse


            class _Parser(argparse.ArgumentParser):
                pass


            def parse_args(argv):
                parser = _Parser(add_help=False)
                parser.add_argument("--profile", default="personal")
            """
        )
        self.assertEqual([o.label for o in spec.options], ["--profile"])
        self.assertIn("default: personal", spec.options[0].notes)

    @pytest.mark.regression(
        "gen-interfaces-skips-mutually-exclusive-group-args",
        "AssertionError: Lists differ: [] != ['--check', '--fix']",
    )
    def test_mutually_exclusive_group_arguments_are_extracted(self) -> None:
        # gen_permissions.py's mode flags (--check/--stdout/--audit-live) live
        # on add_mutually_exclusive_group(); the group's add_argument calls
        # must land on the parser's option list like any other.
        spec = cli_of(
            """
            import argparse


            def main(argv=None):
                parser = argparse.ArgumentParser(description="Tool.")
                mode = parser.add_mutually_exclusive_group()
                mode.add_argument("--check", action="store_true")
                mode.add_argument("--fix", action="store_true")
            """
        )
        self.assertEqual(
            sorted(o.label for o in spec.options), ["--check", "--fix"]
        )

    def test_nested_helper_body_is_not_walked_as_caller_statements(self) -> None:
        # `add_flag`'s parameter is also named `p`; without skipping nested
        # function bodies its argument would land on whatever `p` points at.
        spec = cli_of(
            """
            import argparse


            def main():
                parser = argparse.ArgumentParser()
                sub = parser.add_subparsers()

                def add_flag(p):
                    p.add_argument("--session", help="which session")

                p = sub.add_parser("first")
                p = sub.add_parser("second")
                add_flag(p)
            """
        )
        self.assertEqual(subcommand(spec, "first").arguments, [])
        self.assertEqual(
            [a.label for a in subcommand(spec, "second").arguments], ["--session"]
        )


HANDLER_FIXTURE = """
    \"\"\"fixture.py — a small CLI with real handlers.\"\"\"

    import argparse


    def main():
        parser = argparse.ArgumentParser(description="a small CLI")
        sub = parser.add_subparsers(dest="cmd")

        sub.add_parser("render", help="render it")
        sub.add_parser("show", help="show one")

        nested = sub.add_parser("pending", help="nested group")
        nested_sub = nested.add_subparsers(dest="pending_cmd")
        nested_sub.add_parser("list", help="list them")
        nested_sub.add_parser("update", help="patch one")

        oos = sub.add_parser("out-of-scope", help="rejected concepts")
        oos_sub = oos.add_subparsers(dest="oos_cmd")
        oos_sub.add_parser("add", help="record one")

        sub.add_parser("broken", help="has no matching handler")


    def cmd_render(args):
        \"\"\"Render the thing.\"\"\"


    def cmd_show(args):
        pass


    def cmd_pending_list(args):
        \"\"\"List pending items.\"\"\"


    def cmd_pending_update(args):
        \"\"\"Patch one pending item.\"\"\"


    def cmd_out_of_scope_add(args):
        \"\"\"Record a rejected concept.\"\"\"
"""

FLAT_HANDLER_FIXTURE = """
    \"\"\"flat.py — a bare top-level-flags CLI, no subcommands.\"\"\"

    import argparse


    def main():
        parser = argparse.ArgumentParser(description="a flat CLI")
        parser.add_argument("--verbose", action="store_true")
"""

CONVERTED_FIXTURE = """
    import failure_contract


    class Outcome(StrEnum):
        GOOD = "good"
        BAD = "bad"
        INTERRUPTED = "interrupted"
        UNCLASSIFIED = "unclassified"


    _ADVICE = {
        Outcome.GOOD: "nothing",
        Outcome.BAD: "fix",
        Outcome.INTERRUPTED: "rerun",
        Outcome.UNCLASSIFIED: "report",
    }
    _FALLBACK = frozenset({Outcome.BAD})


    def _run():
        pass


    def main():
        failure_contract.run_command(
            "fixture", _run, advice=_ADVICE, fallback_states=_FALLBACK
        )
"""


class HandlerMatchingTests(unittest.TestCase):
    """Leaf-vs-group handler docstring matching (contract-fingerprint feature)."""

    def setUp(self) -> None:
        self.tree = parse(HANDLER_FIXTURE)
        self.cli = cli_of(HANDLER_FIXTURE)

    def test_leaf_subcommand_paths_excludes_group_nodes(self) -> None:
        leaves = gi.leaf_subcommand_paths(self.cli.subcommands)
        self.assertNotIn(("pending",), leaves)
        self.assertNotIn(("out-of-scope",), leaves)
        self.assertIn(("render",), leaves)
        self.assertIn(("pending", "list"), leaves)
        self.assertIn(("pending", "update"), leaves)
        self.assertIn(("out-of-scope", "add"), leaves)
        self.assertIn(("broken",), leaves)

    def test_top_level_leaf_handler_is_matched(self) -> None:
        docstrings, unmatched = gi.match_leaf_handlers(self.tree, self.cli)
        self.assertEqual(docstrings[("render",)], "Render the thing.")
        self.assertEqual(unmatched, [("broken",)])

    def test_leaf_handler_with_no_docstring_is_empty_not_unmatched(self) -> None:
        docstrings, unmatched = gi.match_leaf_handlers(self.tree, self.cli)
        self.assertEqual(docstrings[("show",)], "")
        self.assertNotIn(("show",), unmatched)

    def test_group_node_contributes_no_docstring_and_is_never_unmatched(self) -> None:
        docstrings, unmatched = gi.match_leaf_handlers(self.tree, self.cli)
        self.assertNotIn(("pending",), docstrings)
        self.assertNotIn(("pending",), unmatched)
        self.assertNotIn(("out-of-scope",), docstrings)
        self.assertNotIn(("out-of-scope",), unmatched)

    def test_nested_leaf_handler_is_matched_by_joined_path(self) -> None:
        docstrings, _ = gi.match_leaf_handlers(self.tree, self.cli)
        self.assertEqual(docstrings[("pending", "list")], "List pending items.")
        self.assertEqual(docstrings[("pending", "update")], "Patch one pending item.")

    def test_hyphenated_path_segment_normalizes_to_underscore(self) -> None:
        docstrings, unmatched = gi.match_leaf_handlers(self.tree, self.cli)
        self.assertEqual(
            docstrings[("out-of-scope", "add")], "Record a rejected concept."
        )
        self.assertNotIn(("out-of-scope", "add"), unmatched)

    def test_unmatched_leaf_is_reported_not_silently_dropped(self) -> None:
        docstrings, unmatched = gi.match_leaf_handlers(self.tree, self.cli)
        self.assertEqual(unmatched, [("broken",)])
        self.assertNotIn(("broken",), docstrings)

    def test_real_repo_scripts_have_zero_unmatched_leaf_handlers(self) -> None:
        """Empirical check behind the spec's design: every leaf subcommand
        across the 4 in-scope scripts resolves to a real cmd_<path> handler."""
        for name in ("work_tracker.py", "grill.py", "adversarial_review.py", "standup.py"):
            _, source = gi.resolve_script_source(REPO_ROOT / gi.SCRIPTS_DIR / name)
            tree = ast.parse(source)
            cli = gi.extract_cli(tree, gi.first_paragraph(ast.get_docstring(tree)))
            assert cli is not None
            _, unmatched = gi.match_leaf_handlers(tree, cli)
            self.assertEqual(unmatched, [], f"{name} has unmatched leaf handlers")


class FingerprintTests(unittest.TestCase):
    """The contract-fingerprint line composition (spec Output format step 2)."""

    def setUp(self) -> None:
        self.cli = cli_of(HANDLER_FIXTURE)
        self.tree = parse(HANDLER_FIXTURE)
        self.docstrings, _ = gi.match_leaf_handlers(self.tree, self.cli)

    def fp(
        self,
        exit_codes: list[int] | None = None,
        failure_states: list[gi.DeclaredState] | None = None,
    ) -> list[str]:
        return gi.fingerprint_lines(
            self.cli,
            self.docstrings,
            "module purpose text",
            exit_codes or [0, 1],
            failure_states or [],
        )

    def test_subcommand_help_text_contributes_a_line(self) -> None:
        lines = self.fp()
        self.assertTrue(any("render it" in line for line in lines))
        self.assertTrue(any("nested group" in line for line in lines))

    def test_leaf_handler_docstring_contributes_a_line(self) -> None:
        lines = self.fp()
        self.assertTrue(any("Render the thing." in line for line in lines))
        self.assertTrue(any("Patch one pending item." in line for line in lines))

    def test_group_node_docstring_does_not_appear(self) -> None:
        # "pending"/"out-of-scope" are groups -- match_leaf_handlers never
        # produces an entry for them, so nothing derived from a
        # (nonexistent) cmd_pending/cmd_out_of_scope docstring can leak in.
        lines = self.fp()
        joined = "\n".join(lines)
        self.assertNotIn("cmd_pending", joined)
        self.assertNotIn("cmd_out_of_scope", joined)

    def test_exit_codes_are_one_sorted_line(self) -> None:
        lines = self.fp(exit_codes=[3, 0, 1])
        exit_lines = [line for line in lines if "exit" in line.lower()]
        self.assertEqual(len(exit_lines), 1)
        self.assertIn("0", exit_lines[0])
        self.assertIn("1", exit_lines[0])
        self.assertIn("3", exit_lines[0])

    def test_failure_states_add_one_json_line(self) -> None:
        states = [gi.DeclaredState("bad", True), gi.DeclaredState("ok", False)]
        lines = self.fp(failure_states=states)
        state_lines = [line for line in lines if "failure states" in line]
        self.assertEqual(len(state_lines), 1)
        self.assertIn('"bad"', state_lines[0])
        self.assertIn("true", state_lines[0])

    def test_renaming_a_state_changes_the_fingerprint(self) -> None:
        a = self.fp(failure_states=[gi.DeclaredState("bad", False)])
        b = self.fp(failure_states=[gi.DeclaredState("bad2", False)])
        self.assertNotEqual(a, b)

    def test_toggling_fallback_changes_the_fingerprint(self) -> None:
        a = self.fp(failure_states=[gi.DeclaredState("bad", False)])
        b = self.fp(failure_states=[gi.DeclaredState("bad", True)])
        self.assertNotEqual(a, b)

    def test_state_fingerprint_lines_omits_cli_lines(self) -> None:
        # The no-CLI path for a converted script fingerprints only exit codes
        # and states — a hand-rolled argv dispatch still gets state coverage.
        lines = gi.state_fingerprint_lines(
            [1, 3], [gi.DeclaredState("bad", True), gi.DeclaredState("ok", False)]
        )
        self.assertEqual(lines[0], "exit codes: 1, 3")
        self.assertEqual(
            json.loads(lines[1].partition(": ")[2]),
            [["bad", True], ["ok", False]],
        )

    def test_reformatting_help_text_does_not_change_the_fingerprint(self) -> None:
        cli_a = cli_of(HANDLER_FIXTURE)
        cli_b = cli_of(HANDLER_FIXTURE.replace("render it", "render   it"))
        lines_a = gi.fingerprint_lines(cli_a, self.docstrings, "x", [0])
        lines_b = gi.fingerprint_lines(cli_b, self.docstrings, "x", [0])
        self.assertEqual(lines_a, lines_b)

    def test_changed_wording_changes_the_fingerprint(self) -> None:
        cli_a = cli_of(HANDLER_FIXTURE)
        cli_b = cli_of(HANDLER_FIXTURE.replace("render it", "render it now"))
        lines_a = gi.fingerprint_lines(cli_a, self.docstrings, "x", [0])
        lines_b = gi.fingerprint_lines(cli_b, self.docstrings, "x", [0])
        self.assertNotEqual(lines_a, lines_b)

    def test_flag_choices_default_required_are_captured_not_just_help(self) -> None:
        cli = cli_of(
            """
            import argparse


            def main():
                parser = argparse.ArgumentParser(description="x")
                parser.add_argument(
                    "--format", choices=["json", "text"], default="text",
                    help="output format",
                )
            """
        )
        lines_before = gi.fingerprint_lines(cli, {}, "x", [0])
        cli_after = cli_of(
            """
            import argparse


            def main():
                parser = argparse.ArgumentParser(description="x")
                parser.add_argument(
                    "--format", choices=["json", "text", "yaml"], default="text",
                    help="output format",
                )
            """
        )
        lines_after = gi.fingerprint_lines(cli_after, {}, "x", [0])
        self.assertNotEqual(lines_before, lines_after)

    def test_flat_cli_fingerprints_module_docstring_instead_of_handlers(self) -> None:
        flat_cli = cli_of(FLAT_HANDLER_FIXTURE)
        lines_a = gi.fingerprint_lines(flat_cli, {}, "does one thing", [0])
        lines_b = gi.fingerprint_lines(flat_cli, {}, "does a different thing", [0])
        self.assertNotEqual(lines_a, lines_b)
        self.assertTrue(any("does one thing" in line for line in lines_a))

    def test_output_is_sorted_regardless_of_source_order(self) -> None:
        lines = self.fp()
        self.assertEqual(lines, sorted(lines))

    def test_inherited_flag_is_only_on_the_inheriting_child(self) -> None:
        cli = cli_of(
            """
            import argparse


            def main() -> None:
                parser = argparse.ArgumentParser(description="inherited flag")
                parent = argparse.ArgumentParser(add_help=False)
                parent.add_argument("--mode", help="pick a mode")
                sub = parser.add_subparsers(dest="cmd")
                add = sub.add_parser("add", parents=[parent])
                add.add_argument("id")
                sub.add_parser("plain")
            """
        )
        lines = gi.fingerprint_lines(cli, {}, "x", [0])
        self.assertIn("arg add --mode: — pick a mode", lines)
        self.assertEqual(
            [line for line in lines if line.startswith("arg plain ")], []
        )


class ModuleFactExtractionTests(unittest.TestCase):
    def test_env_vars_from_every_access_form(self) -> None:
        tree = parse(
            """
            import os

            A = os.environ.get("ALPHA", "1")
            B = os.environ["BRAVO"]
            C = os.getenv("CHARLIE")
            D = os.environ.get(computed_name)
            """
        )
        self.assertEqual(gi.extract_env_vars(tree), ["ALPHA", "BRAVO", "CHARLIE"])

    def test_env_vars_via_one_hop_helper_indirection(self) -> None:
        # Mirrors adversarial_review.py's _resolve_timeout: a helper that calls
        # os.environ.get directly on its own parameter.
        tree = parse(
            """
            import os

            def _resolve_timeout(env_var):
                return os.environ.get(env_var, "")

            def run_agy():
                return _resolve_timeout("ADVERSARIAL_REVIEW_AGY_TIMEOUT_SECONDS")
            """
        )
        self.assertEqual(
            gi.extract_env_vars(tree), ["ADVERSARIAL_REVIEW_AGY_TIMEOUT_SECONDS"]
        )

    def test_env_vars_via_two_hop_helper_indirection(self) -> None:
        # Mirrors adversarial_review.py's _resolve_pooled_model: it doesn't call
        # os.environ.get itself, it forwards to _env_stripped/_parse_pool,
        # which do. Detection must chain through both hops.
        tree = parse(
            """
            import os

            def _env_stripped(var):
                return (os.environ.get(var) or "").strip()

            def _parse_pool(var):
                return os.environ.get(var, "").split(",")

            def _resolve_pooled_model(pool_env_var, single_env_var, model_index):
                single = _env_stripped(single_env_var)
                pool = _parse_pool(pool_env_var)
                return single or (pool[model_index] if pool else None)

            def run_opencode():
                return _resolve_pooled_model(
                    "ADVERSARIAL_REVIEW_OPENCODE_MODEL_POOL",
                    "ADVERSARIAL_REVIEW_OPENCODE_MODEL",
                    0,
                )
            """
        )
        self.assertEqual(
            gi.extract_env_vars(tree),
            ["ADVERSARIAL_REVIEW_OPENCODE_MODEL", "ADVERSARIAL_REVIEW_OPENCODE_MODEL_POOL"],
        )

    # rename-transition: remove after the clean-break renames
    def test_env_vars_via_the_rename_transition_reader(self) -> None:
        # Mirrors adversarial_review.py after release-8: every read goes
        # through rename_transition.env so a retired name still falls back.
        tree = parse(
            """
            import rename_transition

            TIMEOUT = rename_transition.env("ADVERSARIAL_REVIEW_TIMEOUT_SECONDS")

            def _env(var, env=None):
                return rename_transition.env(var, environ=env)

            def _resolve_timeout(env_var):
                return _env(env_var) or ""

            def run_agy():
                return _resolve_timeout("ADVERSARIAL_REVIEW_AGY_TIMEOUT_SECONDS")
            """
        )
        self.assertEqual(
            gi.extract_env_vars(tree),
            ["ADVERSARIAL_REVIEW_AGY_TIMEOUT_SECONDS", "ADVERSARIAL_REVIEW_TIMEOUT_SECONDS"],
        )

    def test_env_vars_indirection_skips_non_literal_arguments(self) -> None:
        tree = parse(
            """
            import os

            def _resolve_timeout(env_var):
                return os.environ.get(env_var, "")

            def run_agy(computed_name):
                return _resolve_timeout(computed_name)
            """
        )
        self.assertEqual(gi.extract_env_vars(tree), [])

    def test_env_vars_indirection_only_marked_parameter_counts(self) -> None:
        # model_index is a plain int parameter, never forwarded to an env
        # accessor -- a literal string passed there must not be mistaken
        # for an env var name just because it's a literal at a call site
        # to a function that *also* has a marked parameter.
        tree = parse(
            """
            import os

            def _resolve_timeout(env_var, label):
                return os.environ.get(env_var, "") or label

            def run_agy():
                return _resolve_timeout("ADVERSARIAL_REVIEW_AGY_TIMEOUT_SECONDS", "not-an-env-var")
            """
        )
        self.assertEqual(
            gi.extract_env_vars(tree), ["ADVERSARIAL_REVIEW_AGY_TIMEOUT_SECONDS"]
        )

    def test_exit_codes_include_bare_exit_as_zero(self) -> None:
        tree = parse(
            """
            import sys

            def f():
                sys.exit(2)
                sys.exit()
                sys.exit(1)
                sys.exit(code)
            """
        )
        self.assertEqual(gi.extract_exit_codes(tree), [0, 1, 2])

    def test_raised_system_exit_counts_as_an_exit_code(self) -> None:
        tree = parse("def f():\n    raise SystemExit(2)\n")
        self.assertEqual(gi.extract_exit_codes(tree), [2])

    def test_exit_codes_include_contract_constructors(self) -> None:
        tree = parse(
            """
            import failure_contract

            def f():
                raise failure_contract.FailureExit(3, "x")
                raise failure_contract.DeclaredResult(7)
            """
        )
        self.assertEqual(gi.extract_exit_codes(tree), [3, 7])

    def test_shared_argument_parser_is_a_parser_and_counts_its_exit_code(
        self,
    ) -> None:
        tree = parse(
            "import failure_contract\n"
            "def build_parser():\n"
            "    p = failure_contract.ContractArgumentParser(prog='x.py')\n"
            "    p.add_argument('--flag', help='a flag')\n"
            "    return p\n"
        )
        spec = gi.extract_cli(tree, "")
        self.assertEqual([o.label for o in spec.options], ["--flag"])
        self.assertEqual(
            gi.extract_exit_codes(tree), [gi.failure_contract.USAGE_EXIT_CODE]
        )

    def test_exit_codes_read_constructor_keyword_code(self) -> None:
        tree = parse(
            """
            import failure_contract

            def f():
                raise failure_contract.FailureExit(code=4, state="x")
            """
        )
        self.assertEqual(gi.extract_exit_codes(tree), [4])

    def test_exit_codes_ignore_unrelated_same_name_constructor(self) -> None:
        tree = parse(
            """
            import failure_contract

            class FailureExit(Exception):
                pass

            def f():
                raise FailureExit(9)
                raise failure_contract.FailureExit(3, "x")
            """
        )
        self.assertEqual(gi.extract_exit_codes(tree), [3])

    def test_declared_states_reads_a_converted_script(self) -> None:
        states, error = states_of(CONVERTED_FIXTURE)
        self.assertIsNone(error)
        self.assertEqual(
            [(s.value, s.fallback) for s in states],
            [
                ("bad", True),
                ("good", False),
                ("interrupted", False),
                ("unclassified", False),
            ],
        )

    def test_declared_states_none_when_not_converted(self) -> None:
        states, error = states_of("def f():\n    return 1\n")
        self.assertEqual(states, [])
        self.assertIsNone(error)

    def test_declared_states_reads_a_shared_state(self) -> None:
        states, error = states_of(
            """
            import failure_contract

            _ADVICE = {
                failure_contract.SharedState.USAGE: "correct the command",
                failure_contract.SharedState.INTERRUPTED: "rerun",
                failure_contract.SharedState.UNCLASSIFIED: "report",
            }
            _FALLBACK = frozenset({failure_contract.SharedState.USAGE})


            def _run():
                pass


            def main():
                failure_contract.run_command(
                    "fixture", _run, advice=_ADVICE, fallback_states=_FALLBACK
                )
            """
        )
        self.assertIsNone(error)
        self.assertEqual(
            [(s.value, s.fallback) for s in states],
            [
                ("interrupted", False),
                ("unclassified", False),
                ("usage", True),
            ],
        )

    def test_declared_states_errors(self) -> None:
        cases = {
            "from-import": CONVERTED_FIXTURE.replace(
                "import failure_contract", "from failure_contract import run_command"
            ).replace("failure_contract.", ""),
            "aliased import": CONVERTED_FIXTURE.replace(
                "import failure_contract", "import failure_contract as fc"
            ).replace("failure_contract.", "fc."),
            "advice is a call": CONVERTED_FIXTURE.replace(
                "advice=_ADVICE", "advice=_build_advice()"
            ),
            "unresolvable key": CONVERTED_FIXTURE.replace(
                'Outcome.GOOD: "nothing",', 'compute_key(): "nothing",'
            ),
            "empty advice": (
                """
                import failure_contract

                _ADVICE = {}


                def _run():
                    pass


                def main():
                    failure_contract.run_command("fixture", _run, advice=_ADVICE)
                """
            ),
            "self-referential advice": (
                """
                import failure_contract

                _ADVICE = _ADVICE


                def _run():
                    pass


                def main():
                    failure_contract.run_command("fixture", _run, advice=_ADVICE)
                """
            ),
            "run_command aliased": (
                """
                import failure_contract

                invoke = failure_contract.run_command


                def main():
                    invoke("fixture", None, advice={})
                """
            ),
            "more than one call": (
                """
                import failure_contract


                class Outcome(StrEnum):
                    INTERRUPTED = "interrupted"
                    UNCLASSIFIED = "unclassified"


                _ADVICE = {
                    Outcome.INTERRUPTED: "rerun",
                    Outcome.UNCLASSIFIED: "report",
                }


                def _run():
                    pass


                def main():
                    failure_contract.run_command("fixture", _run, advice=_ADVICE)


                def main2():
                    failure_contract.run_command("fixture", _run, advice=_ADVICE)
                """
            ),
            "**kwargs": CONVERTED_FIXTURE.replace(
                "advice=_ADVICE, fallback_states=_FALLBACK", "**kwargs"
            ),
            "advice assigned twice": (
                """
                import failure_contract

                _ADVICE = {}
                _ADVICE = {}


                def _run():
                    pass


                def main():
                    failure_contract.run_command("fixture", _run, advice=_ADVICE)
                """
            ),
        }
        for name, source in cases.items():
            with self.subTest(name=name):
                states, error = states_of(source)
                self.assertEqual(states, [])
                self.assertIsNotNone(error)

    def test_path_constants_follow_derivation_chains(self) -> None:
        tree = parse(
            """
            from pathlib import Path

            DATA_DIR = Path.home() / ".claude"
            ITEMS_FILE = DATA_DIR / "items.json"
            lowercase = DATA_DIR / "ignored.json"
            UNRELATED = 42
            """
        )
        self.assertEqual(
            gi.extract_path_constants(tree),
            [
                "DATA_DIR = Path.home() / '.claude'",
                "ITEMS_FILE = DATA_DIR / 'items.json'",
            ],
        )

    def test_path_constants_recognize_agent_toolkit_paths_call(self) -> None:
        tree = parse(
            """
            import agent_toolkit_paths

            DATA_DIR = agent_toolkit_paths.path_for("work-items")
            ITEMS_FILE = DATA_DIR / "items.json"
            """
        )
        self.assertEqual(
            gi.extract_path_constants(tree),
            [
                "DATA_DIR = agent_toolkit_paths.path_for('work-items')",
                "ITEMS_FILE = DATA_DIR / 'items.json'",
            ],
        )

    def test_unqualified_path_for_is_not_a_path_constant(self) -> None:
        tree = parse(
            """
            def path_for(domain):
                return None

            DATA_DIR = path_for("work-items")
            """
        )
        self.assertEqual(gi.extract_path_constants(tree), [])

    def test_path_constant_inside_module_try_block_is_found(self) -> None:
        tree = parse(
            """
            import agent_toolkit_paths

            LAYOUT_ERROR = None
            try:
                DATA_DIR = agent_toolkit_paths.path_for("work-items")
            except agent_toolkit_paths.LayoutError:
                DATA_DIR = None
                LAYOUT_ERROR = "bad"

            ITEMS_FILE = DATA_DIR / "items.json"
            """
        )
        self.assertEqual(
            gi.extract_path_constants(tree),
            [
                "DATA_DIR = agent_toolkit_paths.path_for('work-items')",
                "ITEMS_FILE = DATA_DIR / 'items.json'",
            ],
        )

    def test_internal_imports_only_match_siblings(self) -> None:
        tree = parse(
            """
            import json
            import llm_backends
            from standup_adapters import ADAPTERS
            """
        )
        siblings = {"llm_backends", "standup_adapters", "grill"}
        self.assertEqual(
            gi.extract_internal_imports(tree, siblings),
            ["llm_backends", "standup_adapters"],
        )

    def test_uses_raw_argv(self) -> None:
        self.assertTrue(gi.uses_raw_argv(parse("import sys\nx = sys.argv[1]\n")))
        self.assertFalse(gi.uses_raw_argv(parse("x = 1\n")))


API_FIXTURE = """
    class BackendError(Exception):
        \"\"\"A backend failed. More detail here.\"\"\"


    class Session(TypedDict):
        \"\"\"One session.\"\"\"


    class _Private:
        pass


    def public_fn(a: int, b: str = "x") -> bool:
        \"\"\"Do a thing.\"\"\"


    def _private_fn() -> None:
        pass


    def main() -> None:
        pass


    def cmd_render(args) -> None:
        pass
"""


class ApiExtractionTests(unittest.TestCase):
    def test_symbols_are_split_by_kind(self) -> None:
        tree = parse(API_FIXTURE)
        exceptions, classes, functions, handlers = gi.extract_api(tree, gi.CliSpec())
        self.assertEqual(
            [s.signature for s in exceptions], ["class BackendError(Exception)"]
        )
        self.assertEqual([s.signature for s in classes], ["class Session(TypedDict)"])
        self.assertEqual(
            [s.signature for s in functions],
            ["public_fn(a: int, b: str = 'x') -> bool"],
        )
        self.assertEqual(handlers, ["cmd_render"])

    def test_summary_is_the_docstrings_first_sentence(self) -> None:
        tree = parse(API_FIXTURE)
        exceptions, _, _, _ = gi.extract_api(tree, gi.CliSpec())
        self.assertEqual(exceptions[0].summary, "A backend failed.")

    def test_handlers_stay_functions_when_there_is_no_cli(self) -> None:
        tree = parse(API_FIXTURE)
        _, _, functions, handlers = gi.extract_api(tree, None)
        self.assertEqual(handlers, [])
        self.assertIn("cmd_render(args) -> None", [s.signature for s in functions])

    def test_signature_renders_keyword_only_and_varargs(self) -> None:
        tree = parse("def f(a, *rest, model: str | None = None, **kw) -> str: ...\n")
        node = tree.body[0]
        assert isinstance(node, ast.FunctionDef)
        self.assertEqual(
            gi.render_signature(node),
            "f(a, *rest, model: str | None = None, **kw) -> str",
        )

    def test_signature_renders_bare_star_for_keyword_only(self) -> None:
        tree = parse("def f(prompt: str, *, timeout: float) -> str: ...\n")
        node = tree.body[0]
        assert isinstance(node, ast.FunctionDef)
        self.assertEqual(
            gi.render_signature(node), "f(prompt: str, *, timeout: float) -> str"
        )


class FrontmatterTests(unittest.TestCase):
    def write(self, text: str) -> Path:
        directory = Path(tempfile.mkdtemp())
        target = directory / "doc.md"
        target.write_text(text, encoding="utf-8")
        return target

    def test_quoted_and_unquoted_values(self) -> None:
        path = self.write('---\nname: dashboard\ndescription: "shows it"\n---\nbody\n')
        self.assertEqual(
            gi.read_frontmatter(path), {"name": "dashboard", "description": "shows it"}
        )

    def test_missing_frontmatter_is_empty(self) -> None:
        self.assertEqual(gi.read_frontmatter(self.write("# just a heading\n")), {})

    def test_unterminated_frontmatter_is_empty(self) -> None:
        self.assertEqual(gi.read_frontmatter(self.write("---\nname: x\nbody\n")), {})


class LinkTableTests(unittest.TestCase):
    def load(self, toml_text: str) -> gi.LinkTable:
        root = Path(tempfile.mkdtemp())
        (root / "links.toml").write_text(textwrap.dedent(toml_text), encoding="utf-8")
        return gi.load_link_table(root)

    def test_one_source_with_several_destinations(self) -> None:
        table = self.load(
            """
            [[link]]
            src = "claude/CLAUDE.md"
            dest = "~/.claude/CLAUDE.md"
            harness = "claude"

            [[link]]
            src = "claude/CLAUDE.md"
            dest = "~/.gemini/GEMINI.md"
            harness = "agy"
            """
        )
        self.assertEqual(
            [t.dest for t in table["claude/CLAUDE.md"]],
            ["~/.claude/CLAUDE.md", "~/.gemini/GEMINI.md"],
        )

    def test_repeated_destination_merges_its_gates(self) -> None:
        table = self.load(
            """
            [[link]]
            src = "copilot/hooks/session-start.json"
            dest = "~/.copilot/hooks/session-start.json"
            harness = "copilot"
            platform = "mac"

            [[link]]
            src = "copilot/hooks/session-start.json"
            dest = "~/.copilot/hooks/session-start.json"
            harness = "copilot"
            platform = "linux"
            """
        )
        targets = table["copilot/hooks/session-start.json"]
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0].gates, ["copilot", "mac", "linux"])

    def test_profile_exclude_becomes_a_gate(self) -> None:
        table = self.load(
            """
            [[link]]
            src = "agent-scripts/watchcommit_activity.py"
            dest = "~/.claude/scripts/watchcommit_activity.py"
            profile_exclude = ["work"]
            """
        )
        target = table["agent-scripts/watchcommit_activity.py"][0]
        self.assertEqual(target.gates, ["not on work"])

    def test_missing_links_file_is_empty(self) -> None:
        self.assertEqual(gi.load_link_table(Path(tempfile.mkdtemp())), {})

    def test_rendering_ungated_and_unlinked_targets(self) -> None:
        self.assertEqual(
            gi.render_link_targets([gi.LinkTarget("~/x", [])]), "`~/x` (all harnesses)"
        )
        self.assertEqual(gi.render_link_targets([]), "not symlinked by `links.toml`")


class AssetFilterTests(unittest.TestCase):
    def test_build_output_is_excluded(self) -> None:
        self.assertTrue(gi.is_generated_artifact("agent-scripts/__pycache__/x.pyc"))
        self.assertTrue(gi.is_generated_artifact("claude/.DS_Store"))
        self.assertFalse(gi.is_generated_artifact("copilot/aliases.zsh"))

    def test_untracked_files_are_excluded_from_the_asset_table(self) -> None:
        """Regression: an untracked file in one checkout must not reach the doc.

        A stray ``claude/settings.json.bak.<stamp>`` in one working copy once
        got baked into the committed inventory, so ``--check`` failed in every
        other clean checkout and in CI. The asset walk hits the filesystem, so
        the tracked-file set is what keeps output checkout-independent.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "claude").mkdir()
            (root / "claude" / "real.md").write_text("tracked\n", encoding="utf-8")
            (root / "claude" / "settings.json.bak.20260806").write_text(
                "untracked\n", encoding="utf-8"
            )

            tracked = {"claude/real.md"}
            rendered = "\n".join(gi.render_assets(root, {}, tracked))
            self.assertIn("claude/real.md", rendered)
            self.assertNotIn("settings.json.bak", rendered)

            # None (git unavailable) must keep the old unfiltered behavior
            # rather than silently emptying the table.
            unfiltered = "\n".join(gi.render_assets(root, {}, None))
            self.assertIn("claude/real.md", unfiltered)
            self.assertIn("settings.json.bak", unfiltered)

    @pytest.mark.allow_real_subprocess
    def test_tracked_files_returns_none_outside_a_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(gi.tracked_files(Path(tmp)))

    def test_tracked_files_returns_none_when_git_cannot_run(self) -> None:
        """A None process (git missing, timed out, undecodable) is "unavailable".

        The generator then falls back to the unfiltered filesystem walk, the
        same path it takes when git is absent — it must never render an empty
        asset table from an unanswered query.
        """
        from unittest import mock

        root = Path(tempfile.gettempdir())
        with mock.patch.object(
            gi.cli_common, "run_git", return_value=None
        ) as run_git:
            self.assertIsNone(gi.tracked_files(root))
        # Through the shared runner, with that root as cwd: a direct spawn
        # failing against a non-repo would otherwise pass this test unchanged.
        self.assertEqual(run_git.call_args.args[0], ["ls-files", "-z"])
        self.assertEqual(run_git.call_args.kwargs["cwd"], root)

    @pytest.mark.allow_real_subprocess
    def test_tracked_files_lists_this_repo(self) -> None:
        tracked = gi.tracked_files(REPO_ROOT)
        assert tracked is not None
        self.assertIn("agent-scripts/gen_interfaces.py", tracked)


class RealSourceTests(unittest.TestCase):
    """Parse the actual scripts — the drift these tests exist to catch."""

    def spec_for(self, name: str) -> gi.CliSpec:
        _, source = gi.resolve_script_source(REPO_ROOT / gi.SCRIPTS_DIR / name)
        tree = ast.parse(source)
        spec = gi.extract_cli(tree, gi.first_paragraph(ast.get_docstring(tree)))
        assert spec is not None
        return spec

    def test_work_tracker_subcommands_are_enumerated(self) -> None:
        names = {s.name for s in self.spec_for("work_tracker.py").subcommands}
        self.assertGreaterEqual(len(names), 20)
        self.assertLessEqual(
            {
                "render",
                "add",
                "start",
                "done",
                "review",
                "approve",
                "reject",
                "gate-set",
                "gate-pass",
                "block",
                "unblock",
                "prune",
                "recap",
                "pending add",
                "pending update",
                "pending list",
            },
            names,
        )

    def test_work_tracker_inherited_flags_and_help_are_accepted(self) -> None:
        spec = self.spec_for("work_tracker.py")
        for tokens in (
            ["work_tracker.py", "add", "--compact"],
            ["work_tracker.py", "add", "--no-compact"],
            ["work_tracker.py", "show", "--help"],
        ):
            with self.subTest(tokens=tokens):
                self.assertEqual(gi.validate_invocation(spec, tokens), [])
        self.assertTrue(
            gi.validate_invocation(spec, ["work_tracker.py", "show", "--compact"])
        )
        self.assertTrue(
            gi.validate_invocation(
                spec, ["work_tracker.py", "show", "--bogus"]
            )
        )
        audit_spec = self.spec_for("guidance_audit.py")
        self.assertEqual(
            gi.validate_invocation(audit_spec, ["guidance_audit.py", "check", "--quiet"]),
            [],
        )

    def test_work_tracker_helper_arguments_are_resolved(self) -> None:
        spec = self.spec_for("work_tracker.py")
        approve = subcommand(spec, "approve")
        self.assertEqual(
            [a.usage for a in approve.arguments], ["<slug|N>", "[--if-rev <N>]"]
        )

    def test_grill_session_flag_reaches_every_subcommand_that_takes_it(self) -> None:
        spec = self.spec_for("grill.py")
        decide = subcommand(spec, "decide")
        self.assertIn("--session/-s", [a.label for a in decide.arguments])
        self.assertEqual([a.label for a in subcommand(spec, "list").arguments], [])

    def test_install_py_cli_is_found_through_its_parser_subclass(self) -> None:
        source = (REPO_ROOT / "install.py").read_text(encoding="utf-8")
        spec = gi.extract_cli(ast.parse(source), "")
        assert spec is not None
        labels = [option.label for option in spec.options]
        self.assertIn("--harness", labels)
        self.assertIn("--dry-run", labels)
        self.assertIn("--rollback", labels)

    def test_llm_backends_is_a_library_with_no_cli(self) -> None:
        source = (REPO_ROOT / gi.SCRIPTS_DIR / "llm_backends.py").read_text(
            encoding="utf-8"
        )
        self.assertIsNone(gi.extract_cli(ast.parse(source), ""))

    def test_adversarial_review_declares_its_states(self) -> None:
        links = gi.load_link_table(REPO_ROOT)
        module = gi.analyze_module(
            REPO_ROOT / gi.SCRIPTS_DIR / "adversarial_review.py",
            REPO_ROOT,
            set(),
            links,
        )
        self.assertIsNone(module.declared_states_error)
        self.assertEqual(len(module.declared_states), 26)
        fallback = sorted(s.value for s in module.declared_states if s.fallback)
        self.assertEqual(
            fallback, ["eligible-exhausted", "no-backend", "no-sandbox"]
        )
        self.assertIn(1, module.exit_codes)


DEV_STATUS_START_FIXTURE = """
    import argparse

    def main() -> None:
        parser = argparse.ArgumentParser(prog="work_tracker")
        sub = parser.add_subparsers(dest="command")
        start = sub.add_parser("start")
        start.add_argument("id", metavar="<slug|N>")
        start.add_argument("--if-rev", metavar="<N>")
        start.add_argument("--quiet", "-q", action="store_true")
        sub.add_parser("show")
"""
# A second subcommand ("show") keeps cli.subcommands non-empty when a test
# below drops "start" -- an empty list is indistinguishable from a script
# that never had subcommands (validate_invocation then validates top-level
# options instead), which real scripts never hit since they don't drop
# every subcommand at once.


INHERITED_FLAGS_FIXTURE = """
    import argparse

    def main() -> None:
        parser = argparse.ArgumentParser(description="inherited flags")
        parser.add_argument("--top", action="store_true")
        verbosity_parent = argparse.ArgumentParser(add_help=False)
        cli_common.add_verbosity_args(verbosity_parent)
        compact_parent = argparse.ArgumentParser(add_help=False)
        compact_group = compact_parent.add_mutually_exclusive_group()
        compact_group.add_argument("--compact", action="store_true")
        compact_group.add_argument("--full", "--no-compact", action="store_true")
        settings_parent = argparse.ArgumentParser(add_help=False)
        settings_parent.add_argument("--settings")
        sub = parser.add_subparsers(dest="cmd")
        p = sub.add_parser(
            "add", parents=[verbosity_parent, compact_parent, settings_parent]
        )
        p.add_argument("id")
        q = sub.add_parser("show", parents=[verbosity_parent])
        q.add_argument("slug")
        pending = sub.add_parser("pending")
        pending_sub = pending.add_subparsers(dest="pending_cmd")
        pending_sub.add_parser("list")
"""


class DocDriftTests(unittest.TestCase):
    """Regression tests for the doc<->script contract-drift check."""

    def start_cli(self) -> gi.CliSpec:
        return cli_of(DEV_STATUS_START_FIXTURE)

    def test_matching_invocation_has_no_problems(self) -> None:
        cli = self.start_cli()
        tokens = ["work_tracker.py", "start", "5", "--if-rev", "3"]
        self.assertEqual(gi.validate_invocation(cli, tokens), [])

    def test_inherited_parent_flags_and_help_are_accepted(self) -> None:
        cli = cli_of(INHERITED_FLAGS_FIXTURE)
        for tokens in (
            ["tool.py", "add", "--compact"],
            ["tool.py", "add", "--full"],
            ["tool.py", "add", "--no-compact"],
            ["tool.py", "add", "--quiet"],
            ["tool.py", "add", "--verbose"],
            ["tool.py", "add", "--settings", "/tmp/x"],
            ["tool.py", "add", "item", "--settings", "-3"],
            ["tool.py", "add", "--help"],
            ["tool.py", "add", "-h"],
            ["tool.py", "pending", "list", "--help"],
            ["tool.py", "--help"],
        ):
            with self.subTest(tokens=tokens):
                self.assertEqual(gi.validate_invocation(cli, tokens), [])
        for tokens in (
            ["tool.py", "add", "--bogus"],
            ["tool.py", "add", "--help", "--bogus"],
            ["tool.py", "add", "--no-compact", "--bogus"],
            ["tool.py", "show", "--compact"],
            ["tool.py", "show", "--top"],
        ):
            with self.subTest(tokens=tokens):
                self.assertTrue(gi.validate_invocation(cli, tokens))
        add = subcommand(cli, "add")
        settings = next(
            a for a in add.inherited_arguments if a.label == "--settings"
        )
        self.assertTrue(gi.flag_takes_value(settings))


    def test_removed_subcommand_is_flagged(self) -> None:
        cli = self.start_cli()
        cli.subcommands = [sc for sc in cli.subcommands if sc.path != ("start",)]
        problems = gi.validate_invocation(cli, ["work_tracker.py", "start", "5"])
        self.assertEqual(len(problems), 1)
        self.assertIn("start", problems[0])

    def test_removed_flag_under_a_resolved_subcommand_is_flagged(self) -> None:
        cli = self.start_cli()
        for sc in cli.subcommands:
            sc.arguments = [a for a in sc.arguments if "--if-rev" not in a.label]
        problems = gi.validate_invocation(
            cli, ["work_tracker.py", "start", "5", "--if-rev", "3"]
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("--if-rev", problems[0])

    def test_double_dash_delimiter_stops_flag_scanning(self) -> None:
        cli = self.start_cli()
        tokens = ["work_tracker.py", "start", "5", "--", "--not-a-real-flag"]
        self.assertEqual(gi.validate_invocation(cli, tokens), [])

    def test_negative_number_flag_value_is_not_misread_as_a_flag(self) -> None:
        cli = self.start_cli()
        tokens = ["work_tracker.py", "start", "5", "--if-rev", "-3"]
        self.assertEqual(gi.validate_invocation(cli, tokens), [])

    def test_inline_equals_flag_value_is_recognised(self) -> None:
        cli = self.start_cli()
        tokens = ["work_tracker.py", "start", "5", "--if-rev=3"]
        self.assertEqual(gi.validate_invocation(cli, tokens), [])

    def test_flag_takes_value_distinguishes_boolean_from_valued_flags(self) -> None:
        cli = self.start_cli()
        start = subcommand(cli, "start")
        by_label = {a.label: a for a in start.arguments}
        self.assertFalse(gi.flag_takes_value(by_label["--quiet/-q"]))
        self.assertTrue(gi.flag_takes_value(by_label["--if-rev"]))

    def test_interpreter_and_path_qualified_invocations_are_matched(self) -> None:
        self.assertIsNotNone(
            gi.invocation_tokens(["python3", "work_tracker.py", "show"], "work_tracker.py")
        )
        self.assertIsNotNone(
            gi.invocation_tokens(
                ["python3", "~/.claude/scripts/work_tracker.py", "show"], "work_tracker.py"
            )
        )
        self.assertIsNotNone(
            gi.invocation_tokens(
                ["DEVSTATUS_AGENT=1", "python3", "work_tracker.py", "show"],
                "work_tracker.py",
            )
        )

    def test_copilot_wrapper_and_worker_mode_invocations_are_matched(self) -> None:
        self.assertEqual(
            gi.invocation_tokens(
                [
                    "copilot-work-python",
                    "--work-tracker-agent",
                    "work_tracker.py",
                    "show",
                ],
                "work_tracker.py",
            ),
            ["work_tracker.py", "show"],
        )
        self.assertEqual(
            gi.invocation_tokens(
                [
                    "python3",
                    "~/.agent-toolkit/scripts/copilot-work-python",
                    "work_tracker.py",
                    "show",
                ],
                "work_tracker.py",
            ),
            ["work_tracker.py", "show"],
        )

    def test_non_invocation_shell_command_is_not_matched(self) -> None:
        self.assertIsNone(
            gi.invocation_tokens(["cp", "work_tracker.py", "backup_dir"], "work_tracker.py")
        )
        self.assertIsNone(
            gi.invocation_tokens(["nano", "work_tracker.py"], "work_tracker.py")
        )

    def test_bracket_wrapped_flag_is_tokenized_as_a_real_flag(self) -> None:
        tokens = gi.tokenize_invocation_line("standup.py fetch [--date YYYY-MM-DD]")
        self.assertEqual(tokens, ["standup.py", "fetch", "--date", "YYYY-MM-DD"])

    def test_shell_comment_is_not_validated_as_script_arguments(self) -> None:
        tokens = gi.tokenize_invocation_line(
            "copilot-work-python copilot_author_model.py "
            "# resolve --model auto to a session model"
        )
        self.assertEqual(
            tokens,
            ["copilot-work-python", "copilot_author_model.py"],
        )
        self.assertEqual(
            gi.tokenize_invocation_line("work_tracker.py show atk-x#1 --bogus"),
            ["work_tracker.py", "show", "atk-x#1", "--bogus"],
        )

    def test_coverage_section_is_sorted_regardless_of_input_order(self) -> None:
        # Insertion order is deliberately the reverse of sorted order, both at
        # the script level and inside a script, so a renderer that stopped
        # sorting would fail here rather than happening to match.
        coverage = {
            "work_tracker.py": {"m-doc.md": True},
            "standup.py": {"z-doc.md": True, "a-doc.md": False},
        }
        lines = gi.render_doc_drift_section(coverage)
        script_headings = [line for line in lines if line.startswith("### ")]
        self.assertEqual(script_headings, ["### `standup.py`", "### `work_tracker.py`"])
        doc_rows = [line for line in lines if line.startswith("| `")]
        self.assertEqual(doc_rows[0], "| `a-doc.md` | MISSING |")
        self.assertEqual(doc_rows[1], "| `z-doc.md` | OK |")
        self.assertEqual(doc_rows[2], "| `m-doc.md` | OK |")

    def test_repo_current_docs_have_zero_drift(self) -> None:
        links = gi.load_link_table(REPO_ROOT)
        modules = [
            gi.analyze_module(
                REPO_ROOT / gi.SCRIPTS_DIR / name, REPO_ROOT, set(), links
            )
            for name in ("work_tracker.py", "grill.py", "standup.py")
        ]
        problems, coverage = gi.check_doc_drift(REPO_ROOT, modules)
        self.assertEqual(problems, [])
        self.assertGreater(sum(len(docs) for docs in coverage.values()), 0)

    def _write_synthetic_repo(
        self,
        root: Path,
        doc_invocation: str,
        doc_relpath: str = "claude/commands/foo.md",
        source: str | None = None,
    ) -> None:
        scripts = root / gi.SCRIPTS_DIR
        scripts.mkdir(parents=True)
        (scripts / "foo.py").write_text(
            textwrap.dedent(
                source
                or '''\
                #!/usr/bin/env python3
                """foo.py — test fixture."""
                import argparse

                def main() -> None:
                    parser = argparse.ArgumentParser(prog="foo")
                    sub = parser.add_subparsers(dest="command")
                    run = sub.add_parser("run")
                    run.add_argument("--slow", action="store_true")

                if __name__ == "__main__":
                    main()
                '''
            ),
            encoding="utf-8",
        )
        doc = root / doc_relpath
        doc.parent.mkdir(parents=True, exist_ok=True)
        doc.write_text(doc_invocation, encoding="utf-8")
        for harness in ("copilot", "opencode", "agy"):
            (root / harness).mkdir()

    def test_synthetic_repo_with_matching_doc_has_no_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_synthetic_repo(root, "Use `foo.py run --slow` to go.\n")
            links = gi.load_link_table(root)
            module = gi.analyze_module(
                scripts_path(root, "foo.py"), root, {"foo"}, links
            )
            problems, _ = gi.check_doc_drift(root, [module])
            self.assertEqual(problems, [])

    def test_inherited_flags_and_help_are_clean_while_bogus_flag_drifts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_synthetic_repo(
                root,
                "Use `foo.py run --all --help` to go.\n"
                "Use `foo.py run --fast` to go.\n",
                source='''\
                #!/usr/bin/env python3
                """foo.py — inherited flags fixture."""
                import argparse

                def main() -> None:
                    parser = argparse.ArgumentParser(prog="foo")
                    sub = parser.add_subparsers(dest="command")
                    parent = argparse.ArgumentParser(add_help=False)
                    parent.add_argument("--all", action="store_true")
                    run = sub.add_parser("run", parents=[parent])
                    run.add_argument("--slow", action="store_true")

                if __name__ == "__main__":
                    main()
                ''',
            )
            links = gi.load_link_table(root)
            module = gi.analyze_module(
                scripts_path(root, "foo.py"), root, {"foo"}, links
            )
            problems, coverage = gi.check_doc_drift(root, [module])
            self.assertEqual(len(problems), 1)
            self.assertIn("--fast", problems[0].detail)
            self.assertEqual(coverage["foo.py"]["claude/commands/foo.md"], False)

    def test_synthetic_repo_with_a_drifted_flag_is_caught(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_synthetic_repo(root, "Use `foo.py run --fast` to go.\n")
            links = gi.load_link_table(root)
            module = gi.analyze_module(
                scripts_path(root, "foo.py"), root, {"foo"}, links
            )
            problems, _ = gi.check_doc_drift(root, [module])
            self.assertEqual(len(problems), 1)
            self.assertIn("--fast", problems[0].detail)

    def test_discover_doc_paths_includes_codex_skill_docs(self) -> None:
        """Codex is one of the registry harnesses, so its SKILL.md docs must be
        discovered — the bug this guards is codex silently dropping out of the
        discovery scan even though codex skills are generated and installed."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_synthetic_repo(
                root,
                "Use `foo.py run --slow` to go.\n",
                doc_relpath="codex/skills/foo/SKILL.md",
            )
            discovered = gi.discover_doc_paths(root)
            self.assertIn(
                root / "codex" / "skills" / "foo" / "SKILL.md", discovered
            )

    def test_codex_skill_doc_drift_is_caught(self) -> None:
        """An invalid invocation shown only in a Codex skill doc must be reported
        as drift, naming that doc — this is the isolated (fingerprint-free)
        proof that codex docs participate in invocation scanning."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_synthetic_repo(
                root,
                "Use `foo.py run --fast` to go.\n",
                doc_relpath="codex/skills/foo/SKILL.md",
            )
            links = gi.load_link_table(root)
            module = gi.analyze_module(
                scripts_path(root, "foo.py"), root, {"foo"}, links
            )
            problems, coverage = gi.check_doc_drift(root, [module])
            self.assertEqual(len(problems), 1)
            self.assertEqual(problems[0].doc, "codex/skills/foo/SKILL.md")
            self.assertIn("--fast", problems[0].detail)
            self.assertEqual(list(coverage["foo.py"]), ["codex/skills/foo/SKILL.md"])

    @pytest.mark.allow_real_subprocess
    def test_check_exits_3_for_codex_skill_doc_drift(self) -> None:
        """End-to-end: the ONLY drifted invocation in the repo lives in a Codex
        skill doc, and `--check` must name that doc on stderr.

        Asserting the specific doc-drift line matters: with no INTERFACES.md and
        no fingerprints file on disk, exit 3 would also be reachable from the
        contract-fingerprint branch (an unmatched `cmd_run` handler, then a
        missing recorded fingerprint), so the exit code alone cannot prove codex
        docs were scanned.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_synthetic_repo(
                root,
                "Use `foo.py run --fast` to go.\n",
                doc_relpath="codex/skills/foo/SKILL.md",
            )
            result = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / gi.SCRIPTS_DIR / "gen_interfaces.py"),
                    "--check",
                    "--repo-root",
                    str(root),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 3, result.stderr)
            self.assertIn("doc drift", result.stderr)
            self.assertIn("codex/skills/foo/SKILL.md", result.stderr)

    @pytest.mark.allow_real_subprocess
    def test_check_exits_3_for_doc_drift_even_when_the_file_is_also_stale(
        self,
    ) -> None:
        """A stale INTERFACES.md must never mask a doc-drift finding under
        it (round 3 caught this: rendering the coverage section into a
        document that also differs from disk could make the generic
        stale-file exit 1 fire first and hide the real, differently-fixed
        doc-drift problem underneath it)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_synthetic_repo(root, "Use `foo.py run --fast` to go.\n")
            # deliberately no INTERFACES.md on disk -- the file is "stale"
            # (missing) *and* a doc has drifted, at the same time
            result = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / gi.SCRIPTS_DIR / "gen_interfaces.py"),
                    "--check",
                    "--repo-root",
                    str(root),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 3, result.stderr)
            self.assertIn("--fast", result.stderr)


class ContractFingerprintTests(unittest.TestCase):
    """The `--check`/`--update-fingerprints` semantic-doc-drift layer."""

    def _write_synthetic_repo(
        self, root: Path, doc_invocation: str, handler_body: str = "pass\n"
    ) -> None:
        scripts = root / gi.SCRIPTS_DIR
        scripts.mkdir(parents=True, exist_ok=True)
        (scripts / "foo.py").write_text(
            textwrap.dedent(
                f'''\
                #!/usr/bin/env python3
                """foo.py — test fixture."""
                import argparse

                def main() -> None:
                    parser = argparse.ArgumentParser(prog="foo")
                    sub = parser.add_subparsers(dest="command")
                    run = sub.add_parser("run", help="run it")
                    run.add_argument("--slow", action="store_true")

                def cmd_run(args) -> None:
                    {handler_body}

                if __name__ == "__main__":
                    main()
                '''
            ),
            encoding="utf-8",
        )
        commands = root / "claude" / "commands"
        commands.mkdir(parents=True, exist_ok=True)
        (commands / "foo.md").write_text(doc_invocation, encoding="utf-8")
        for harness in ("copilot", "opencode", "agy"):
            (root / harness).mkdir(exist_ok=True)

    def _modules_and_coverage(
        self, root: Path
    ) -> tuple[list[gi.ModuleInterface], dict[str, dict[str, bool]]]:
        links = gi.load_link_table(root)
        module = gi.analyze_module(scripts_path(root, "foo.py"), root, {"foo"}, links)
        _, coverage = gi.check_doc_drift(root, [module])
        return [module], coverage

    def test_missing_fingerprints_file_loads_as_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(gi.load_contract_fingerprints(Path(tmp)), {})

    def test_malformed_json_loads_as_empty_not_a_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / gi.SCRIPTS_DIR).mkdir(parents=True)
            (root / gi.CONTRACT_FINGERPRINTS_PATH).write_text(
                "{not valid json", encoding="utf-8"
            )
            self.assertEqual(gi.load_contract_fingerprints(root), {})

    def test_no_recorded_fingerprint_is_a_problem_not_a_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_synthetic_repo(root, "Use `foo.py run --slow` to go.\n")
            modules, coverage = self._modules_and_coverage(root)
            problems = gi.check_contract_fingerprints(root, modules, coverage)
            self.assertEqual(len(problems), 1)
            self.assertEqual(problems[0].kind, "mismatch")
            self.assertIn("no prior fingerprint", problems[0].message)

    def test_matching_recorded_fingerprint_has_no_problem(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_synthetic_repo(root, "Use `foo.py run --slow` to go.\n")
            gi.write_contract_fingerprints(root)
            modules, coverage = self._modules_and_coverage(root)
            problems = gi.check_contract_fingerprints(root, modules, coverage)
            self.assertEqual(problems, [])

    def test_changed_handler_docstring_is_a_mismatch_with_a_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_synthetic_repo(
                root, "Use `foo.py run --slow` to go.\n", handler_body='"""Old."""\n'
            )
            gi.write_contract_fingerprints(root)
            self._write_synthetic_repo(
                root, "Use `foo.py run --slow` to go.\n", handler_body='"""New."""\n'
            )
            modules, coverage = self._modules_and_coverage(root)
            problems = gi.check_contract_fingerprints(root, modules, coverage)
            self.assertEqual(len(problems), 1)
            self.assertEqual(problems[0].kind, "mismatch")
            self.assertIn("Old", problems[0].message)
            self.assertIn("New", problems[0].message)

    def test_unmatched_leaf_handler_is_reported_distinctly_and_blocks_comparison(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_synthetic_repo(root, "Use `foo.py run --slow` to go.\n")
            # rename the handler so cmd_run no longer resolves
            source = scripts_path(root, "foo.py").read_text(encoding="utf-8")
            scripts_path(root, "foo.py").write_text(
                source.replace("def cmd_run", "def cmd_run_renamed"), encoding="utf-8"
            )
            modules, coverage = self._modules_and_coverage(root)
            problems = gi.check_contract_fingerprints(root, modules, coverage)
            self.assertEqual(len(problems), 1)
            self.assertEqual(problems[0].kind, "unmatched-handler")
            self.assertIn("run", problems[0].message)

    def test_update_fingerprints_seeds_a_file_check_then_accepts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_synthetic_repo(root, "Use `foo.py run --slow` to go.\n")
            written = gi.write_contract_fingerprints(root)
            self.assertIn("foo.py", written)
            on_disk = json.loads(
                (root / gi.CONTRACT_FINGERPRINTS_PATH).read_text(encoding="utf-8")
            )
            self.assertEqual(on_disk, written)
            modules, coverage = self._modules_and_coverage(root)
            self.assertEqual(
                gi.check_contract_fingerprints(root, modules, coverage), []
            )

    def test_update_fingerprints_drops_a_script_no_longer_referenced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_synthetic_repo(root, "Use `foo.py run --slow` to go.\n")
            gi.write_contract_fingerprints(root)
            (root / "claude" / "commands" / "foo.md").write_text(
                "no longer mentions the script\n", encoding="utf-8"
            )
            written = gi.write_contract_fingerprints(root)
            self.assertNotIn("foo.py", written)

    @pytest.mark.allow_real_subprocess
    def test_check_exits_3_on_fingerprint_mismatch_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_synthetic_repo(
                root, "Use `foo.py run --slow` to go.\n", handler_body='"""Old."""\n'
            )
            update = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / gi.SCRIPTS_DIR / "gen_interfaces.py"),
                    "--update-fingerprints",
                    "--repo-root",
                    str(root),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(update.returncode, 0, update.stderr)
            self._write_synthetic_repo(
                root, "Use `foo.py run --slow` to go.\n", handler_body='"""New."""\n'
            )
            # avoid the unrelated stale-INTERFACES.md exit-1 path masking this
            gi.build_document(root)
            result = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / gi.SCRIPTS_DIR / "gen_interfaces.py"),
                    "--check",
                    "--repo-root",
                    str(root),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 3, result.stderr)
            self.assertIn("contract", result.stderr.lower())
            self.assertIn("update-fingerprints", result.stderr)

    @pytest.mark.allow_real_subprocess
    def test_dropped_inherited_link_is_reported_by_check(self) -> None:
        source = '''\
            #!/usr/bin/env python3
            """foo.py — inherited-flag fixture."""
            import argparse


            def cmd_add(args) -> None:
                """Add it."""


            def main() -> None:
                parser = argparse.ArgumentParser(prog="foo")
                mode_parent = argparse.ArgumentParser(add_help=False)
                mode_parent.add_argument(
                    "--mode", choices=["alpha", "beta"], help="pick a mode"
                )
                sub = parser.add_subparsers(dest="command")
                add = sub.add_parser("add", parents=[mode_parent])
                add.add_argument("id")


            if __name__ == "__main__":
                main()
            '''
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scripts = root / gi.SCRIPTS_DIR
            scripts.mkdir(parents=True)
            (scripts / "foo.py").write_text(
                textwrap.dedent(source), encoding="utf-8"
            )
            commands = root / "claude" / "commands"
            commands.mkdir(parents=True)
            (commands / "foo.md").write_text(
                "Use `foo.py add <id>` to go.\n", encoding="utf-8"
            )
            for harness in ("copilot", "opencode", "agy"):
                (root / harness).mkdir(exist_ok=True)

            update = self._run_generator(root, "--update-fingerprints")
            self.assertEqual(update.returncode, 0, update.stderr)
            (root / "INTERFACES.md").write_text(
                gi.build_document(root), encoding="utf-8"
            )
            baseline = self._run_generator(root, "--check")
            self.assertEqual(baseline.returncode, 0, baseline.stderr)

            current = (scripts / "foo.py").read_text(encoding="utf-8")
            self.assertIn('"add", parents=[mode_parent]', current)
            (scripts / "foo.py").write_text(
                current.replace(
                    '"add", parents=[mode_parent]', '"add"'
                ),
                encoding="utf-8",
            )
            (root / "INTERFACES.md").write_text(
                gi.build_document(root), encoding="utf-8"
            )
            drifted = self._run_generator(root, "--check")
            self.assertEqual(drifted.returncode, 3, drifted.stderr)
            self.assertIn("foo.py", drifted.stderr)
            removed = [
                line
                for line in drifted.stderr.splitlines()
                if line.startswith("-arg add --mode")
            ]
            self.assertEqual(len(removed), 1, drifted.stderr)
            self.assertIn("choices: alpha, beta", removed[0])
            self.assertNotIn("+arg add --mode", drifted.stderr)

    def _write_converted_repo(self, root: Path, bad_value: str = "bad") -> None:
        scripts = root / gi.SCRIPTS_DIR
        scripts.mkdir(parents=True, exist_ok=True)
        (scripts / "foo.py").write_text(
            textwrap.dedent(
                f'''\
                #!/usr/bin/env python3
                """foo.py — test fixture."""
                import argparse
                import failure_contract


                class Outcome(StrEnum):
                    BAD = "{bad_value}"
                    INTERRUPTED = "interrupted"
                    UNCLASSIFIED = "unclassified"


                _ADVICE = {{
                    Outcome.BAD: "fix it",
                    Outcome.INTERRUPTED: "rerun",
                    Outcome.UNCLASSIFIED: "report it",
                }}


                def cmd_run(args) -> None:
                    """Run it."""


                def main() -> None:
                    parser = argparse.ArgumentParser(prog="foo")
                    sub = parser.add_subparsers(dest="command")
                    run = sub.add_parser("run", help="run it")
                    run.add_argument("--slow", action="store_true")
                    failure_contract.run_command(
                        "foo", lambda: None, advice=_ADVICE
                    )


                if __name__ == "__main__":
                    main()
                '''
            ),
            encoding="utf-8",
        )
        commands = root / "claude" / "commands"
        commands.mkdir(parents=True, exist_ok=True)
        (commands / "foo.md").write_text(
            "Use `foo.py run --slow` to go.\n", encoding="utf-8"
        )
        for harness in ("copilot", "opencode", "agy"):
            (root / harness).mkdir(exist_ok=True)

    def _run_generator(self, root: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / gi.SCRIPTS_DIR / "gen_interfaces.py"),
                *args,
                "--repo-root",
                str(root),
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    @pytest.mark.allow_real_subprocess
    def test_state_rename_makes_check_exit_3_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_converted_repo(root)
            update = self._run_generator(root, "--update-fingerprints")
            self.assertEqual(update.returncode, 0, update.stderr)
            (root / "INTERFACES.md").write_text(
                gi.build_document(root), encoding="utf-8"
            )
            baseline = self._run_generator(root, "--check")
            self.assertEqual(baseline.returncode, 0, baseline.stderr)

            self._write_converted_repo(root, bad_value="bad2")
            (root / "INTERFACES.md").write_text(
                gi.build_document(root), encoding="utf-8"
            )
            drifted = self._run_generator(root, "--check")
            self.assertEqual(drifted.returncode, 3, drifted.stderr)
            self.assertIn("failure states", drifted.stderr)
            self.assertIn("update-fingerprints", drifted.stderr)

            recorded = json.loads(
                (root / gi.CONTRACT_FINGERPRINTS_PATH).read_text(encoding="utf-8")
            )
            self.assertTrue(
                any("failure states" in line for line in recorded["foo.py"])
            )

            self._run_generator(root, "--update-fingerprints")
            (root / "INTERFACES.md").write_text(
                gi.build_document(root), encoding="utf-8"
            )
            restored = self._run_generator(root, "--check")
            self.assertEqual(restored.returncode, 0, restored.stderr)

    @pytest.mark.allow_real_subprocess
    def test_unreadable_declaration_exits_3_and_preserves_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_converted_repo(root)
            self._run_generator(root, "--update-fingerprints")
            before = (root / gi.CONTRACT_FINGERPRINTS_PATH).read_bytes()

            source = scripts_path(root, "foo.py").read_text(encoding="utf-8")
            scripts_path(root, "foo.py").write_text(
                source.replace("advice=_ADVICE", "advice=_build()"), encoding="utf-8"
            )
            (root / "INTERFACES.md").write_text(
                gi.build_document(root), encoding="utf-8"
            )

            check = self._run_generator(root, "--check")
            self.assertEqual(check.returncode, 3, check.stderr)
            self.assertIn("unreadable", check.stderr.lower())

            update = self._run_generator(root, "--update-fingerprints")
            self.assertEqual(update.returncode, 3, update.stderr)
            after = (root / gi.CONTRACT_FINGERPRINTS_PATH).read_bytes()
            self.assertEqual(before, after)

    def test_check_fingerprints_fingerprints_a_doc_named_no_cli_module(self) -> None:
        # A doc-named script with no argparse model is still fingerprinted
        # through the state-only path, not silently dropped like a library.
        module = gi.ModuleInterface(
            relpath="agent-scripts/foo.py",
            purpose="foo",
            exit_codes=[1],
            declared_states=[gi.DeclaredState("bad", False)],
        )
        with tempfile.TemporaryDirectory() as tmp:
            problems = gi.check_contract_fingerprints(
                Path(tmp), [module], {"foo.py": {}}
            )
        self.assertEqual(len(problems), 1)
        self.assertEqual(problems[0].kind, "mismatch")


class SkillMentionTests(unittest.TestCase):
    def write(self, name: str, text: str) -> Path:
        directory = Path(tempfile.mkdtemp())
        target = directory / f"{name}.md"
        target.write_text(text, encoding="utf-8")
        return target

    def test_plain_whole_word_mention_is_found(self) -> None:
        source = self.write("backlog-item", "See also /spec for details.\n")
        self.assertEqual(
            gi.extract_skill_mentions(source, ["backlog-item", "spec"]), ["spec"]
        )

    def test_mention_inside_a_longer_word_is_not_found(self) -> None:
        source = self.write("backlog-item", "Write a specific specification.\n")
        self.assertEqual(
            gi.extract_skill_mentions(source, ["backlog-item", "spec"]), []
        )

    def test_skill_never_mentions_itself(self) -> None:
        source = self.write("spec", "This is the spec skill. Use /spec.\n")
        self.assertEqual(gi.extract_skill_mentions(source, ["spec", "grill-me"]), [])


def scripts_path(root: Path, name: str) -> Path:
    """Return the path to a script under ``root``'s ``SCRIPTS_DIR``."""
    return root / gi.SCRIPTS_DIR / name


class GeneratedDocumentTests(unittest.TestCase):
    @pytest.mark.allow_real_subprocess
    def test_document_has_every_module_section(self) -> None:
        document = gi.build_document(REPO_ROOT)
        script_dir = REPO_ROOT / gi.SCRIPTS_DIR
        modules = sorted(
            path
            for path in script_dir.glob("*.py")
            if not path.name.startswith("test_")
        )
        impl_names = set()
        for path in modules:
            resolved, _ = gi.resolve_script_source(path)
            if resolved != path:
                impl_names.add(resolved.name)
        for module in modules:
            if module.name in impl_names:
                continue  # thin-launcher impl: documented via its launcher's entry
            self.assertIn(f"### `agent-scripts/{module.name}`", document)
        for name in gi.ROOT_ENTRYPOINTS:
            self.assertIn(f"### `{name}`", document)

    def test_install_py_is_credited_to_its_tests_in_the_test_directory(self) -> None:
        self.assertIn(
            "test/test_install.py", gi.find_tests(REPO_ROOT / "install.py", REPO_ROOT)
        )

    def test_interface_failure_states_and_exit_codes_are_declared(self) -> None:
        document = (REPO_ROOT / gi.OUTPUT_NAME).read_text(encoding="utf-8")
        expected = {
            "grill.py": (
                {"no-session", "ambiguous-session", "session-damaged", "force-needed"},
                {1, 2},
            ),
            "decision_registry.py": (
                {
                    "legacy-store",
                    "registry-path",
                    "registry-unreadable",
                    "session-damaged",
                },
                {1, 2},
            ),
            "to_tickets_runner.py": (
                {
                    "batch-invalid",
                    "stale-state",
                    "slug-collision",
                    "machine-id",
                    "store-unreadable",
                },
                {1, 2, 3},
            ),
        }
        for module, (states, codes) in expected.items():
            start = document.index(f"### `agent-scripts/{module}`")
            section = document[start:]
            next_section = section.find("\n### ", len(f"### `agent-scripts/{module}`"))
            if next_section != -1:
                section = section[:next_section]
            state_line = next(
                line for line in section.splitlines() if "Failure states:" in line
            )
            found_states = set(re.findall(r"`([^`]+)`", state_line))
            self.assertLessEqual(states, found_states, module)
            codes_line = next(
                line for line in section.splitlines() if "Explicit exit codes:" in line
            )
            found_codes = {int(value) for value in re.findall(r"`(\d+)`", codes_line)}
            self.assertEqual(found_codes, codes, module)

    @pytest.mark.allow_real_subprocess
    def test_committed_interfaces_md_is_not_stale(self) -> None:
        committed = (REPO_ROOT / gi.OUTPUT_NAME).read_text(encoding="utf-8")
        self.assertEqual(
            committed,
            gi.build_document(REPO_ROOT),
            f"{gi.OUTPUT_NAME} is stale — run "
            f"`python3 {gi.SCRIPTS_DIR}/gen_interfaces.py`",
        )

    @pytest.mark.allow_real_subprocess  # build_document runs git ls-files via tracked_files: read-only, executes none of the documented scripts
    def test_shared_helpers_are_pointed_at_and_listed(self) -> None:
        # Guards the seam that stops a new private helper being written next to
        # a shared one that already exists: the inventory an author is sent to
        # points at cli_common before the module table, and every public
        # cli_common function appears there with its parameters and summary.
        document = gi.build_document(REPO_ROOT)
        anchor = gi.anchor("agent-scripts/cli_common.py")

        section_one = document.split("## 1. Shared scripts (`agent-scripts/`)", 1)[1]
        pointer = section_one.strip().split("\n\n", 1)[0]
        self.assertFalse(
            pointer.startswith("|"),
            "the module table is the first paragraph: the pointer is missing",
        )
        self.assertIn(f"](#{anchor})", pointer)
        self.assertIn("cli_common.py", pointer)

        nodes = {
            node.name: node
            for node in ast.parse(
                (REPO_ROOT / "agent-scripts" / "cli_common.py").read_text(
                    encoding="utf-8"
                )
            ).body
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and not node.name.startswith("_")
            and node.name != "main"
        }
        rows = public_function_rows(document, "agent-scripts/cli_common.py")
        rendered: dict[str, tuple[str, str | None]] = {}
        for row in rows:
            match = PUBLIC_FUNCTION_ROW_RE.match(row)
            self.assertIsNotNone(match, f"malformed Public functions row: {row!r}")
            signature, summary = match.group("signature"), match.group("summary")
            name_match = FUNCTION_NAME_RE.match(signature)
            self.assertIsNotNone(name_match, f"unparseable signature: {signature!r}")
            name = name_match.group(1)
            self.assertNotIn(name, rendered, f"{name} listed twice")
            rendered[name] = (signature, summary)
        self.assertEqual(sorted(rendered), sorted(nodes))

        for name, node in nodes.items():
            signature, summary = rendered[name]
            self.assertEqual(
                signature.count("("),
                signature.count(")"),
                f"unbalanced parentheses in {signature!r}",
            )
            self.assertEqual(
                signature.startswith("async def "),
                isinstance(node, ast.AsyncFunctionDef),
                name,
            )
            parameter_list = signature[signature.index("(") : signature.rindex(")") + 1]
            parameters = node.args.posonlyargs + node.args.args + node.args.kwonlyargs
            for parameter in [*parameters, node.args.vararg, node.args.kwarg]:
                if parameter is not None:
                    self.assertIn(parameter.arg, parameter_list, name)
            if node.returns is not None:
                self.assertIn(f"-> {ast.unparse(node.returns)}", signature, name)
            docstring = ast.get_docstring(node)
            if not docstring:
                self.assertIsNone(summary, name)
                continue
            first_paragraph = " ".join(docstring.strip().split("\n\n", 1)[0].split())
            self.assertTrue(summary, f"{name} lost its docstring summary")
            self.assertIn(" ".join(summary.split()), first_paragraph, name)

    def test_agent_scripts_agents_md_sends_authors_to_the_shared_helpers(self) -> None:
        # Wording test (test/AGENTS.md's wording-test exception): what it
        # protects is the instruction an author acts on — check cli_common's
        # public functions before writing a helper — not the sentence itself.
        text = (REPO_ROOT / "agent-scripts" / "AGENTS.md").read_text(encoding="utf-8")
        headings = [
            line
            for line in text.splitlines()
            if line.startswith("## ") and "cli_common" in line
        ]
        self.assertTrue(headings, "agent-scripts/AGENTS.md has no cli_common section")
        rest = text.split(headings[0], 1)[1]
        section = rest.split("\n## ", 1)[0]
        self.assertIn("INTERFACES.md", section)
        self.assertIn("public functions", section.lower())


PUBLIC_FUNCTION_ROW_RE = re.compile(r"`(?P<signature>[^`]+)`(?: — (?P<summary>.+))?")
FUNCTION_NAME_RE = re.compile(r"(?:async def )?([A-Za-z_][A-Za-z0-9_]*)\(")


def public_function_rows(document: str, relpath: str) -> list[str]:
    """Return the bullet lines under one module's ``Public functions`` heading."""
    block = document.split(f"### `{relpath}`", 1)[1]
    block = re.split(r"^#{1,3} ", block, maxsplit=1, flags=re.MULTILINE)[0]
    rows: list[str] = []
    collecting = False
    for line in block.splitlines():
        if line.startswith("- Public functions:"):
            collecting = True
            continue
        if collecting and line.startswith("  - "):
            rows.append(line[4:])
        elif collecting:
            break
    return rows


if __name__ == "__main__":
    test_bootstrap.run_unittest_main(verbosity=1)
