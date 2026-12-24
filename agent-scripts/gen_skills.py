#!/usr/bin/env python3
"""gen_skills.py — regenerate the generated skill copies (every skill in
`SKILLS`) from one template per skill, plus a shared per-harness capability
table. Each skill covers the harnesses listed for it in `SKILL_HARNESSES`:
most cover every harness in `harness_spec.ALL_NAMES`; foreman covers only
claude/copilot — see AGENTS.md's "Harness maintenance tiers" section.

dashboard/recap/grill-me/backlog-item used to live as hand-forked copies,
one per harness, with no mechanism keeping them in sync (see `meta-pi-skill-content-mismatch`'s
backlog record for the drift this caused: Pi's copies were reused from
agy's, describing agy's constraints — no structured multi-choice widget, no
SessionStart hook — that are factually wrong for Pi, which has both).
spec/standup/to-tickets had the same drift for Pi specifically
(`meta-pi-residual-skill-drift`). This script replaces those copies with
generated output: one body template per skill
(`TEMPLATE_PATHS`, with per-harness `TEMPLATE_PATH_OVERRIDES`)
plus the shared `CAPABILITY_TABLE` below, mirroring
`gen_adversarial_review.py`'s generator/--check/--stdout shape for the
adversarial-review skill (which this script does not touch — a separate,
already-working generator, decision recorded in the plan this script
implements).

Unlike `gen_adversarial_review.py`'s single-template, prose-heavy body (where a
textwrap reflow pass is safe), these skills' bodies lean heavily on
numbered/bulleted lists with no blank line between items — reflowing those
by joining lines with `textwrap.fill` would merge list items into one
paragraph and corrupt the list. `render_body` here is therefore a plainer,
non-reflowing substitution: every line is substituted in place and emitted
verbatim, with the one exception (a whole-line `{{TOKEN}}`) allowed to carry
a multi-line value of its own, same as `gen_adversarial_review.py`'s
`WHOLE_LINE_PLACEHOLDER` mechanism.

Usage:
    python3 agent-scripts/gen_skills.py            rewrite every copy
    python3 agent-scripts/gen_skills.py --check     exit 1 if any copy is stale
    python3 agent-scripts/gen_skills.py --stdout    print the rendered copies,
                                                       write nothing

Flags: --check, --stdout, --repo-root <path>, --quiet/-q, --verbose/-v.
Env vars: none.
Files read: <repo>/templates/*.md.tmpl — each (skill, harness) pair's
template per `template_path_for` (`TEMPLATE_PATHS` plus
`TEMPLATE_PATH_OVERRIDES`).
Files written: every path in `OUTPUT_PATHS` — one copy per (skill, harness)
pair in `SKILL_HARNESSES`, at that harness's skill path, plus the synthetic
harnesses' second surfaces: "pi-prompt" (pi/prompts/<name>.md) and
"opencode-skill" (opencode/skills/<name>/SKILL.md) for the skills that list
them (skipped by --check and --stdout).
Exit codes: 0 success; 1 --check found stale output; 2 bad usage.

Requires Python 3.12+.
"""

import difflib
import re
import sys
from enum import StrEnum
from pathlib import Path

import cli_common
import copilot_work_python
import failure_contract
import harness_spec

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "none"


class SkillState(StrEnum):
    """Classified failures from the skill generator."""

    MISSING_TEMPLATE = "missing-template"
    INVALID_OVERRIDE = "invalid-override"
    STALE = "stale"


_ADVICE: dict[SkillState | failure_contract.SharedState, str] = {
    SkillState.MISSING_TEMPLATE: "check the repository root and restore its named template",
    SkillState.INVALID_OVERRIDE: "correct the named template override in gen_skills.py",
    SkillState.STALE: "run python3 agent-scripts/gen_skills.py",
    failure_contract.SharedState.USAGE: "run with --help, correct the arguments, then rerun",
    failure_contract.SharedState.INTERRUPTED: "rerun unless it was deliberate",
    failure_contract.SharedState.UNCLASSIFIED: "stop and report the error above",
}

SKILLS = (
    "dashboard",
    "recap",
    "grill-me",
    "backlog-item",
    "make-skill",
    "spec",
    "standup",
    "to-tickets",
    "foreman",
    "analyze-sessions",
    "guidance-audit",
    "review-diff",
    "land",
    "obe-triage",
    "retro",
    "shunt-artifacts",
    "toolkit-help",
    "make-verify-skill",
)
HARNESSES = harness_spec.ALL_NAMES

