#!/usr/bin/env python3
"""Declarative harness specification registry.

Single source of truth for per-harness metadata across generators, interface
renderers, installers, link inspection, and discovery probes. The shared bash
permission policy lives beside it in permission_matrix.py (compiled by
gen_permissions.py), validated against the HARNESSES keys here.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "none"

# The toolkit home as generated skills, prompts and docs spell it. Text only:
# runtime code resolves real paths through agent_toolkit_paths, which also
# honors AGENT_TOOLKIT_HOME; generated text always shows the default root.
# Generators substitute these for the matching `{{TOKEN}}`s last, over the
# whole rendered file, so a token nested inside any other value resolves too.
TOOLKIT_DISPLAY_ROOT = "~/.agent-toolkit"

# An exact npm version: no range operators, optional prerelease.
_EXACT_VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?")
TOOLKIT_PATH_TOKENS: dict[str, str] = {
    "TOOLKIT_SCRIPTS": f"{TOOLKIT_DISPLAY_ROOT}/scripts",
    "TOOLKIT_DATA": f"{TOOLKIT_DISPLAY_ROOT}/data",
    "TOOLKIT_DOCS": f"{TOOLKIT_DISPLAY_ROOT}/docs",
}

COPILOT_SCRIPT_PREFIX = "copilot-work-python "
COPILOT_WORK_TRACKER_AGENT_PREFIX = "copilot-work-python --work-tracker-agent "

# What a Copilot copy of review-diff / adversarial-review says where the shared
# wording would leave `--author-model` unfilled. It lives here, beside the other
# generated-text constants, because both generators emit it (`gen_skills.py`
# for review-diff, `gen_adversarial_review.py` for adversarial-review) and
# neither should have to import the other's params module. Empty for every
# other harness, so their copies render byte-identically. It starts with a
# newline so `gen_skills.py`'s copies (substituted per line, never reflowed)
# put the note on its own line; `gen_adversarial_review.py` reflows each
# paragraph, collapsing that newline into a space. Lines are hand-wrapped to
# the 79-column house width for the no-reflow caller — do not reflow this
# value, and keep each script reference in its own space-free code span so
# reflow cannot split a command reference across lines. gen_interfaces.py reads
# script references from whole-line code spans.
COPILOT_AUTHOR_MODEL_AUTO_NOTE = (
    "\nOn `--model auto` — and whenever your harness reports no concrete id —"
    "\nthe `copilot-work-python` launcher with `copilot_author_model.py`"
    "\nprints the model your session is actually routed to (the latest"
    "\n`session.usage_record` in your own session's `events.jsonl`,"
    "\n`data.usage.model`). Capture its stdout and pass that id; drop the"
    "\nflag only when it printed nothing and exited nonzero."
)
"""The `{{AUTHOR_MODEL_AUTO_NOTE}}` value: Copilot's note, "" for the rest."""


def apply_toolkit_path_tokens(text: str) -> str:
    """Replace every `{{TOOLKIT_SCRIPTS}}` / `{{TOOLKIT_DATA}}` in ``text``."""
    for token, value in TOOLKIT_PATH_TOKENS.items():
        text = text.replace("{{" + token + "}}", value)
    return text


class FeatureSupportState(StrEnum):
    """Lifecycle support states for a required feature declaration."""

    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    WAIVED = "waived"


@dataclass(frozen=True)
class FeatureImplementation:
    """Declaration of a harness's implementation of a required feature."""

    state: FeatureSupportState
    source: str = ""
    install_mapping: str = ""
    event_mapping: tuple[str, ...] = ()
    verification: str = ""
    rationale: str = ""