# Per skill, which harnesses get a generated copy. All 6 harnesses are in
# _ACTIVE_TIER (full active parity, decided 2026-09-08). foreman deviates:
# claude/copilot only, the harnesses a foreman session runs in.
_ACTIVE_TIER = HARNESSES
# Every gen_skills.py-managed skill except foreman gets a second pi output --
# pi/prompts/{name}.md, the "pi-prompt" synthetic harness (see
# TEMPLATE_PATH_OVERRIDES) -- alongside their pi/skills/{name}/SKILL.md.
#
# opencode likewise has two surfaces: `opencode/command/{name}.md` (its
# `/name` slash command) and `opencode/skills/{name}/SKILL.md`, which its
# native `skill({ name })` tool loads. The "opencode-skill" synthetic harness
# renders the second one, for the skills other skills load that way on
# opencode (spec, grill-me, review-diff, land). spec and grill-me used to be
# hand-kept there and drifted from their generated command copies, so a
# delegated `skill({ name: "spec" })` load got stale instructions.
# adversarial-review's opencode skill copy is gen_adversarial_review.py's, not this
# script's.
SYNTHETIC_HARNESSES = ("pi-prompt", "opencode-skill")
SKILL_HARNESSES: dict[str, tuple[str, ...]] = {
    "dashboard": HARNESSES + ("pi-prompt",),
    "recap": HARNESSES + ("pi-prompt",),
    "grill-me": HARNESSES + ("pi-prompt", "opencode-skill"),
    "backlog-item": HARNESSES + ("pi-prompt",),
    "make-skill": HARNESSES + ("pi-prompt",),
    "spec": _ACTIVE_TIER + ("pi-prompt", "opencode-skill"),
    "standup": _ACTIVE_TIER + ("pi-prompt",),
    "to-tickets": _ACTIVE_TIER + ("pi-prompt",),
    "foreman": ("claude", "copilot"),
    "analyze-sessions": HARNESSES + ("pi-prompt",),
    "guidance-audit": HARNESSES + ("pi-prompt",),
    "review-diff": HARNESSES + ("pi-prompt", "opencode-skill"),
    "land": HARNESSES + ("pi-prompt", "opencode-skill"),
    "obe-triage": HARNESSES + ("pi-prompt",),
    "retro": HARNESSES + ("pi-prompt",),
    "shunt-artifacts": HARNESSES + ("pi-prompt", "opencode-skill"),
    "toolkit-help": HARNESSES + ("pi-prompt",),
    "make-verify-skill": HARNESSES + ("pi-prompt",),
}

TEMPLATE_PATHS: dict[str, str] = {
    "dashboard": "templates/dashboard.md.tmpl",
    "recap": "templates/recap.md.tmpl",
    "grill-me": "templates/grill_me.md.tmpl",
    "backlog-item": "templates/backlog_item.md.tmpl",
    "make-skill": "templates/make_skill.md.tmpl",
    "spec": "templates/spec.md.tmpl",
    "standup": "templates/standup.md.tmpl",
    "to-tickets": "templates/to_tickets.md.tmpl",
    "foreman": "templates/foreman.md.tmpl",
    "analyze-sessions": "templates/analyze_sessions.md.tmpl",
    "guidance-audit": "templates/guidance_audit.md.tmpl",
    "review-diff": "templates/review_diff.md.tmpl",
    "land": "templates/land.md.tmpl",
    "obe-triage": "templates/obe_triage.md.tmpl",
    "retro": "templates/retro.md.tmpl",
    "shunt-artifacts": "templates/shunt_artifacts.md.tmpl",
    "toolkit-help": "templates/toolkit_help.md.tmpl",
    "make-verify-skill": "templates/make_verify_skill.md.tmpl",
}

# Per-(skill, harness) template overrides. Pi has two output surfaces per
# skill: `pi/prompts/{name}.md` binds pi's literal `/name` slash command
# (prompt-template mechanism), and `pi/skills/{name}/SKILL.md` binds
# `/skill:name` or semantic match. Some skills integrate pi-native
# extension tools (`work_tracker`, `grill`, `standup`, `question`, `delegate`)
# that the generic bash-oriented templates never
# reference. Both Pi surfaces (`pi` and `pi-prompt`) render from the dedicated
# native template for those skills, unifying Pi's behavior across `/name`
# and `/skill:name`. A skill absent below (e.g. `make-skill`) has no
# native-tool content, so both its pi outputs reuse its TEMPLATE_PATHS entry
# unchanged (same pattern gen_adversarial_review.py uses for adversarial-review).
TEMPLATE_PATH_OVERRIDES: dict[tuple[str, str], str] = {
    ("dashboard", "pi"): "templates/dashboard_pi_native.md.tmpl",
    ("recap", "pi"): "templates/recap_pi_native.md.tmpl",
    ("grill-me", "pi"): "templates/grill_me_pi_native.md.tmpl",
    ("backlog-item", "pi"): "templates/backlog_item_pi_native.md.tmpl",
    ("spec", "pi"): "templates/spec_pi_native.md.tmpl",
    ("standup", "pi"): "templates/standup_pi_native.md.tmpl",
    ("to-tickets", "pi"): "templates/to_tickets_pi_native.md.tmpl",
    ("review-diff", "pi"): "templates/review_diff_pi_native.md.tmpl",
    ("obe-triage", "pi"): "templates/obe_triage_pi_native.md.tmpl",
    ("dashboard", "pi-prompt"): "templates/dashboard_pi_native.md.tmpl",
    ("recap", "pi-prompt"): "templates/recap_pi_native.md.tmpl",
    ("grill-me", "pi-prompt"): "templates/grill_me_pi_native.md.tmpl",
    ("backlog-item", "pi-prompt"): "templates/backlog_item_pi_native.md.tmpl",
    ("spec", "pi-prompt"): "templates/spec_pi_native.md.tmpl",
    ("standup", "pi-prompt"): "templates/standup_pi_native.md.tmpl",
    ("to-tickets", "pi-prompt"): "templates/to_tickets_pi_native.md.tmpl",
    ("review-diff", "pi-prompt"): "templates/review_diff_pi_native.md.tmpl",
    ("obe-triage", "pi-prompt"): "templates/obe_triage_pi_native.md.tmpl",
}


def template_path_for(skill: str, harness: str) -> str:
    """Return the template path this (skill, harness) pair renders from."""
    return TEMPLATE_PATH_OVERRIDES.get((skill, harness), TEMPLATE_PATHS[skill])


def output_path_for(skill: str, harness: str) -> str:
    """Return the repo-relative file this (skill, harness) pair renders to."""
    if harness == "pi-prompt":
        return f"pi/prompts/{skill}.md"
    if harness == "opencode-skill":
        return f"opencode/skills/{skill}/SKILL.md"
    return harness_spec.HARNESSES[harness].skill_output_path(skill)


OUTPUT_PATHS: dict[tuple[str, str], str] = {
    (skill, harness): output_path_for(skill, harness)
    for skill in SKILLS
    for harness in SKILL_HARNESSES[skill]
}

# A line that is nothing but one `{{TOKEN}}` -- see render_body.
WHOLE_LINE_PLACEHOLDER = re.compile(r"\{\{[A-Z_]+\}\}")


def do_not_edit_marker(skill: str, harness: str) -> str:
    """Return this (skill, harness) pair's marker, naming its real template.

    Deliberately not a literal import of `gen_adversarial_review.DO_NOT_EDIT_MARKER`
    (that constant names `gen_adversarial_review.py` and a single template, both
    wrong here): this script drives many templates, and a developer editing
    the wrong one is a real failure mode a generic marker wouldn't prevent,
    so each marker names its own `.tmpl` path specifically -- via
    `template_path_for`, since a pi-prompt output can name a different
    template than its skill's other harnesses.
    """
    return (
        f"<!-- generated by agent-scripts/gen_skills.py — do not edit; "
        f"edit {template_path_for(skill, harness)} for shared wording or "
        "gen_skills.py's CAPABILITY_TABLE / *_PARAMS tables for "
        "harness-specific wording, then regenerate -->"
    )