@dataclass(frozen=True)
class HarnessSpec:
    """Specification and discovery facts for a single AI agent harness."""

    name: str
    cli: str
    install_hint: str
    process_name: str = ""
    expected_filenames: frozenset[str] = frozenset()
    fallback_paths: tuple[str, ...] = ()
    load_bearing: bool = False
    probe_expected_root: frozenset[str] = frozenset()
    structured_choice: str = ""
    instructions_ref: str = "the shared instructions file's"
    instructions_ref_bare: str = "the shared instructions file"
    has_session_start_hook: bool = False
    skill_src_pattern: str = ""
    skill_dest_pattern: str = ""
    skill_ref_dir: str = "ref"
    probe_command: str = ""
    commit_scope: str = ""
    # How a skill starts a fresh same-model subagent here ("" = none). Each
    # value was probed against the real CLI's tool list on 2026-09-29.
    subagent_tool: str = ""
    display_name: str = ""
    app_id: str = ""
    icon: str = ""
    # The npm package whose exact devDependency pin in the harness's
    # package.json names the release the repo builds and checks against
    # (opencode: gen_keybinds.py's --fetch-pinned shortcut-table check). For
    # opencode that is the v2 plugin SDK, whose version tracks the CLI release;
    # it pins what the plugins build against, not the installed CLI.
    version_pin_package: str = ""

    def process_basename(self) -> str:
        """Return process basename for claim detection, falling back to name."""
        return self.process_name or self.name

    def skill_output_path(self, skill: str) -> str:
        """Return repo-relative output path for a skill."""
        return self.skill_src_pattern.replace("<name>", skill)

    def capability_facts(self) -> dict[str, str | bool]:
        """Return dict of capability facts for skill template rendering."""
        return {
            "structured_choice": self.structured_choice,
            "instructions_ref": self.instructions_ref,
            "instructions_ref_bare": self.instructions_ref_bare,
            "has_session_start_hook": self.has_session_start_hook,
            "skill_src_pattern": self.skill_src_pattern,
            "skill_dest_pattern": self.skill_dest_pattern,
            "skill_ref_dir": self.skill_ref_dir,
            "probe_command": self.probe_command,
            "commit_scope": self.commit_scope,
            "subagent_tool": self.subagent_tool,
            "has_subagents": bool(self.subagent_tool),
        }


# Authoring order is the canonical render order across all consumers.
HARNESSES: dict[str, HarnessSpec] = {
    "claude": HarnessSpec(
        name="claude",
        cli="claude",
        install_hint="npm install -g @anthropic-ai/claude-code",
        expected_filenames=frozenset({"CLAUDE.md"}),
        fallback_paths=("~/.local/bin/claude",),
        load_bearing=True,
        probe_expected_root=frozenset({"FIXTURE_TOKEN_CLAUDE_ROOT"}),
        structured_choice="AskUserQuestion",
        instructions_ref="CLAUDE.md's",
        instructions_ref_bare="CLAUDE.md",
        has_session_start_hook=True,
        skill_src_pattern="claude/commands/<name>.md",
        skill_dest_pattern="~/.claude/commands/<name>.md",
        skill_ref_dir="ref",
        probe_command="claude -p",
        commit_scope="claude",
        subagent_tool="the Agent tool",
        display_name="Claude Code",
        app_id="Agent.Claude",
        icon="claude.png",
    ),
    "copilot": HarnessSpec(
        name="copilot",
        cli="copilot",
        install_hint="npm install -g @github/copilot",
        expected_filenames=frozenset({"CLAUDE.md", "GEMINI.md", "AGENTS.md"}),
        fallback_paths=("~/.npm-global/bin/copilot",),
        load_bearing=False,
        probe_expected_root=frozenset(
            {
                "FIXTURE_TOKEN_CLAUDE_ROOT",
                "FIXTURE_TOKEN_GEMINI_ROOT",
                "FIXTURE_TOKEN_AGENTS_ROOT",
            }
        ),
        structured_choice="",
        instructions_ref="the shared instructions file's",
        instructions_ref_bare="the shared instructions file",
        has_session_start_hook=True,
        skill_src_pattern="copilot/skills/<name>/SKILL.md",
        skill_dest_pattern="~/.copilot/skills/<name>/SKILL.md",
        skill_ref_dir="ref",
        probe_command="copilot -p",
        commit_scope="copilot",
        subagent_tool="the `task` tool",
        display_name="GitHub Copilot",
        app_id="Agent.Copilot",
        icon="copilot.png",
    ),
    "opencode": HarnessSpec(
        name="opencode",
        cli="opencode",
        install_hint="curl -fsSL https://opencode.ai/install | bash",
        expected_filenames=frozenset({"AGENTS.md"}),
        fallback_paths=("~/.opencode/bin/opencode",),
        load_bearing=True,
        probe_expected_root=frozenset({"FIXTURE_TOKEN_AGENTS_ROOT"}),
        structured_choice="the `question` tool",
        instructions_ref="the shared instructions file's",
        instructions_ref_bare="the shared instructions file",
        has_session_start_hook=False,
        skill_src_pattern="opencode/command/<name>.md",
        skill_dest_pattern="~/.config/opencode/commands/<name>.md",
        skill_ref_dir="ref",
        probe_command="opencode -p",
        commit_scope="opencode",
        subagent_tool="the `task` tool",
        display_name="OpenCode",
        app_id="Agent.OpenCode",
        icon="opencode.png",
        version_pin_package="@opencode/plugin",
    ),
    "agy": HarnessSpec(
        name="agy",
        cli="agy",
        install_hint="internal workstation installation",
        expected_filenames=frozenset(),
        fallback_paths=("~/.local/bin/agy",),
        load_bearing=False,
        probe_expected_root=frozenset(),
        structured_choice="",
        instructions_ref="the shared instructions file's",
        instructions_ref_bare="the shared instructions file",
        has_session_start_hook=False,
        skill_src_pattern="agy/skills/<name>/SKILL.md",
        skill_dest_pattern="~/.gemini/antigravity-cli/skills/<name>/SKILL.md",
        skill_ref_dir="references",
        probe_command="agy -p",
        commit_scope="agy",
        subagent_tool="the `invoke_subagent` tool",
        display_name="Antigravity (AGY)",
        app_id="Agent.AGY",
        icon="agy.png",
    ),
    "pi": HarnessSpec(
        name="pi",
        cli="pi",
        install_hint="npm install -g @earendil-works/pi-coding-agent",
        expected_filenames=frozenset({"AGENTS.md"}),
        fallback_paths=("~/.npm-global/bin/pi",),
        load_bearing=False,
        probe_expected_root=frozenset({"FIXTURE_TOKEN_AGENTS_ROOT"}),
        structured_choice="the `question` tool",
        instructions_ref="the shared instructions file's",
        instructions_ref_bare="the shared instructions file",
        has_session_start_hook=False,
        skill_src_pattern="pi/skills/<name>/SKILL.md",
        skill_dest_pattern="~/.pi/agent/skills/<name>/SKILL.md",
        skill_ref_dir="references",
        probe_command="pi -p",
        commit_scope="pi",
        subagent_tool="the `delegate` tool (harness `pi`)",
        display_name="Pi Coding Agent",
        app_id="Agent.Pi",
        icon="pi.png",
    ),
    "codex": HarnessSpec(
        name="codex",
        cli="codex",
        install_hint="npm install -g @openai/codex",
        expected_filenames=frozenset({"AGENTS.md"}),
        fallback_paths=("~/.npm-global/bin/codex",),
        load_bearing=False,
        probe_expected_root=frozenset({"FIXTURE_TOKEN_AGENTS_ROOT"}),
        structured_choice="",
        instructions_ref="the shared instructions file's",
        instructions_ref_bare="the shared instructions file",
        has_session_start_hook=False,
        skill_src_pattern="codex/skills/<name>/SKILL.md",
        skill_dest_pattern="~/.codex/skills/<name>/SKILL.md",
        skill_ref_dir="ref",
        probe_command="codex exec",
        commit_scope="codex",
        subagent_tool="the `spawn_agent` tool",
        display_name="Codex CLI",
        app_id="Agent.Codex",
        icon="codex.png",
    ),
}

ALL_NAMES: tuple[str, ...] = tuple(HARNESSES.keys())

HARNESS_BASENAMES: tuple[str, ...] = tuple(
    spec.process_basename() for spec in HARNESSES.values()
)

LOAD_BEARING_NAMES: tuple[str, ...] = tuple(
    name for name, spec in HARNESSES.items() if spec.load_bearing
)

# Probe targets order in harness_discovery_check
DISCOVERY_TARGETS: tuple[str, ...] = (
    "claude",
    "opencode",
    "pi",
    "copilot",
    "agy",
    "codex",
)


def spec(name: str) -> HarnessSpec:
    """Return the HarnessSpec for the given harness name."""
    return HARNESSES[name]


class VersionPinError(ValueError):
    """A harness's version pin could not be read from its manifest."""