# Derived from agent-scripts/harness_spec.py (single source of truth).
# The synthetic harnesses mirror their real harness's facts: "pi-prompt" is
# pi, "opencode-skill" is opencode.
CAPABILITY_TABLE: dict[str, dict[str, str | bool]] = {
    name: spec.capability_facts() for name, spec in harness_spec.HARNESSES.items()
}
CAPABILITY_TABLE["pi-prompt"] = dict(CAPABILITY_TABLE["pi"])
CAPABILITY_TABLE["opencode-skill"] = dict(CAPABILITY_TABLE["opencode"])


def capability_tokens(harness: str) -> dict[str, str]:
    """Map the shared capability facts to the `{{TOKEN}}` names templates use."""
    facts = CAPABILITY_TABLE[harness]
    return {
        "INSTRUCTIONS_REF": str(facts["instructions_ref"]),
        "INSTRUCTIONS_REF_BARE": str(facts["instructions_ref_bare"]),
        "SKILL_REF_DIR": str(facts["skill_ref_dir"]),
        "PROBE_COMMAND": str(facts["probe_command"]),
        "COMMIT_SCOPE": str(facts["commit_scope"]),
        "SUBAGENT_TOOL": str(facts["subagent_tool"]),
    }


# ── rendering ────────────────────────────────────────────────────────────────


def apply_placeholders(text: str, values: dict[str, str]) -> str:
    """Replace every `{{TOKEN}}` in ``text`` with its harness-specific value."""
    for token, value in values.items():
        text = text.replace("{{" + token + "}}", value)
    return text


def render_body(template_text: str, values: dict[str, str]) -> str:
    """Render one harness's body: substitute placeholders, no reflow.

    A whole-line `{{TOKEN}}` (the entire stripped line is one placeholder)
    is replaced with its value verbatim, so that value can be empty, span
    multiple lines, or carry its own markdown (a list, a code fence) without
    the substitution result being re-wrapped. Every other line is substituted
    in place and emitted exactly as the template wrote it -- deliberately no
    `textwrap.fill` pass (unlike `gen_adversarial_review.py`'s `render_body`):
    these skills' bodies are numbered/bulleted lists with no blank line
    between items, and joining list-item lines into one paragraph before
    refilling would merge them into broken prose.
    """
    lines = template_text.splitlines()
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if WHOLE_LINE_PLACEHOLDER.fullmatch(stripped):
            out.append(apply_placeholders(stripped, values))
        else:
            out.append(apply_placeholders(line, values))
    return "\n".join(out).rstrip("\n") + "\n"


_COPILOT_SCRIPT_CALL_RE = re.compile(
    r"(?P<agent>WORK_TRACKER_AGENT=1 )?"
    r"python3 \{\{TOOLKIT_SCRIPTS\}\}/(?P<script>[A-Za-z0-9_-]+\.py)"
    r"(?P<subcommand> [A-Za-z0-9_-]+)?\b"
)


def rewrite_copilot_script_calls(text: str) -> str:
    """Rewrite standard toolkit script invocations to ``copilot-work-python``."""

    def replace(match: re.Match[str]) -> str:
        script = match.group("script")
        subcommand_token = match.group("subcommand") or ""
        subcommand = subcommand_token.strip()
        if (script, subcommand) in copilot_work_python.REFUSED_SUBCOMMANDS:
            return match.group(0)
        if match.group("agent"):
            if script != "work_tracker.py":
                raise ValueError(
                    f"WORK_TRACKER_AGENT=1 is only supported with work_tracker.py, got {script}"
                )
            return f"{harness_spec.COPILOT_WORK_TRACKER_AGENT_PREFIX}{script}{subcommand_token}"
        return f"{harness_spec.COPILOT_SCRIPT_PREFIX}{script}{subcommand_token}"

    return _COPILOT_SCRIPT_CALL_RE.sub(replace, text)


def render_one(skill: str, harness: str, template_text: str, params: dict) -> str:
    """Render one (skill, harness) pair's complete file."""
    values = {**capability_tokens(harness), **params}
    frontmatter = values.pop("FRONTMATTER")
    body = render_body(template_text, values)
    text = f"{frontmatter}\n{do_not_edit_marker(skill, harness)}\n\n{body}"
    if harness == "copilot":
        text = rewrite_copilot_script_calls(text)
    return harness_spec.apply_toolkit_path_tokens(text)


def render_all(
    repo_root: Path, skill_params: dict[str, dict[str, dict]]
) -> dict[str, str]:
    """Render every (skill, harness) pair, keyed by its repo-relative output path."""
    rendered: dict[str, str] = {}
    for skill in SKILLS:
        for harness in SKILL_HARNESSES[skill]:
            template_text = (repo_root / template_path_for(skill, harness)).read_text(
                encoding="utf-8"
            )
            relpath = OUTPUT_PATHS[(skill, harness)]
            params = skill_params[skill][harness]
            rendered[relpath] = render_one(skill, harness, template_text, params)
    return rendered


# ── cli ──────────────────────────────────────────────────────────────────────


def default_repo_root() -> Path:
    """Return the repo root inferred from this script's real location."""
    return Path(__file__).resolve().parents[1]


def main() -> None:
    """Parse argv, then regenerate, check, or print the skill copies."""
    parser = failure_contract.ContractArgumentParser(
        script="gen_skills",
        prog="gen_skills",
        description="regenerate the dashboard/grill-me/backlog-item/make-skill "
        "copies from one template per skill",
    )
    cli_common.add_verbosity_args(parser)
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 (with diffs on stderr) if any copy is stale",
    )
    parser.add_argument(
        "--stdout", action="store_true", help="print the rendered copies, write nothing"
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        metavar="<path>",
        help="repository root (default: inferred from this script's path)",
    )
    args = parser.parse_args()

    repo_root = (args.repo_root or default_repo_root()).resolve()
    for skill, relpath in TEMPLATE_PATHS.items():
        if not (repo_root / relpath).is_file():
            print(
                failure_contract.redact_markers(
                    f"[gen_skills] no {relpath} under {repo_root}", "gen_skills"
                ),
                file=sys.stderr,
            )
            raise failure_contract.FailureExit(2, SkillState.MISSING_TEMPLATE)
    valid_harnesses = set(HARNESSES) | set(SYNTHETIC_HARNESSES)
    for (override_skill, override_harness), relpath in TEMPLATE_PATH_OVERRIDES.items():
        if override_skill not in SKILLS or override_harness not in valid_harnesses:
            print(
                failure_contract.redact_markers(
                    f"[gen_skills] invalid TEMPLATE_PATH_OVERRIDES key: "
                    f"{(override_skill, override_harness)!r}",
                    "gen_skills",
                ),
                file=sys.stderr,
            )
            raise failure_contract.FailureExit(2, SkillState.INVALID_OVERRIDE)
        if not (repo_root / relpath).is_file():
            print(
                failure_contract.redact_markers(
                    f"[gen_skills] no {relpath} under {repo_root}", "gen_skills"
                ),
                file=sys.stderr,
            )
            raise failure_contract.FailureExit(2, SkillState.MISSING_TEMPLATE)

    # Imported here (not at module scope) so --stdout/--check/regen all work
    # even before skill_params.py exists during early development; kept
    # local also keeps the params tables (large, mostly-literal content) out
    # of this module's own diff noise.
    from gen_skills_params import SKILL_PARAMS

    rendered = render_all(repo_root, SKILL_PARAMS)

    if args.stdout:
        for relpath, text in rendered.items():
            sys.stdout.write(f"# ── {relpath} ──\n{text}\n")
        return

    if args.check:
        stale: list[str] = []
        for relpath, text in rendered.items():
            output = repo_root / relpath
            current = output.read_text(encoding="utf-8") if output.is_file() else ""
            if current != text:
                stale.append(relpath)
                diff = difflib.unified_diff(
                    current.splitlines(keepends=True),
                    text.splitlines(keepends=True),
                    fromfile=f"{relpath} (on disk)",
                    tofile=f"{relpath} (generated)",
                )
                sys.stderr.write(
                    failure_contract.redact_markers("".join(diff), "gen_skills")
                )
        if not stale:
            cli_common.qprint(
                f"[gen_skills] all {len(rendered)} copies are up to date",
                quiet=args.quiet,
            )
            return
        print(f"[gen_skills] stale: {', '.join(stale)}", file=sys.stderr)
        raise failure_contract.FailureExit(1, SkillState.STALE)

    for relpath, text in rendered.items():
        out_path = repo_root / relpath
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
    cli_common.qprint(f"[gen_skills] wrote {len(rendered)} copies", quiet=args.quiet)


if __name__ == "__main__":
    failure_contract.run_command("gen_skills", main, advice=_ADVICE)