def read_manifest_pin(package_json: Path, package: str) -> str:
    """Return the exact ``devDependencies[package]`` version in ``package_json``.

    Raise :class:`VersionPinError` when the file is missing or not JSON, its
    top level or ``devDependencies`` is not an object, the package is absent,
    or its value is not an exact version (a range such as ``^1.2.3``).
    """
    try:
        data = json.loads(package_json.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise VersionPinError(f"cannot read {package_json}: {exc}") from exc
    deps = data.get("devDependencies") if isinstance(data, dict) else None
    pin = deps.get(package) if isinstance(deps, dict) else None
    if not isinstance(pin, str) or not _EXACT_VERSION_RE.fullmatch(pin):
        raise VersionPinError(
            f"{package_json} has no exact {package} devDependency pin (got {pin!r})"
        )
    return pin


def binary(name: str) -> str:
    """Return the CLI binary name for the given harness."""
    return HARNESSES[name].cli


def install_hint(name: str) -> str:
    """Return the installation hint for the given harness."""
    return HARNESSES[name].install_hint


def fallback_paths(name: str) -> tuple[str, ...]:
    """Return the fallback probe paths for the given harness."""
    return HARNESSES[name].fallback_paths


def expected_filenames(name: str) -> frozenset[str]:
    """Return the expected instruction filenames loaded by the given harness."""
    return HARNESSES[name].expected_filenames


def probe_expected_root(name: str) -> frozenset[str]:
    """Return the fixture root tokens expected for the given harness."""
    return HARNESSES[name].probe_expected_root


# ── Feature coverage matrix ──────────────────────────────────────────────

REQUIRED_FEATURES: tuple[str, ...] = ("notifications",)

FEATURE_MATRIX: dict[tuple[str, str], FeatureImplementation] = {
    ("claude", "notifications"): FeatureImplementation(
        state=FeatureSupportState.SUPPORTED,
        source="claude/settings.json",
        install_mapping="~/.claude/settings.json",
        event_mapping=("waiting_for_input", "completed"),
        verification="test/test_harness_feature_coverage.py",
    ),
    ("copilot", "notifications"): FeatureImplementation(
        state=FeatureSupportState.SUPPORTED,
        source="copilot/hooks/agent-stop.json",
        install_mapping="~/.copilot/hooks/agent-stop.json",
        event_mapping=("agentStop",),
        verification="test/test_harness_feature_coverage.py",
    ),
    ("opencode", "notifications"): FeatureImplementation(
        state=FeatureSupportState.SUPPORTED,
        source="opencode/plugin/notify.ts",
        install_mapping="~/.config/opencode/plugin/notify.ts",
        event_mapping=("session.idle",),
        verification="test/test_harness_feature_coverage.py",
    ),
    ("agy", "notifications"): FeatureImplementation(
        state=FeatureSupportState.SUPPORTED,
        source="agy/hooks.json",
        install_mapping="~/.gemini/config/hooks.json",
        event_mapping=("Stop",),
        verification="test/test_harness_feature_coverage.py",
    ),
    ("pi", "notifications"): FeatureImplementation(
        state=FeatureSupportState.SUPPORTED,
        source="pi/extensions/notify.ts",
        install_mapping="~/.pi/agent/extensions/notify.ts",
        event_mapping=("agent_settled",),
        verification="pi/test/notify.test.ts",
    ),
    ("codex", "notifications"): FeatureImplementation(
        state=FeatureSupportState.SUPPORTED,
        source="agent-scripts/notify.py",
        install_mapping="~/.agent-toolkit/scripts/notify.py",
        event_mapping=("agent-turn-complete",),
        verification="test/test_harness_feature_coverage.py",
    ),
}


def feature_spec(harness: str, feature: str) -> FeatureImplementation:
    """Return the FeatureImplementation declaration for a harness and feature."""
    if harness not in HARNESSES:
        raise KeyError(f"Unknown harness: {harness}")
    if feature not in REQUIRED_FEATURES:
        raise KeyError(f"Unknown feature: {feature}")
    try:
        return FEATURE_MATRIX[(harness, feature)]
    except KeyError:
        raise KeyError(
            f"No feature implementation declared for ({harness}, {feature})"
        ) from None


def assert_feature_coverage(repo_root: Path | None = None) -> None:
    """Validate that all active harnesses have declared valid implementations for all required features."""
    root = repo_root or Path(__file__).resolve().parent.parent
    for feat in REQUIRED_FEATURES:
        for name in ALL_NAMES:
            key = (name, feat)
            assert key in FEATURE_MATRIX, (
                f"Missing required feature declaration for {key}"
            )
            impl = FEATURE_MATRIX[key]
            assert isinstance(impl, FeatureImplementation), (
                f"{key} is not a FeatureImplementation"
            )
            if impl.state == FeatureSupportState.SUPPORTED:
                assert impl.source, f"{key} supported state requires non-empty source"
                assert impl.install_mapping, (
                    f"{key} supported state requires non-empty install_mapping"
                )
                assert impl.event_mapping, (
                    f"{key} supported state requires non-empty event_mapping"
                )
                assert impl.verification, (
                    f"{key} supported state requires non-empty verification"
                )
                src_file = root / impl.source
                assert src_file.exists(), (
                    f"{key} source file does not exist: {src_file}"
                )
                ver_file = root / impl.verification
                assert ver_file.exists(), (
                    f"{key} verification file does not exist: {ver_file}"
                )
            elif impl.state in (
                FeatureSupportState.UNSUPPORTED,
                FeatureSupportState.WAIVED,
            ):
                assert impl.rationale, (
                    f"{key} {impl.state} state requires non-empty rationale"
                )
            else:
                raise AssertionError(
                    f"Unknown FeatureSupportState {impl.state} for {key}"
                )


# ── Lifecycle hook definitions ──────────────────────────────────────────

# Entry-script self-check for the SessionStart wrapper. The wrapper
# (~/.agent-toolkit/scripts/sessionstart_checks.py) is itself installed
# through links.toml, so it can dangle or go missing exactly like the links
# it audits — and then the hook fails silently (a checker installed through
# the links it audits cannot report its own breakage). The guard resolves the
# entry path first: when it resolves, the wrapper runs and its own exit status
# and stderr stand (a present-but-broken wrapper surfaces its failure rather
# than being hidden behind a forced exit 0 — see test_hooks_config.py's
# silent-success rule); when it does not resolve (missing or dangling), the
# hook prints the one-line warning and exits 0. The warning names
# `install.py --check-links` as the read-only diagnostic; the repair is a
# separate `install.py` run. Rollout: copilot/hooks/session-start.json is
# symlinked out of the checkout, so it re-deploys on checkout update;
# claude/settings.json is copy-once, so a Claude machine with a working
# wrapper sees the drift notice automatically while one whose wrapper already
# dangles needs the manual --check-links → install.py path.

# Herdr's agent integrations are NOT seeded by this toolkit: herdr owns that
# wiring, and `herdr integration install <harness>` is the only writer of it.
# These are the commands this manifest used to seed, kept so the installer can
# recognise and prune a stale copy from an already-installed machine. Exact
# strings, because they are this toolkit's own former output rather than a
# format owned by someone else. Herdr's own entries are recognised separately
# and structurally (the managed script they run) — never by their wording.
RETIRED_HOOK_COMMANDS: tuple[str, ...] = (
    "[ ! -f ~/.claude/hooks/herdr-agent-state.sh ] || bash ~/.claude/hooks/herdr-agent-state.sh session",
)

LIFECYCLE_HOOKS: dict[str, dict[str, object]] = {
    "PreToolUse": {
        "claude": {
            "type": "command",
            "matcher": "Write|Edit|MultiEdit|NotebookEdit|Bash",
            "command": "python3 ~/.agent-toolkit/scripts/guard_rails.py --harness claude",
        },
        "copilot": {
            "type": "command",
            "matcher": "create|edit|apply_patch|bash|view|rg|grep",
            "bash": "python3 ~/.agent-toolkit/scripts/guard_rails.py --harness copilot",
            "timeoutSec": 10,
        },
        "agy": {
            "block": "worktree-guard",
            "matcher": "write_to_file|replace_file_content|run_command|view_file",
            "command": "python3 ~/.agent-toolkit/scripts/guard_rails.py --harness agy",
            "timeout": 10,
            "type": "command",
        },
    },
    "PostToolUse": {
        "claude": {
            "type": "command",
            "matcher": "Write|Edit",
            "command": (
                "jq -r '.tool_response.filePath // .tool_input.file_path // empty' | { "
                'read -r f; [ -n "$f" ] || exit 0; case "$f" in *.py) ;; *) exit 0 ;; esac; '
                'd=$(dirname "$f"); while [ "$d" != "/" ] && [ ! -f "$d/pyproject.toml" ]; '
                'do d=$(dirname "$d"); done; [ -f "$d/pyproject.toml" ] || exit 0; '
                '( cd "$d" && uv run ruff check --fix "$f" >/dev/null 2>&1; '
                'uv run ruff format "$f" >/dev/null 2>&1 ); } || true'
            ),
        },
        "copilot": {
            "type": "command",
            "matcher": "create|edit",
            "bash": (
                "jq -r '.toolArgs | fromjson | .path // empty' | { "
                'read -r f; [ -n "$f" ] || exit 0; case "$f" in *.py) ;; *) exit 0 ;; esac; '
                'd=$(dirname "$f"); while [ "$d" != "/" ] && [ ! -f "$d/pyproject.toml" ]; '
                'do d=$(dirname "$d"); done; [ -f "$d/pyproject.toml" ] || exit 0; '
                '( cd "$d" && uv run ruff format "$f" >/dev/null 2>&1 && '
                'uv run ruff check --fix "$f" >/dev/null 2>&1 ); } || true'
            ),
            "timeoutSec": 15,
        },
        "agy": {
            "block": "ruff-format-on-edit",
            "matcher": "write_to_file|replace_file_content",
            "command": (
                "f=$(jq -r '.toolCall.args.TargetFile // empty'); case \"$f\" in *.py) "
                'd=$(dirname "$f"); while [ "$d" != "/" ] && [ ! -f "$d/pyproject.toml" ]; '
                'do d=$(dirname "$d"); done; if [ -f "$d/pyproject.toml" ]; then '
                '( cd "$d" && uv run ruff format "$f" >/dev/null 2>&1 && '
                "uv run ruff check --fix \"$f\" >/dev/null 2>&1 ); fi ;; esac; echo '{}'"
            ),
            "timeout": 15,
            "type": "command",
        },
    },
    "SessionStart": {
        "claude": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": (
                            "if [ -e ~/.agent-toolkit/scripts/sessionstart_checks.py ]; then"
                            " python3 ~/.agent-toolkit/scripts/sessionstart_checks.py; else echo"
                            " 'agent-toolkit session-start hook missing, run install.py"
                            " --check-links'; fi"
                        ),
                        "timeout": 45,
                    }
                ]
            },
        ],
        "claude-work": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": "python3 ~/.agent-toolkit/scripts/work_tracker.py render 2>&1 || echo '[work_tracker] render failed — run /dashboard to debug'",
                    },
                    {
                        "type": "command",
                        "command": "python3 ~/.agent-toolkit/scripts/grill.py pending-plan --consume",
                    },
                    {
                        "type": "command",
                        "command": "python3 ~/.agent-toolkit/scripts/bundle_drift_check.py 2>/dev/null",
                    },
                    {
                        "type": "command",
                        "command": "python3 ~/.agent-toolkit/scripts/settings_seed_drift_check.py check --hook 2>/dev/null",
                    },
                ]
            }
        ],
        "copilot": {
            "type": "command",
            "bash": (
                "if [ -e ~/.agent-toolkit/scripts/sessionstart_checks.py ]; then"
                " python3 ~/.agent-toolkit/scripts/sessionstart_checks.py; else echo"
                " 'agent-toolkit session-start hook missing, run install.py"
                " --check-links'; fi"
            ),
            "timeoutSec": 45,
        },
    },
    # Claude only: Copilot's userPromptSubmitted cannot block a prompt.
    "UserPromptSubmit": {
        "claude": {
            "type": "command",
            "command": "python3 ~/.agent-toolkit/scripts/stale_cache_check.py",
            "timeout": 10,
        },
    },
    "Notification": {
        "claude": {
            "type": "command",
            "matcher": "idle_prompt|permission_prompt",
            "command": "python3 ~/.agent-toolkit/scripts/notify.py --harness 'Claude' --title 'Claude Code' --message 'Waiting for input' --type waiting_for_input",
        },
    },
    "Stop": {
        "claude": [
            {
                "type": "command",
                "command": "python3 ~/.agent-toolkit/scripts/notify.py --harness 'Claude' --title 'Claude Code' --message 'Task completed' --type completed",
            },
            {
                "type": "command",
                "command": "python3 ~/.agent-toolkit/scripts/foreman_watch_check.py",
            },
        ],
        "copilot": [
            {
                "type": "command",
                "bash": "python3 ~/.agent-toolkit/scripts/notify.py --harness 'Copilot' --title 'Copilot CLI' --message 'Agent finished' --type completed",
                "timeoutSec": 10,
            },
            {
                "type": "command",
                "bash": "python3 ~/.agent-toolkit/scripts/foreman_watch_check.py",
                "timeoutSec": 10,
            },
        ],
        "agy": {
            "block": "notify-on-stop",
            "command": "python3 ~/.agent-toolkit/scripts/notify.py --harness 'AGY' --title 'Antigravity' --message 'Run completed' --type completed >/dev/null 2>&1; echo '{}'",
            "timeout": 10,
            "type": "command",
        },
    },
}
