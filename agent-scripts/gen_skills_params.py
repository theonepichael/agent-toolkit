"""gen_skills_params.py — per-(skill, harness) content tables for gen_skills.py.

Kept in its own module (not gen_skills.py itself) so that script's own diffs
stay readable — this file is almost entirely literal template-parameter
content, the generator logic lives in gen_skills.py. Every `FRONTMATTER` and
whole-block value below is either transcribed verbatim from the
hand-authored copy it replaces, or (for pi/skills — new with this script,
since pi/skills/ did not exist before) written fresh from
`pi/CLAUDE_CODE_PARITY.md`'s confirmed facts and `pi/prompts/*.md`'s
existing, already-verified Pi-specific wording, adapted from prompt-template
($ARGUMENTS-substitution) invocation mechanics to skill (`/skill:<name>`,
args appended as `User: <args>`) invocation mechanics where the two differ.

A capability fact already in `gen_skills.CAPABILITY_TABLE` is deliberately
NOT re-embedded as a `{{TOKEN}}` inside any string below: `render_body`'s
`apply_placeholders` does one sequential pass over its values dict, so a
`{{TOKEN}}` nested inside a later-processed value never gets a second pass
and would be left literally in the output. Every value below spells out the
harness-specific fact directly instead.

Requires Python 3.12+.
"""

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "none"

# ── phrasing helpers ───────────────────────────────────────────────────────
#
# Where a human editing a generated skill doc should go make that edit.
# agent-toolkit is cloned wherever a user likes and install.py never
# regenerates these docs at clone time (see AGENTS.md/README.md), so the
# phrasing must be self-locating rather than a baked-in absolute path.
#
# edit_root()/symlink_cmd() return a self-contained markdown fragment,
# backticks included -- a call site embeds the return value directly, never
# wrapping it in its own backticks (the "the repo's `X`" prose form needs
# particular backtick placement relative to the surrounding sentence, so
# the placement has to travel with the value, not live at the call site).
# probe_add_dir() returns a bare value with no backticks of its own, since
# its one call site already wraps a whole `--add-dir <value>` command in a
# single pair of backticks.


def edit_root(relpath: str) -> str:
    """Return self-contained "where to edit this file" markdown."""
    return f"the repo's `{relpath}`"


def symlink_cmd(relpath: str, dest: str) -> str:
    """Return a self-contained, copy-pasteable `ln -s` command."""
    return f'`ln -s "$(git rev-parse --show-toplevel)/{relpath}" "{dest}"`'


def probe_add_dir() -> str:
    """Return the bare --add-dir flag argument for claude's headless probe."""
    return '"$(git rev-parse --show-toplevel)"'


_DASHBOARD_RENDER_DISPLAY_QUIET = (
    "Display stdout is already presented to the user by the tool runner — do not copy "
    "the ASCII dashboard into the assistant response, do not narrate, do not "
    "reformat. `DEVSTATUS_AGENT=1` suppresses the agent-only `item-map:` line at the "
    "source, so stdout is just the dashboard; there's nothing to filter."
)
_DASHBOARD_RENDER_DISPLAY_VERBATIM = (
    "Display stdout verbatim — do not narrate, do not reformat. `DEVSTATUS_AGENT=1` "
    "suppresses the agent-only `item-map:` line at the source, so stdout is just the "
    "dashboard; there's nothing to filter."
)

DASHBOARD_PARAMS: dict[str, dict[str, str]] = {
    "claude": {
        "FRONTMATTER": """\
---
name: dashboard
description: "surfaces backlog and pending items as a dashboard. use when the user says 'dashboard', 'what's pending', 'show backlog', 'where we at', 'what am i working on', 'open items', or any variant of checking current work status. Renamed from /status to avoid colliding with Claude Code's built-in /status (plan usage/rate-limit view) — a naming collision with a built-in command can silently break custom command loading. (session start is covered by a SessionStart hook — do not run this again unprompted.)"
---""",
        "DASHBOARD_RENDER_DISPLAY": _DASHBOARD_RENDER_DISPLAY_QUIET,
    },
    "copilot": {
        "FRONTMATTER": """\
---
name: dashboard
description: "surfaces backlog and pending items as a dashboard. use when the user says 'dashboard', 'what's pending', 'show backlog', 'where we at', 'what am i working on', 'open items', or any variant of checking current work status. Renamed from /status to avoid colliding with Claude Code's built-in /status. (session start is covered by a sessionStart hook — do not run this again unprompted.)"
allowed-tools: shell
---""",
        "DASHBOARD_RENDER_DISPLAY": _DASHBOARD_RENDER_DISPLAY_QUIET,
    },
    "opencode": {
        "FRONTMATTER": """\
---
description: "surfaces backlog and pending items as a dashboard. use when the user says 'dashboard', 'what's pending', 'show backlog', 'where we at', 'what am i working on', 'open items', or any variant of checking current work status."
---""",
        "DASHBOARD_RENDER_DISPLAY": _DASHBOARD_RENDER_DISPLAY_QUIET,
    },
    "agy": {
        "FRONTMATTER": """\
---
name: dashboard
description: "surfaces backlog and pending items as a dashboard. use when the user says 'dashboard', 'what's pending', 'show backlog', 'where we at', 'what am i working on', 'open items', or any variant of checking current work status."
---""",
        "DASHBOARD_RENDER_DISPLAY": _DASHBOARD_RENDER_DISPLAY_VERBATIM,
    },
    "codex": {
        # Codex requires both `name` and `description` in SKILL.md
        # frontmatter (build-skills docs); no tool-permission fields.
        "FRONTMATTER": """\
---
name: dashboard
description: "surfaces backlog and pending items as a dashboard. use when the user says 'dashboard', 'what's pending', 'show backlog', 'where we at', 'what am i working on', 'open items', or any variant of checking current work status."
---""",
        "DASHBOARD_RENDER_DISPLAY": _DASHBOARD_RENDER_DISPLAY_QUIET,
    },
    "pi": {
        "FRONTMATTER": """\
---
name: dashboard
description: "surfaces backlog and pending items as a dashboard. use when the user says 'dashboard', 'what's pending', 'show backlog', 'where we at', 'what am i working on', 'open items', or any variant of checking current work status."
---""",
        "DASHBOARD_RENDER_DISPLAY": _DASHBOARD_RENDER_DISPLAY_QUIET,
    },
    "pi-prompt": {
        "FRONTMATTER": """\
---
description: "surfaces backlog and pending items as a dashboard. use when the user says 'dashboard', 'what's pending', 'show backlog', 'where we at', 'what am i working on', 'open items', or any variant of checking current work status."
---""",
    },
}

RECAP_PARAMS: dict[str, dict[str, str]] = {
    "claude": {
        "FRONTMATTER": """\
---
name: recap
description: "prints a friendly prose recap of recent activity. use when the user says 'recap', 'what did we do', 'catch me up', 'summary of recent work', or any variant of requesting a recap."
---""",
    },
    "copilot": {
        "FRONTMATTER": """\
---
name: recap
description: "prints a friendly prose recap of recent activity. use when the user says 'recap', 'what did we do', 'catch me up', 'summary of recent work', or any variant of requesting a recap."
allowed-tools: shell
---""",
    },
    "opencode": {
        "FRONTMATTER": """\
---
description: "prints a friendly prose recap of recent activity. use when the user says 'recap', 'what did we do', 'catch me up', 'summary of recent work', or any variant of requesting a recap."
---""",
    },
    "agy": {
        "FRONTMATTER": """\
---
name: recap
description: "prints a friendly prose recap of recent activity. use when the user says 'recap', 'what did we do', 'catch me up', 'summary of recent work', or any variant of requesting a recap."
---""",
    },
    "codex": {
        "FRONTMATTER": """\
---
name: recap
description: "prints a friendly prose recap of recent activity. use when the user says 'recap', 'what did we do', 'catch me up', 'summary of recent work', or any variant of requesting a recap."
---""",
    },
    "pi": {
        "FRONTMATTER": """\
---
name: recap
description: "prints a friendly prose recap of recent activity. use when the user says 'recap', 'what did we do', 'catch me up', 'summary of recent work', or any variant of requesting a recap."
---""",
    },
    "pi-prompt": {
        "FRONTMATTER": """\
---
description: "prints a friendly prose recap of recent activity. use when the user says 'recap', 'what did we do', 'catch me up', 'summary of recent work', or any variant of requesting a recap."
---""",
    },
}

GRILL_ME_PARAMS: dict[str, dict[str, str]] = {
    "claude": {
        "FRONTMATTER": """\
---
name: grill-me
description: Interview the user relentlessly about a plan or design until reaching shared understanding, resolving each branch of the decision tree. Use when user wants to stress-test a plan, get grilled on their design, or mentions "grill me".
argument-hint: "[--verify | --auto] [topic or plan to grill on]"
allowed-tools: [Read, Glob, Grep, Write, AskUserQuestion, "Bash(python3 {{TOOLKIT_SCRIPTS}}/grill.py:*)", "Bash(python3 {{TOOLKIT_SCRIPTS}}/adversarial_review.py:*)"]
---""",
        "DEFAULT_MODE_OPENING": (
            "If $ARGUMENTS is empty (and contains neither `--verify` nor `--auto`), "
            "grill the plan under discussion when the conversation makes it obvious; "
            "otherwise ask the user what to grill before proceeding. `--verify` and "
            "`--auto` each run their own section below instead of this Q&A loop."
        ),
        "STEP2_ASK_MECHANISM": (
            "For a question with 2–4 enumerable options, use `AskUserQuestion` "
            "(batch up to 4 per call, applying CLAUDE.md's recommendation-first "
            "convention to each); for a genuinely open-ended question, state it in "
            "plain text with your recommended answer, listed alongside the others "
            "in the same message. If the frontier has more than 4 enumerable-choice "
            "questions, split across multiple `AskUserQuestion` calls, still within "
            "the same turn."
        ),
        "STEP5_VERDICT_OFFER": (
            'offer with the breakdown visible: "N decision(s) have no recorded '
            "verdict — X defaulted/assumed, Y user-stated — want me to run --verify "
            'on them before we call this done?"'
        ),
        "STEP6_CLEARGO": """\
Once verification (if any) is settled, always offer clear-and-go, via `AskUserQuestion` — "Clear context and start executing this plan now?" with options `Yes, clear and go (recommended)` / `No, leave it for later`:
   - **Yes** — run `grill.py mark-pending-execution` (defaults to this session), then tell the user in plain text: "Marked. Run /clear whenever you're ready — I'll pick the plan back up automatically." There's no tool to trigger `/clear` itself, so the user has to type it. The SessionStart hook's `grill.py pending-plan --consume` call surfaces the marked plan at the start of whatever conversation comes next — read its output when a session opens with a "Grill plan ready to execute" notice, and act on the printed instructions (resume if the user says go/continue, otherwise leave the cleared flag alone).
   - **No** — nothing else happens, no state change.""",
        "AUTO_CRITIQUE_MECHANISM": """\
For each open question, instead of asking the user: form your own leading
   answer, then run `/adversarial-review`'s iteration loop (same convergence rule
   and round cap — reuse that backend and loop rather than inventing a
   separate critique mechanism) against a short write-up of the question,
   your answer, and enough surrounding context for an outside model to
   attack it credibly. "Adversarial" here means exactly what
   `adversarial_review.py`'s own `CRITIQUE_PROMPT` already asks for — find
   problems rather than summarize or agree, name what's underspecified or
   assumed without justification, disagree explicitly where warranted, and
   propose a simpler approach if one exists; a critique that just restates
   or praises your answer isn't adversarial and doesn't count as a round.
   Record the surviving answer with `decide` and source `assumed` —
   summarize the critique exchange (what was challenged, what survived, what
   changed) in `reasoning`, since that's the only record of how the decision
   was actually stress-tested.""",
        "AUTO_SPEC_HANDOFF": """\
If this session was started with `--backlog-slug` (the batch-backlog-items
   case — a freestanding topic session with no item behind it skips this step
   entirely): once `--verify` is settled, hand off to the `spec` skill (Skill
   tool) with this session's resolved decisions and plan.md as input,
   declining spec's own step 4 generation offer. `spec.md` becomes the
   artifact this item's `related_files` records; cite this session's
   `plan_path` from spec's Context field as the decision record behind it —
   spec is final, this plan is the precursor, the same relationship default
   mode's escalation case has (`spec.md` step 3).""",
    },
    "copilot": {
        "FRONTMATTER": """\
---
name: grill-me
description: Interview the user relentlessly about a plan or design until reaching shared understanding, resolving each branch of the decision tree. Use when user wants to stress-test a plan, get grilled on their design, or mentions "grill me".
allowed-tools: shell
---""",
        "DEFAULT_MODE_OPENING": """\
If the user didn't name a specific topic (and isn't asking for verification or
autonomous resolution), grill the plan under discussion when the conversation
makes it obvious; otherwise ask the user what to grill before proceeding.
`--verify` and autonomous/"grill this on your own" runs each follow their own
section below instead of this Q&A loop.""",
        "STEP2_ASK_MECHANISM": (
            "List them together in the same message, numbered, each with your "
            "recommended answer, applying the shared instructions file's "
            "convention for asking the user to choose."
        ),
        "STEP5_VERDICT_OFFER": (
            'offer, in plain text, with the breakdown visible: "N decision(s) have '
            "no recorded verdict — X defaulted/assumed, Y user-stated — want me to "
            'run --verify on them before we call this done?"'
        ),
        "STEP6_CLEARGO": """\
Once verification (if any) is settled, always offer clear-and-go, in plain text — ask whether to clear context and start executing the plan now. On yes, run `grill.py mark-pending-execution` (defaults to this session), then tell the user: "Marked — start a fresh session whenever you're ready, and I'll pick the plan back up automatically." The SessionStart hook's `grill.py pending-plan --consume` call surfaces the marked plan at the start of whatever session comes next — read its output when a session opens with a "Grill plan ready to execute" notice, and act on the printed instructions (resume if the user says go/continue, otherwise leave the cleared flag alone). On no, nothing else happens, no state change.""",
        "AUTO_CRITIQUE_MECHANISM": """\
For each open question, instead of asking the user: form your own leading
   answer, then run the adversarial-review skill's iteration loop (same
   convergence rule and round cap — reuse that backend and loop rather than
   inventing a separate critique mechanism) against a short write-up of the
   question, your answer, and enough surrounding context for an outside
   model to attack it credibly. "Adversarial" here means exactly what
   `adversarial_review.py`'s own `CRITIQUE_PROMPT` already asks for — find
   problems rather than summarize or agree, name what's underspecified or
   assumed without justification, disagree explicitly where warranted, and
   propose a simpler approach if one exists; a critique that just restates
   or praises your answer isn't adversarial and doesn't count as a round.
   Record the surviving answer with `decide` and source `assumed` —
   summarize the critique exchange (what was challenged, what survived, what
   changed) in `reasoning`, since that's the only record of how the decision
   was actually stress-tested.""",
        "AUTO_SPEC_HANDOFF": """\
If this session was started with `--backlog-slug` (the batch-backlog-items
   case — a freestanding topic session with no item behind it skips this step
   entirely): once `--verify` is settled, hand off to the `spec` skill with
   this session's resolved decisions and plan.md as input, declining spec's
   own step 4 generation offer. `spec.md` becomes the artifact this item's
   `related_files` records; cite this session's `plan_path` from spec's
   Context field as the decision record behind it — spec is final, this plan
   is the precursor, the same relationship default mode's escalation case has
   (`spec.md` step 3).""",
    },
    "opencode": {
        "FRONTMATTER": """\
---
description: "Interview the user relentlessly about a plan or design until reaching shared understanding, resolving each branch of the decision tree. Use when user wants to stress-test a plan, get grilled on their design, or mentions 'grill me'."
---""",
        "DEFAULT_MODE_OPENING": (
            "If $ARGUMENTS is empty (and contains neither `--verify` nor `--auto`), "
            "grill the plan under discussion when the conversation makes it obvious; "
            "otherwise ask the user what to grill before proceeding. `--verify` and "
            "`--auto` each run their own section below instead of this Q&A loop."
        ),
        "STEP2_ASK_MECHANISM": """\
For each question in the round: when the plausible answers are enumerable (2–4 real options), use the `question` tool with your recommendation as the first option, labeled "(Recommended)"; when genuinely open-ended, ask in plain text:
   - State the question directly.
   - Give your recommended answer with brief reasoning.""",
        "STEP5_VERDICT_OFFER": (
            "offer with the breakdown visible, via the `question` tool: "
            '"N decision(s) have no recorded verdict — X defaulted/assumed, Y '
            "user-stated — want me to run --verify on them before we call this "
            'done?"'
        ),
        "STEP6_CLEARGO": """\
Once verification (if any) is settled, always offer clear-and-go, via the `question` tool — "Clear context and start executing this plan now?" with options `Yes, clear and go (recommended)` / `No, leave it for later`:
   - **Yes** — run `grill.py mark-pending-execution` (defaults to this session), then tell the user in plain text: "Marked — start a fresh session whenever you're ready and ask me to pick the plan back up." opencode has no SessionStart hook to auto-surface the marked plan (Claude Code and Copilot do; opencode's hooks→plugin port is still deferred), so resume is manual: when a session opens with the user asking to resume/execute the marked plan, run `grill.py pending-plan --consume` and act on the printed instructions (resume if the user says go/continue, otherwise leave the cleared flag alone).
   - **No** — nothing else happens, no state change.""",
        "AUTO_CRITIQUE_MECHANISM": """\
For each open question, instead of asking the user: form your own leading
   answer, then critique it adversarially before recording it. Two paths exist
   — prefer the native one, since you're already running inside opencode:

   - **Primary — Task tool, native, no subprocess**: spawn the `adversary`
     agent directly (the model configured in `opencode.jsonc` under
     `agent.adversary`) with a prompt that argues against
     your answer. This is genuine cross-model critique, not the same model
     second-guessing itself, because `adversary` is deliberately configured
     with a model different from the primary session's default — a subagent
     spawned *without* a configured model would inherit the primary's model
     and be a weaker, same-model critique, which is why this always targets
     `adversary` by name rather than the generic `general` subagent.

     This path has no code-level backstop against a leaked tool call the way
     the `adversarial_review.py` path does (`llm_backends._raise_on_emitted_tool_call`
     never runs on a native Task-tool spawn) — you are the backstop. Before
     treating the returned text as a critique, check it isn't actually a
     denied tool call that leaked through as prose: literal `<tool_calls>`/
     `<invoke name=...>` XML, a JSON `"tool_calls": [...]` block, or a
     response that's mostly one of those shapes rather than argued prose. If
     it is, that round produced no real critique — don't record it as one;
     retry once, and if it leaks again treat `adversary` as erroring and fall
     through to the Alternative path below.

     No model rotation is available on this path: opencode's Task tool has
     no per-spawn model override (its parameters are `description`,
     `prompt`, `subagent_type`, `task_id`, `command`, and `background` — no
     `model` field), so a spawned `adversary` always uses whatever's fixed
     in `opencode.jsonc`'s `agent.adversary.model`, every round.
   - **Alternative — `adversarial_review.py review`**: use this instead (or in
     addition, for a third opinion) when you specifically want `agy`'s Gemini
     backend rather than `adversary`'s configured model, or if `adversary` is
     erroring. Don't route through `adversarial_review.py`'s own `opencode`
     backend from inside opencode itself — that backend exists for Claude
     Code and Copilot, which have no other way to reach `adversary`; from
     opencode it would just shell out to `opencode run --agent adversary` as
     a subprocess of itself, redoing what the Task tool already does natively
     and more cheaply. Force `--backend agy` if you go this route.

   "Adversarial" here means exactly what `adversarial_review.py`'s own
   `CRITIQUE_PROMPT` asks for regardless of which path you use — find
   problems rather than summarize or agree, name what's underspecified or
   assumed without justification, disagree explicitly where warranted, and
   propose a simpler approach if one exists; a critique that just restates or
   praises your answer isn't adversarial and doesn't count as a round.
   Revise your answer if the critique lands a real objection, and repeat
   until a round surfaces nothing new or you hit a round cap (3 is a
   reasonable default). Record the surviving answer with `decide` and source
   `assumed` — summarize the critique exchange (what was challenged, what
   survived, what changed, and which path produced it) in `reasoning`, since
   that's the only record of how the decision was actually stress-tested.""",
        "AUTO_SPEC_HANDOFF": """\
If this session was started with `--backlog-slug` (the batch-backlog-items
   case — a freestanding topic session with no item behind it skips this step
   entirely): once `--verify` is settled, hand off to the `spec` skill via
   opencode's native skill tool (`skill({ name: "spec" })`) with this
   session's resolved decisions and plan.md as input, declining spec's own
   step 4 generation offer. `spec.md` becomes the artifact this item's
   `related_files` records; cite this session's `plan_path` from spec's
   Context field as the decision record behind it — spec is final, this plan
   is the precursor, the same relationship default mode's escalation case has
   (`spec.md` step 3).""",
    },
    "agy": {
        "FRONTMATTER": """\
---
name: grill-me
description: Interview the user relentlessly about a plan or design until reaching shared understanding, resolving each branch of the decision tree. Use when user wants to stress-test a plan, get grilled on their design, or mentions "grill me".
---""",
        "DEFAULT_MODE_OPENING": """\
If the user didn't name a specific topic (and isn't asking for verification or
autonomous resolution), grill the plan under discussion when the conversation
makes it obvious; otherwise ask the user what to grill before proceeding.
`--verify` and autonomous/"grill this on your own" runs each follow their own
section below instead of this Q&A loop.""",
        "STEP2_ASK_MECHANISM": (
            "List them together in the same message, numbered, each with your "
            "recommended answer, applying the shared instructions file's "
            "convention for asking the user to choose."
        ),
        "STEP5_VERDICT_OFFER": (
            'offer, in plain text, with the breakdown visible: "N decision(s) have '
            "no recorded verdict — X defaulted/assumed, Y user-stated — want me to "
            'run --verify on them before we call this done?"'
        ),
        "STEP6_CLEARGO": """\
Once verification (if any) is settled, always offer clear-and-go, in plain text — ask whether to clear context and start executing the plan now. On yes, run `grill.py mark-pending-execution` (defaults to this session), then tell the user: "Marked — start a fresh session whenever you're ready and ask me to pick the plan back up." agy has no `SessionStart`-equivalent hook event (confirmed: `hooks.md` lists only `PreToolUse`/`PostToolUse`/`PreInvocation`/`PostInvocation`/`Stop`) to auto-surface the marked plan, so resume is manual: when a session opens with the user asking to resume/execute the marked plan, run `grill.py pending-plan --consume` and act on the printed instructions (resume if the user says go/continue, otherwise leave the cleared flag alone). On no, nothing else happens, no state change.""",
        "AUTO_CRITIQUE_MECHANISM": """\
For each open question, instead of asking the user: form your own leading
   answer, then run the adversarial-review skill's iteration loop (same
   convergence rule and round cap — reuse that backend and loop rather than
   inventing a separate critique mechanism) against a short write-up of the
   question, your answer, and enough surrounding context for an outside
   model to attack it credibly. "Adversarial" here means exactly what
   `adversarial_review.py`'s own `CRITIQUE_PROMPT` already asks for — find
   problems rather than summarize or agree, name what's underspecified or
   assumed without justification, disagree explicitly where warranted, and
   propose a simpler approach if one exists; a critique that just restates
   or praises your answer isn't adversarial and doesn't count as a round.
   Record the surviving answer with `decide` and source `assumed` —
   summarize the critique exchange (what was challenged, what survived, what
   changed) in `reasoning`, since that's the only record of how the decision
   was actually stress-tested.""",
        "AUTO_SPEC_HANDOFF": """\
If this session was started with `--backlog-slug` (the batch-backlog-items
   case — a freestanding topic session with no item behind it skips this step
   entirely): once `--verify` is settled, delegate to the spec skill with this
   session's resolved decisions and plan.md as input, declining spec's own
   step 4 generation offer.

   **Delegating into spec is a suspend-and-return, not a fire-and-forget
   reference** — agy has no discrete "Skill" tool call; the model activates a
   referenced skill by reading and following its SKILL.md body directly using
   normal tool access, and a long sub-conversation inside spec (and, inside
   that, potentially a nested grill-me delegation for an unrelated field) can
   push this session's own state out of effective attention. Before
   delegating:
   1. Print a literal checkpoint marker: `[CHECKPOINT: suspending grill-me
      --auto at step 5 for the spec skill; grill-me itself has nothing left
      to resume once spec confirms its save — this is the last step]`.
   2. Run spec's protocol to actual completion, including any inner grill-me
      delegation and spec's own end-of-session steps.
   3. On return, confirm spec recorded its artifact path and that the item's
      `related_files` cites it (CLAUDE.md's "Plans and deliverables get a
      path on record"). `spec.md` becomes the artifact this item's
      `related_files` records; spec's own Context field cites this session's
      `plan_path` as the decision record behind it — spec is final, this
      plan is the precursor, the same relationship default mode's escalation
      case has (`spec.md` step 3). End the grill-me session here.""",
    },
    "codex": {
        # Codex activates skills by reading SKILL.md directly (no discrete
        # Skill tool call), has no structured multi-choice widget (verified
        # 0.153.4 docs/help), and gets no provisioned SessionStart hook in
        # this toolkit -- so the ask/clear-go/resume mechanics mirror agy's
        # plain-text ones, with codex-specific hook facts where they differ.
        "FRONTMATTER": """\
---
name: grill-me
description: Interview the user relentlessly about a plan or design until reaching shared understanding, resolving each branch of the decision tree. Use when user wants to stress-test a plan, get grilled on their design, or mentions "grill me".
---""",
        "DEFAULT_MODE_OPENING": """\
If the user didn't name a specific topic (and isn't asking for verification or
autonomous resolution), grill the plan under discussion when the conversation
makes it obvious; otherwise ask the user what to grill before proceeding.
`--verify` and autonomous/"grill this on your own" runs each follow their own
section below instead of this Q&A loop.""",
        "STEP2_ASK_MECHANISM": (
            "List them together in the same message, numbered, each with your "
            "recommended answer, applying the shared instructions file's "
            "convention for asking the user to choose."
        ),
        "STEP5_VERDICT_OFFER": (
            'offer, in plain text, with the breakdown visible: "N decision(s) have '
            "no recorded verdict — X defaulted/assumed, Y user-stated — want me to "
            'run --verify on them before we call this done?"'
        ),
        "STEP6_CLEARGO": """\
Once verification (if any) is settled, always offer clear-and-go, in plain text — ask whether to clear context and start executing the plan now. On yes, run `grill.py mark-pending-execution` (defaults to this session), then tell the user: "Marked — start a fresh session whenever you're ready and ask me to pick the plan back up." Codex has a `SessionStart` hook event, but this toolkit provisions no codex hooks — every non-managed codex hook requires per-definition trust review (`/hooks`, hash-tracked) before it runs, a poor fit for provisioned files — so nothing auto-surfaces the marked plan and resume is manual: when a session opens with the user asking to resume/execute the marked plan, run `grill.py pending-plan --consume` and act on the printed instructions (resume if the user says go/continue, otherwise leave the cleared flag alone). On no, nothing else happens, no state change.""",
        "AUTO_CRITIQUE_MECHANISM": """\
For each open question, instead of asking the user: form your own leading
   answer, then run the adversarial-review skill's iteration loop (same
   convergence rule and round cap — reuse that backend and loop rather than
   inventing a separate critique mechanism) against a short write-up of the
   question, your answer, and enough surrounding context for an outside
   model to attack it credibly. "Adversarial" here means exactly what
   `adversarial_review.py`'s own `CRITIQUE_PROMPT` already asks for — find
   problems rather than summarize or agree, name what's underspecified or
   assumed without justification, disagree explicitly where warranted, and
   propose a simpler approach if one exists; a critique that just restates
   or praises your answer isn't adversarial and doesn't count as a round.
   Record the surviving answer with `decide` and source `assumed` —
   summarize the critique exchange (what was challenged, what survived, what
   changed) in `reasoning`, since that's the only record of how the decision
   was actually stress-tested.""",
        "AUTO_SPEC_HANDOFF": """\
If this session was started with `--backlog-slug` (the batch-backlog-items
   case — a freestanding topic session with no item behind it skips this step
   entirely): once `--verify` is settled, delegate to the spec skill with this
   session's resolved decisions and plan.md as input, declining spec's own
   step 4 generation offer.

   **Delegating into spec is a suspend-and-return, not a fire-and-forget
   reference** — Codex has no discrete "Skill" tool call; the model activates
   a referenced skill by reading and following its SKILL.md body directly
   using normal tool access, and a long sub-conversation inside spec (and,
   inside that, potentially a nested grill-me delegation for an unrelated
   field) can push this session's own state out of effective attention. Before
   delegating:
   1. Print a literal checkpoint marker: `[CHECKPOINT: suspending grill-me
      --auto at step 5 for the spec skill; grill-me itself has nothing left
      to resume once spec confirms its save — this is the last step]`.
   2. Run spec's protocol to actual completion, including any inner grill-me
      delegation and spec's own end-of-session steps.
   3. On return, confirm spec recorded its artifact path and that the item's
      `related_files` cites it (CLAUDE.md's "Plans and deliverables get a
      path on record"). `spec.md` becomes the artifact this item's
      `related_files` records; spec's own Context field cites this session's
      `plan_path` as the decision record behind it — spec is final, this
      plan is the precursor, the same relationship default mode's escalation
      case has (`spec.md` step 3). End the grill-me session here.""",
    },
    "pi": {
        "FRONTMATTER": """\
---
name: grill-me
description: Interview the user relentlessly about a plan or design until reaching shared understanding, resolving each branch of the decision tree. Use when user wants to stress-test a plan, get grilled on their design, or mentions "grill me".
---""",
        "DEFAULT_MODE_OPENING": """\
If the user didn't name a specific topic (and isn't asking for verification or
autonomous resolution), grill the plan under discussion when the conversation
makes it obvious; otherwise ask the user what to grill before proceeding.
`--verify` and autonomous/"grill this on your own" runs each follow their own
section below instead of this Q&A loop.""",
        "STEP2_ASK_MECHANISM": """\
For each question in the round: when the plausible answers are enumerable (2–4 real options), use the `question` tool with your recommendation as the first option, labeled "(Recommended)" — batch up to 4 per call; when genuinely open-ended, include it in that same batch with 2–4 options anyway. The `question` tool is a hard error (not a silent fallback) in headless `-p`/JSON modes, since there's no UI to prompt through there — if you're running headless, state each question in plain text with your recommended answer instead.""",
        "STEP5_VERDICT_OFFER": (
            "offer with the breakdown visible, via the `question` tool: "
            '"N decision(s) have no recorded verdict — X defaulted/assumed, Y '
            "user-stated — want me to run --verify on them before we call this "
            'done?"'
        ),
        "STEP6_CLEARGO": """\
Once verification (if any) is settled, always offer clear-and-go, via the `question` tool — "Clear context and start executing this plan now?" with options `Yes, clear and go (recommended)` / `No, leave it for later`:
   - **Yes** — use the `grill` tool's `mark_pending_execution` action (defaults to this session), then tell the user in plain text: "Marked — start a fresh session whenever you're ready and ask me to pick the plan back up." Pi supports a `session_start` extension event (`docs/extensions.md`), but no extension hooked to it ships in this repo, so resume is manual: when a session opens with the user asking to resume/execute the marked plan, use the `grill` tool's `pending_plan` action with `consume: true` and act on the printed instructions (resume if the user says go/continue, otherwise leave the cleared flag alone).
   - **No** — nothing else happens, no state change.""",
        "AUTO_CRITIQUE_MECHANISM": """\
For each open question, instead of asking the user: form your own leading
   answer, then run the `adversarial-review` skill's iteration loop (same
   convergence rule and round cap — reuse that backend and loop rather than
   inventing a separate critique mechanism) against a short write-up of the
   question, your answer, and enough surrounding context for an outside
   model to attack it credibly. Pi's own design principles rule out
   built-in sub-agents (`docs/usage.md`'s "Design Principles": "it
   intentionally does not include built-in MCP, sub-agents, permission
   popups, plan mode, to-dos, or background bash") — routing every
   `--auto` round through `adversarial_review.py` is the only path here, not a
   fallback from a preferred native one. "Adversarial" here means exactly what
   `adversarial_review.py`'s own `CRITIQUE_PROMPT` asks for regardless — find
   problems rather than summarize or agree, name what's underspecified or
   assumed without justification, disagree explicitly where warranted, and
   propose a simpler approach if one exists; a critique that just restates or
   praises your answer isn't adversarial and doesn't count as a round.
   Revise your answer if the critique lands a real objection, and repeat
   until a round surfaces nothing new or you hit a round cap (3 is a
   reasonable default). Record the surviving answer with `decide` and source
   `assumed` — summarize the critique exchange (what was challenged, what
   survived, what changed) in `reasoning`, since that's the only record of
   how the decision was actually stress-tested.""",
        "AUTO_SPEC_HANDOFF": """\
If this session was started with `--backlog-slug` (the batch-backlog-items
   case — a freestanding topic session with no item behind it skips this step
   entirely): once `--verify` is settled, hand off to the `spec` skill via
   `/skill:spec` with this session's resolved decisions and plan.md
   as input, declining spec's own step 4 generation offer. `spec.md` becomes
   the artifact this item's `related_files` records; cite this session's
   `plan_path` from spec's Context field as the decision record behind it —
   spec is final, this plan is the precursor, the same relationship default
   mode's escalation case has (`spec.md` step 3).""",
    },
    "pi-prompt": {
        "FRONTMATTER": """\
---
description: "Interview the user relentlessly about a plan or design until reaching shared understanding, resolving each branch of the decision tree. Use when user wants to stress-test a plan, get grilled on their design, or mentions 'grill me'."
argument-hint: "[--verify | --auto] [topic or plan to grill on]"
---""",
    },
}

_REVIEW_DIFF_DESCRIPTION = (
    "Review the staged git diff for bugs before committing: a non-Claude, "
    "grounded reviewer (adversarial_review.py review --diff), then triage each "
    "finding fix or reject-with-reason, record simplifications report-only, "
    "fix, re-verify, max 2 rounds, and print "
    "a triage table for the commit gate; falls back to a fresh same-model "
    "subagent when no backend is available. Use when the user says 'review the "
    "diff', 'review my changes', 'review before commit', or when backlog-item "
    "delegates its review step."
)
_REVIEW_DIFF_PI_DESCRIPTION = (
    "Review the staged git diff for bugs before committing: a non-Claude, "
    "grounded reviewer (the adversarial_review tool), then triage each "
    "finding fix or reject-with-reason, record simplifications report-only, "
    "fix, re-verify, max 2 rounds, and print "
    "a triage table for the commit gate; falls back to a fresh same-model "
    "subagent when no backend is available. Use when the user says 'review the "
    "diff', 'review my changes', 'review before commit', or when backlog-item "
    "delegates its review step."
)
_LAND_DESCRIPTION = (
    "Land finished work from a worktree: the commit approval gate (showing the "
    "review-diff triage table), the merge/push/cleanup gate, and, given a "
    "backlog slug, the dev_status review/approve close. Every gate stops for "
    "the user. Use when the user says 'land this', 'commit and merge', 'ship "
    "it', or when backlog-item delegates its landing step."
)
_ARG_HINTS = {
    "review-diff": "[worktree]",
    "land": "[worktree] [slug]",
    "obe-triage": "[prefix]",
    "retro": "[session or topic]",
    "shunt-artifacts": "[worktree] [--handoff]",
}
# Where each harness's copy reads its invocation arguments from.
_ARGS = {
    "claude": "`$ARGUMENTS`",
    "copilot": "the invocation's arguments",
    "opencode": "`$ARGUMENTS`",
    "agy": "the invocation's arguments",
    "pi": "the invocation's arguments",
    "pi-prompt": "`$ARGUMENTS`",
    "codex": "the invocation's arguments",
    # opencode's skill() tool passes no arguments.
    "opencode-skill": "the request that loaded this skill",
}


def _frontmatter(harness: str, skill: str, description: str) -> str:
    """Frontmatter for the generic-frontmatter skills, in each harness's house shape."""
    lines = ["---"]
    if harness not in ("opencode", "pi-prompt"):
        # opencode's skill surface requires `name:`; its command surface
        # doesn't take one.
        lines.append(f"name: {skill}")
    lines.append(f'description: "{description}"')
    if harness in ("claude", "opencode", "pi-prompt"):
        lines.append(f'argument-hint: "{_ARG_HINTS[skill]}"')
    if harness == "copilot":
        lines.append("allowed-tools: shell")
    lines.append("---")
    return "\n".join(lines)


def _land_frontmatter(harness: str) -> str:
    return _frontmatter(harness, "land", _LAND_DESCRIPTION)


# How backlog-item's copy for each harness hands off to another skill.
_DELEGATE_HOW = {
    "claude": "the `{skill}` skill (Skill tool)",
    "copilot": "the `{skill}` skill (its `skill` tool)",
    "opencode": (
        "the `{skill}` skill via opencode's native skill tool "
        '(`skill({{ name: "{skill}" }})`)'
    ),
    "agy": (
        "the {skill} skill, using the same suspend-and-return framing as step 5 "
        "(checkpoint marker, persisted return pointer, absolute-path re-read on "
        "return, restore of the item's original next_steps on return)"
    ),
    "codex": (
        "the {skill} skill, using the same suspend-and-return framing as step 5 "
        "(checkpoint marker, persisted return pointer, absolute-path re-read on "
        "return, restore of the item's original next_steps on return)"
    ),
}


def _review_step(harness: str) -> str:
    """backlog-item step 10: delegate to review-diff."""
    how = _DELEGATE_HOW[harness].format(skill="review-diff")
    return (
        f"Delegate to {how} with this item's worktree path and its spec (the "
        "`-spec.md` path in `related_files`, when there is one) — every item, no "
        "ask, `--auto` included. It reviews step 9's staged tree with a "
        "non-Claude reviewer (same-model subagent fallback), triages each "
        "finding fix or reject-with-reason, records simplifications report-only, "
        "fixes and re-verifies, max 2 rounds. "
        "Keep the report it prints (reviewer, spec and rounds lines, triage "
        "table): step 11's commit gate shows it. Don't commit here."
    )


def _land_step(harness: str) -> str:
    """backlog-item step 11: delegate to land."""
    how = _DELEGATE_HOW[harness].format(skill="land")
    return (
        f"Delegate to {how} with this item's worktree path and slug. It owns "
        "the commit gate (showing step 10's report), the merge/push/cleanup "
        "gate, and the close (`review` then `approve`, with `gate-pass` "
        "evidence when the item has a gate). Each of its gates stops for the "
        "user. Don't commit, merge, or close the item outside it."
    )


BACKLOG_ITEM_PARAMS: dict[str, dict[str, str]] = {
    "claude": {
        "FRONTMATTER": """\
---
name: backlog-item
description: "Runs a dev_status.py backlog item end-to-end: resolve, worktree, spec (escalating to grill-me only for a genuinely open design branch), adversarial-review critique, execution handoff, TDD implement, verify, commit/merge/push gates, review+approve. Use when the user says 'work on backlog item 4', 'pick up <slug>', 'let's do the next backlog item', or otherwise names a specific item to work end-to-end. Add --auto (optionally with a slug) for an unattended single-item or full-READY-batch run — commit and merge/push gates still stop live, per item."
argument-hint: "[--auto] [slug|N]"
---""",
        "OPENING_PARAGRAPH": """\
Work the named item to done, one step at a time. Every user-approval gate
in step 11 (`land`'s commit and merge gates) stops and waits for the user — never collapse two
gates into one approval. Distinct from those: the item's own `gate` field in
`dev_status.py` (step 5, and `land`'s close in step 11) is a judgment-step verification checkpoint,
not a user-approval stop — same word, different mechanism, don't conflate
them.

Invoked with `--auto` (`/backlog-item --auto [slug|N]`)? Skip straight to
the `--auto mode` section at the end of this file instead of running the
numbered steps live.""",
        "STEP1_BODY": """\
`python3 {{TOOLKIT_SCRIPTS}}/dev_status.py show <slug|N>`. Read the full
record — never start from the dashboard's one-line summary (CLAUDE.md).
Empty context/next_steps/related_files: stop and ask the user to fill them
in; don't fabricate a plan from the title. Numeric id: note the rendered rev
for `--if-rev` on the next mutating call. related_files already names a
grill plan (`{{TOOLKIT_DATA}}/grill/<slug>-plan.md`) or a spec
(`{{TOOLKIT_DATA}}/grill/<slug>-spec.md`)? Don't redraft it. Gated (`show`
has `gate.required: true`)? Skip to step 8 only if its critique already
ran against the artifact as it is now: `python3
{{TOOLKIT_SCRIPTS}}/adversarial_review.py check-notes <plan-or-spec path>`
prints `current`. Adversarial-review binds the `<artifact without
.md>-critique-notes.md` companion (e.g.
`{{TOOLKIT_DATA}}/grill/<slug>-spec-critique-notes.md`) to the artifact's
content hash when it finalizes, so any later edit reads `stale`. `stale`,
`unbound` (notes from before binding existed) or `missing`: resume at step
6; once that critique finalizes, continue at step 8 if it changed the plan
or spec in a way existing implemented changes don't satisfy, else at step
9. `no-artifact`: stop and report the recorded plan or spec file is gone —
never pass a missing path to a review, which reads it as inline text. For
a gated item this check runs before the implemented-changes shortcut
below. No gate? An
unset gate can't tell "all steps mechanical" from "paused before
classifying", so redo only step 5's gate classification against that
artifact, then continue at step 6 (which skips itself if the gate stays
unset). Worktree already has implemented, uncommitted changes (e.g. handed
back from an external executor)? Skip straight to step 9 (a gated item
takes the binding check above first).""",
        "STEP2_BODY": """\
If the item is already in-progress: STOP immediately — do not proceed to
step 3 or touch any worktree. Report the existing claim details (`claimed_by`
harness, PID, and timestamp from `show`) to the user and ask how to proceed.
Never attempt a manual PID liveness check (e.g. `ps -p <pid>`) to decide
whether to take over — `dev_status start`'s claim-collision refusal is the
authoritative enforcement path, and `--force` (`-f`) is used only on explicit
user instruction.

Otherwise (item is open): run `dev_status.py start <slug|N>` (`--if-rev <N>`
for numeric ids). On a main/master checkout, `start` now refuses (worktree
guard) — do step 3 first, then run `start` from inside the fresh worktree.
If `start` instead exits 3 naming this machine's id file, run
`dev_status.py machine-id --repair` and retry; never edit the id file by hand.""",
        "STEP5_BODY": """\
Delegate to the `spec` skill (Skill tool) with the item's context/next_steps
as the task and the item's slug as its topic slug, so it saves
`{{TOOLKIT_DATA}}/grill/<slug>-spec.md` — the path step 1's resume check
looks for. Let it draft and save the spec end-to-end (its steps 1–4) —
including its own internal escalation to `grill-me` if a field's design is
genuinely open; `/spec`'s step 3 owns that handoff and the resume-after
entirely, there is nothing to orchestrate here. Decline spec's own step 4
generation offer — step 7 below owns the handoff decision.

Once spec records its artifact path, add it to the item's related_files if
missing (CLAUDE.md's "Plans and deliverables get a path on record"). If
`/spec` delegated into `grill-me` along the way, that session's `plan_path`
is already cited from the spec's Context field — don't also record it as a
second, competing artifact.""",
        "STEP6_BODY": """\
If step 5 set a gate (judgment steps present, or the item has an
`acceptance` record), run the `adversarial-review` skill against the resulting
plan or spec file unconditionally, no ask — critique the plan before
committing to an executor. When the item has `acceptance`, pass a focus
file naming the cited contract files and ask whether the spec meets or
weakens each cited clause. If step 5 left the gate unset (all steps
mechanical, no acceptance), skip this step; a critique adds nothing to a
rote transformation.""",
        "STEP7_BODY": """\
Decide who implements the plan — ask if it isn't already obvious from the
conversation:
- **Same session, now.** Trivial/small item → go to step 8 immediately.
- **Cheaper Claude session.** Now run `grill.py mark-pending-execution
  --backlog-slug <slug>` (the plan's session, with this item's slug — not
  its own resolved-topic slug) and tell the user to resume with
  `/backlog-item <slug|N>` after `/clear`. The SessionStart hook's
  `pending-plan --consume` then prints that same `/backlog-item <slug>`
  line itself, pointing the fresh session at step 1's resume path instead
  of the plan file directly.
- **opencode/GLM-5.2 — personal projects only, never at work; this user
  does not use opencode in a work context under any circumstances.**
  Confirm the model actually exists in opencode's catalog (`opencode
  models`) before invoking — don't assume the version number is right,
  dictation has flubbed it before. From the worktree, hand off
  non-interactively: `opencode run --auto -m opencode-go/glm-5.2 "Implement
  <plan path> exactly as written — TDD, run the full suite, then STOP
  without committing and report the diff."` (`--auto` is required —
  without it, opencode auto-rejects its own tool-call permission requests
  in headless mode and silently makes no progress). GLM never gets the
  commit gate. Once it reports back, tell the user to point Claude at the
  worktree to review — that resumes at step 9.

For a work-related item, only the first two options are on the table —
don't offer the opencode/GLM route at all.""",
        "STEP8_BODY": (
            "TDD in the worktree: a failing test that proves the gap the plan "
            "names, then the minimal implementation."
        ),
        "STEP10_BODY": _review_step("claude"),
        "STEP11_BODY": _land_step("claude"),
        "AUTO_INVOCATION": """\
**Invocation.** `--auto <slug|N>` runs just that item under this mode.
`--auto` with no slug batch-processes every READY item, in dashboard order;
any IN PROGRESS item is resumed first via the existing step 1–2 logic;
BLOCKED items are skipped by construction (never READY). The queue is fixed
at the start of the run — items added to READY mid-run aren't picked up
until a later invocation. Loop the modified per-item procedure below across
the queue.""",
        "AUTO_STEP5_SPEC": """\
**Step 5 (Spec or plan)** — when delegating to the `spec` skill (Skill
   tool), state explicitly in the task text that this backlog-item run is
   `--auto`: if spec's own step 3 escalates into `grill-me` for a
   genuinely open design branch, that inner session should also run
   `grill-me --auto` rather than stopping for live Q&A.""",
        "AUTO_END_BLOCK": """\
in one pass via `AskUserQuestion`, offering each queued item exactly as its
originating CLAUDE.md protocol specifies (a backlog `add`, a `pending add`,
an `out-of-scope add`), confirming or declining each in turn.""",
        "SWARM_SECTION": "",
    },
    "copilot": {
        "FRONTMATTER": """\
---
name: backlog-item
description: "Runs a dev_status.py backlog item end-to-end: resolve, worktree, spec (escalating to grill-me only for a genuinely open design branch), adversarial-review critique, execution handoff, TDD implement, verify, commit/merge/push gates, review+approve. Use when the user says 'work on backlog item 4', 'pick up <slug>', 'let's do the next backlog item', or otherwise names a specific item to work end-to-end. Add --auto (optionally with a slug) for an unattended single-item or full-READY-batch run — commit and merge/push gates still stop live, per item. Supports --swarm[=N] concurrent and --serial prefix-queue modes via herdr."
allowed-tools: shell
---""",
        "OPENING_PARAGRAPH": """\
The target item is whatever slug or integer N the user named in their
prompt (e.g. `/backlog-item 4`, "work on backlog item 4"). If the prompt
also names `--auto` (with or without a target item), skip straight to the
`--auto mode` section at the end of this file instead of running the
numbered steps live. If the prompt names `--swarm` (e.g. `/backlog-item --swarm=3`)
or `--serial`, skip straight to the queue-runner modes section at the end of
this file. Both require `--prefix` and neither accepts a single-item target.
Otherwise, if no target item was named, ask which item — never guess.

Work the named item to done, one step at a time. Every user-approval gate
in step 11 (`land`'s commit and merge gates) stops and waits for the user — never collapse two
gates into one approval. Distinct from those: the item's own `gate` field in
`dev_status.py` (step 5, and `land`'s close in step 11) is a judgment-step verification checkpoint,
not a user-approval stop — same word, different mechanism, don't conflate
them.""",
        "STEP1_BODY": """\
`python3 {{TOOLKIT_SCRIPTS}}/dev_status.py show <slug|N>`. Read the full
record — never start from the dashboard's one-line summary (the shared
instructions file). Empty context/next_steps/related_files: stop and ask
the user to fill them in; don't fabricate a plan from the title. Numeric
id: note the rendered rev for `--if-rev` on the next mutating call.
related_files already names a grill plan (`{{TOOLKIT_DATA}}/grill/<slug>-plan.md`)
or a spec (`{{TOOLKIT_DATA}}/grill/<slug>-spec.md`)?
Don't redraft it. Gated (`show` has `gate.required: true`)? Skip to step 8
only if its critique already ran against the artifact as it is now:
`python3 {{TOOLKIT_SCRIPTS}}/adversarial_review.py check-notes <plan-or-spec
path>` prints `current`. Adversarial-review binds the `<artifact without
.md>-critique-notes.md` companion (e.g.
`{{TOOLKIT_DATA}}/grill/<slug>-spec-critique-notes.md`) to the artifact's
content hash when it finalizes, so any later edit reads `stale`. `stale`,
`unbound` (notes from before binding existed) or `missing`: resume at step
6; once that critique finalizes, continue at step 8 if it changed the plan
or spec in a way existing implemented changes don't satisfy, else at step
9. `no-artifact`: stop and report the recorded plan or spec file is gone —
never pass a missing path to a review, which reads it as inline text. For
a gated item this check runs before the implemented-changes shortcut
below. No gate? An
unset gate can't tell "all steps mechanical" from "paused before
classifying", so redo only step 5's gate classification against that
artifact, then continue at step 6 (which skips itself if the gate stays
unset).
Worktree already has implemented, uncommitted changes (e.g. handed back
from an external executor)? Skip straight to step 9 (a gated item takes
the binding check above first). Either skip: the
worktree lives at `$(dirname <repo>)/<repo-name>-<slug>`, where `<repo>` is
the absolute path from `related_files` — resolve that path explicitly and
work there, not the root checkout. Do not assume `cd ../<repo-name>-<slug>`
resolves correctly; a fresh Copilot session's ambient cwd is not guaranteed
to be the repo root.""",
        "STEP2_BODY": """\
If the item is already in-progress: STOP immediately — do not proceed to
step 3 or touch any worktree. Report the existing claim details (`claimed_by`
harness, PID, and timestamp from `show`) to the user and ask how to proceed.
Never attempt a manual PID liveness check (e.g. `ps -p <pid>`) to decide
whether to take over — `dev_status start`'s claim-collision refusal is the
authoritative enforcement path, and `--force` (`-f`) is used only on explicit
user instruction.

Otherwise (item is open): run `dev_status.py start <slug|N>` (`--if-rev <N>`
for numeric ids). On a main/master checkout, `start` now refuses (worktree
guard) — do step 3 first, then run `start` from inside the fresh worktree.
If `start` instead exits 3 naming this machine's id file, run
`dev_status.py machine-id --repair` and retry; never edit the id file by hand.""",
        "STEP5_BODY": """\
Delegate to the `spec` skill (its `skill` tool) with the item's
context/next_steps as the task and the item's slug as its topic slug, so it saves
`{{TOOLKIT_DATA}}/grill/<slug>-spec.md` — the path step 1's resume check
looks for. Let it draft and save the spec end-to-end
(its steps 1–4) — including its own internal escalation to `grill-me` if a
field's design is genuinely open; `spec`'s step 3 owns that handoff and the
resume-after entirely, there is nothing to orchestrate here. Decline spec's
own step 4 generation offer — step 7 below owns the handoff decision.

Once spec records its artifact path, add it to the item's related_files if
missing (the shared instructions file's "Plans and deliverables get a path
on record") — step 1's resume branch depends on it. If `spec` delegated
into `grill-me` along the way, that session's `plan_path` is already cited
from the spec's Context field — don't also record it as a second, competing
artifact.""",
        "STEP6_BODY": """\
If step 5 set a gate (judgment steps present, or the item has an
`acceptance` record), run the `adversarial-review` skill against the resulting
plan or spec file unconditionally, no ask — critique it before committing
to an executor. When the item has `acceptance`, pass a focus file naming
the cited contract files and ask whether the spec meets or weakens each
cited clause. If step 5 left the gate unset (all steps mechanical, no
acceptance), skip this step; a critique adds nothing to a rote
transformation.""",
        "STEP7_BODY": """\
Decide who implements the plan — ask if it isn't already obvious from the
conversation:
- **Same session, now.** Trivial/small item → go to step 8 immediately.
- **Cheaper Copilot session.** Now run `grill.py mark-pending-execution
  --backlog-slug <slug>`, using the resolved string slug from step 1,
  never the raw numeric `N` — `--backlog-slug` validates
  lowercase-kebab-case and aborts otherwise. Tell the user to start a
  fresh Copilot session — the SessionStart hook auto-prints `Resume via:
  /backlog-item <slug>`, no manual `/clear` needed (unlike Claude, where
  the user types `/clear` themselves).
- **A cheaper Copilot model, same machine.** Ask the user for the specific
  model id to run — don't parse `copilot help config` output and guess
  which entry is "the cheap one." State explicitly, before offering this
  option, that a cheaper-tier model doing unsupervised TDD is a materially
  weaker executor than the model running this session — step 9's review
  below is not optional, it's the actual safety net.

  Model check, two parts, neither skipped: (1) advisory —
  `PAGER=cat copilot help config` (Copilot has no `models` subcommand;
  this is the actual lookup), confirm the id appears under the `model:`
  key's bullet list, don't guess a near match if it's missing; (2)
  authoritative — the real invocation below, whose own exit code is the
  definitive signal per the exit-code handling further down.

  Capture the pre-handoff state first: `git -C <worktree> rev-parse
  HEAD`. Then, as one grouped command so a failing `cd` still lands in the
  log instead of leaking to this session's stderr: `(cd <worktree> &&
  timeout -k 30 1800 copilot --model <id> --allow-all-tools -p "Implement
  <absolute plan path> exactly as written — TDD, run the full suite, then
  STOP without committing or pushing.") > <logfile> 2>&1`, where
  `<worktree>` is `$(dirname <repo>)/<repo-name>-<slug>` (see step 1).
  Clear any pre-existing `<logfile>` first and create it with restrictive
  permissions (`umask 077` before the redirect, or `chmod 600` right
  after) — it can hold the child's full transcript on a work machine.
  1800s is a starting default; raise it for a repo whose own suite runs
  longer. This branch never gets the commit gate — enforced by the prompt
  above, verified below, not assumed.

  Exit-code handling once the subprocess returns:
  - **124**: `timeout` killed it (`-k 30` guarantees the process is
    actually gone even if it ignored the initial signal) — treat as a
    failure.
  - **Any other nonzero exit**: grep a bounded slice of the log (e.g.
    `tail -n 100`), never the whole file, for an explicit CLI rejection
    string ("unknown model", "invalid model", an auth error). Found →
    report it and stop. Not found → don't guess a cause (a failed `cd`, a
    crash, and an infra failure all look identical here) — report the
    exit code and log tail verbatim and stop.
  - **Zero exit**: compare `git -C <worktree> rev-parse HEAD` against the
    captured pre-handoff SHA before moving on. Moved → the child committed
    despite the prompt (`--allow-all-tools` auto-approves every tool call,
    including `git commit` — the prompt is the only enforcement) — treat
    like the step 9 rejection case below, using the pre-handoff SHA (not
    `HEAD`) as the reset target. Unchanged → proceed to step 9 as normal;
    proceed to step 9, where intended files must be staged and the
    worktree/index delta must be empty before verification; review the staged
    tree with `git diff --cached` (`--stat` first when it runs past ~50 lines),
    not only an unstaged diff. The log isn't
    needed on a clean run.

  Step 9 rejection/rework path — if review finds the diff unacceptable
  (or the committed-child case above fired): don't force it forward
  toward step 10. `git status` the worktree first, then either (a) fully
  discard via `git -C <worktree> reset --hard <pre-handoff SHA> && git -C
  <worktree> clean -fd` and retry with an adjusted prompt, or (b) fall
  back to the "Same session" branch and implement directly. Ask the user
  explicitly which, and whether to keep the child's partial diff as a
  starting point or wipe it first — don't pick automatically.""",
        "STEP8_BODY": """\
Work inside the worktree resolved in step 1 — `cd` there (or use `git -C`)
for every shell command in this step and the next three; do not run
TDD/test/diff/merge commands against the root checkout. TDD in the
worktree: a failing test that proves the gap the plan names, then the
minimal implementation.""",
        "STEP10_BODY": _review_step("copilot"),
        "STEP11_BODY": _land_step("copilot"),
        "AUTO_INVOCATION": """\
**Invocation.** `--auto` with a slug/N runs just that item under this mode.
`--auto` alone batch-processes every READY item, in dashboard order; any IN
PROGRESS item is resumed first via the existing step 1–2 logic; BLOCKED
items are skipped by construction (never READY). The queue is fixed at the
start of the run — items added to READY mid-run aren't picked up until a
later invocation. Loop the modified per-item procedure below across the
queue.""",
        "AUTO_STEP5_SPEC": """\
**Step 5 (Spec or plan)** — when delegating to the `spec` skill (its
   `skill` tool), state explicitly in the task text that this backlog-item
   run is `--auto`: if spec's own step 3 escalates into `grill-me` for a
   genuinely open design branch, that inner session should also run
   `grill-me --auto` rather than stopping for live Q&A.""",
        "AUTO_END_BLOCK": """\
subject to the mandatory digest-offer check below:

**Digest-offer check — mandatory, before the run may be reported
finished.** A digest entry that exists only in this session's context is
a finding that dies with the session: in a swarm worker, ending the turn
to "ask in plain text" is indistinguishable from finishing, so the entry
never reaches the orchestrator's relay and a manual end-of-run audit
becomes the only backstop. Which branch applies is decided by one
environment variable:

- **`COPILOT_SWARM_CAPTURE_FILE` set** — this session is a swarm worker, and
  the plain-text walk cannot work here. Write every queued digest entry
  to that file, verbatim as this shape:

  ```json
  {"offers": [{"kind": "backlog", "id": "<slug>", "summary": "<one line>"}]}
  ```

  `kind` mirrors the shared instructions file protocol each entry would otherwise have
  been offered under: `backlog` for a backlog `add`, `pending` for a
  pending-item `add`, `out-of-scope` for a rejected concept; `id` is the
  slug (or concept slug); `summary` is the one-line offer text, verdict included. Write the
  file only when there is at least one entry — an absent file already
  means "nothing to offer" downstream. Do NOT also ask the entries in
  plain text: the orchestrator reads this file when the worker settles
  and owns the single end-of-run ask for the whole run. Before ending,
  re-check every queued entry against the file — refuse to report the
  item finished with a queued-but-unwritten entry still pending.
- **Unset** — this is an ordinary attended `--auto` session: walk the
  accumulated digest in one pass, asking in plain text for each queued
  item exactly as its originating shared-instructions protocol specifies (a backlog
  `add`, a `pending add`, an `out-of-scope add`), stating a recommendation
  first and confirming or declining each in turn.""",
        "SWARM_SECTION": """\
---

## `--swarm[=N]` and `--serial` queue-runner modes

Runs the READY queue through recursive Copilot workers, each in its own herdr
tab and running `/backlog-item --auto <slug>`. `--swarm=N` runs up to N
concurrently (default 3); `--serial` uses the same scheduler with
`mode="serial"`, forces concurrency one, and waits for confirmed teardown
before selecting another item. Both require
`HERDR_ENV=1` (this session must itself be running inside a herdr-managed
pane); if it isn't, say so and stop rather than falling back to `--auto`
silently.

Queue selection is delegated to `swarm_spawn`. Pass it a `prefix` scoping
the run (`meta-` for tooling work, `iron-lb-` for that project, and so on)
rather than a fixed list of slugs: it re-reads the READY set from
`dev_status.py` on every call, so an item unblocked by a worker that just
finished is picked up on the next spawn without you naming it. A `prefix` is
required when you do not pass `items` — selecting from the whole READY queue
unscoped would pull unrelated projects into one run. Neither mode takes a
single-item target. If the invocation carried `--items <slug...>` or
`--exclude <slug...>`, pass those through to `swarm_spawn` (`items` /
`exclude`) alongside the prefix; the run's scope persists once the first spawn
sets it, so later spawns (and a resume) reuse it. Concurrent mode requires `worker_safe: true`; serial mode
requires `serial_safe: true`, allowing single-repository harness work while
refusing cross-repo, work/unknown, pathless, unresolved, or mismatched items.

Uses the `swarm_spawn`, `swarm_poll`, `swarm_amend`, and `swarm_resolve_blocked` tools
provided by the Copilot swarm extension (`copilot/extensions/swarm/`) — never hand-compose
`herdr` bash commands for this; the tools own argv safety, state persistence across
a crash/restart, crash recovery, and concurrency-cap accounting.

1. Pick a `runId` for this invocation (e.g. a short timestamp-based slug)
   and call `swarm_spawn` with the run's `prefix`, explicit `mode`, (for
   concurrent mode) concurrency, and any `items`/`exclude` from the invocation
   tail — it
   spawns up to the cap, reporting any items skipped (cap), deferred (file
   overlap) or failed to spawn.

   **`pluginDir`.** Every worker is started with `--plugin-dir <pluginDir>`.
   Omitted, it is the swarm plugin the tool itself was loaded from, located
   from its own install. Pass it on the first `swarm_spawn` call for a `runId`
   only to run workers against a different checkout -- e.g. a worktree's
   `copilot/extensions/swarm` (via `git rev-parse --show-toplevel` plus that
   suffix). It persists on the run's state, so later `swarm_spawn` calls for
   the same `runId` (and crash recovery) reuse it automatically -- no need to
   repeat it.

   **Resume.** If the invocation carried `resume <runId> --prefix <prefix>`
   (sent by `herdr_queue_runner.py restart`, which closed and relaunched this
   orchestrator), do not pick a fresh runId: call `swarm_spawn` and
   `swarm_poll` with that exact runId, prefix, and mode. State persistence loads the
   persisted state for that runId, reconciles it against herdr's live agent
   list, and keeps already-tried items from being re-selected. Resuming an
   unknown runId degrades safely to a fresh state under that id. The persisted
   mode is sticky and an explicit mismatch refuses. Say in your
   first turn that you are resuming `<runId>` rather than starting fresh.

   **Deferred is not skipped.** Two items whose `related_files` name the same
   file — or that declare the same `resource_tags` value, which the scheduler
   treats as an exclusive-resource claim through the same collision check —
   are never spawned into the same wave: each worker gets its own worktree,
   so the second to merge would conflict, and two items needing the same
   exclusive resource would contend for it. A deferred item is still owed
   and becomes schedulable once the worker it collided with finishes; a
   skipped one was only held back by the concurrency cap and is coming next
   wave regardless. Both are named in the tool's result text. `resource_tags`
   are fixed once an item is in progress; change them by reopening the item
   first.

   Each worker's agent is started with `--allow-all-tools`, which auto-approves
   every tool call -- unlike pi, Copilot CLI has no separate unattended-mode
   env var, so `tab create` sets nothing extra.

2. Loop: call `swarm_poll`. It blocks until at least one worker settles and
   returns every event that settled in that window (process all of them
   before polling again):
   - **`blocked`** — a worker hit an approval gate (almost always
     `land`'s commit or merge/push gate in step 11, or another stop). `swarm_poll` reports that
     event with the quoted prompt. Never answer commit or merge gates on the
     user's behalf. Call `swarm_resolve_blocked` with the agent id and prompt.
     Note: Copilot swarm currently delegates option matching to manual
     resolution (`needs_manual:`), reporting the worker tab id and prompt so
     the user can attach directly (`herdr agent attach <id>`) or answer.
   - **`still_working`** — a check-in, **not an outcome**. The worker is still
     active and within its working budget. Relay check-in status to the user
     if appropriate, then continue polling. It frees no concurrency slot.
   - **`finished`** / **`timed_out`** / **`error`** — record the outcome for
     the end-of-run digest; all three normally close that worker's tab and free
     its slot. In serial mode, `teardown_ambiguous` still occupies the slot:
     follow the exact close-and-reconcile instruction before continuing. A
     freed slot is the cue to call `swarm_spawn` again with the same `runId`,
     `prefix`, and mode to re-read the dynamic topological READY frontier.

3. Repeat steps 1 and 2 — spawn, poll, spawn again — until `swarm_spawn`
   reports nothing left to spawn, `swarm_poll` reports no active workers, and
   the digest accounts for the whole queue. Serial quiescence includes a fresh
   dashboard so descendants left BLOCKED by a failed item remain visible.

4. **End of run** — a dashboard-style summary of every item processed (done,
   flagged, stopped on budget, failed), then walk any accumulated
   proactive-capture digest entries (including those captured from workers via
   `COPILOT_SWARM_CAPTURE_FILE`).

Step 11's (`land`'s) live-approval requirement is never bypassed in this mode.""",
    },
    "opencode": {
        "FRONTMATTER": """\
---
description: "Runs a dev_status.py backlog item end-to-end: resolve, worktree, spec (escalating to grill-me only for a genuinely open design branch), adversarial-review critique, execution handoff, TDD implement, verify, commit/merge/push gates, review+approve. Use when the user says 'work on backlog item 4', 'pick up <slug>', 'let's do the next backlog item', or otherwise names a specific item to work end-to-end. Add --auto (optionally with a slug) for an unattended single-item or full-READY-batch run — commit and merge/push gates still stop live, per item."
---""",
        "OPENING_PARAGRAPH": """\
Work the named item to done, one step at a time. `$ARGUMENTS` holds the
invocation: strip a leading `--auto` token if present (note that it was
given) — what remains is the target item, a slug or an integer N. If
`--auto` was given, skip straight to the `--auto mode` section at the end
of this file instead of running the numbered steps live. Otherwise, if the
remaining target is empty, ask the user which item — never guess. Every
user-approval gate in step 11 (`land`'s commit and merge gates) stops and waits for the user —
never collapse two gates into one approval. Distinct from those: the item's
own `gate` field in `dev_status.py` (step 5, and `land`'s close in step 11) is a judgment-step
verification checkpoint, not a user-approval stop — same word, different
mechanism, don't conflate them.""",
        "STEP1_BODY": """\
`python3 {{TOOLKIT_SCRIPTS}}/dev_status.py show $ARGUMENTS`. Read the full
record — never start from the dashboard's one-line summary (the shared
instructions file). Empty context/next_steps/related_files: stop and ask
the user to fill them in; don't fabricate a plan from the title. Numeric
id: note the rendered rev for `--if-rev` on the next mutating call.
related_files already names a grill plan (`{{TOOLKIT_DATA}}/grill/<slug>-plan.md`)
or a spec (`{{TOOLKIT_DATA}}/grill/<slug>-spec.md`)? Don't redraft it.
Gated (`show` has `gate.required: true`)? Skip to step 8 only if its
critique already ran against the artifact as it is now: `python3
{{TOOLKIT_SCRIPTS}}/adversarial_review.py check-notes <plan-or-spec path>`
prints `current`. Adversarial-review binds the `<artifact without
.md>-critique-notes.md` companion (e.g.
`{{TOOLKIT_DATA}}/grill/<slug>-spec-critique-notes.md`) to the artifact's
content hash when it finalizes, so any later edit reads `stale`. `stale`,
`unbound` (notes from before binding existed) or `missing`: resume at step
6; once that critique finalizes, continue at step 8 if it changed the plan
or spec in a way existing implemented changes don't satisfy, else at step
9. `no-artifact`: stop and report the recorded plan or spec file is gone —
never pass a missing path to a review, which reads it as inline text. For
a gated item this check runs before the implemented-changes shortcut
below. No gate? An
unset gate can't tell "all steps mechanical" from "paused before
classifying", so redo only step 5's gate classification against that
artifact, then continue at step 6 (which skips itself if the gate stays
unset). Worktree already has implemented, uncommitted changes (e.g. handed
back from an external executor)? Skip straight to step 9 (a gated item
takes the binding check above first).""",
        "STEP2_BODY": """\
If the item is already in-progress: STOP immediately — do not proceed to
step 3 or touch any worktree. Report the existing claim details (`claimed_by`
harness, PID, and timestamp from `show`) to the user and ask how to proceed.
Never attempt a manual PID liveness check (e.g. `ps -p <pid>`) to decide
whether to take over — `dev_status start`'s claim-collision refusal is the
authoritative enforcement path, and `--force` (`-f`) is used only on explicit
user instruction.

Otherwise (item is open): run `dev_status.py start $ARGUMENTS` (`--if-rev <N>`
for numeric ids). On a main/master checkout, `start` now refuses (worktree
guard) — do step 3 first, then run `start` from inside the fresh worktree.
If `start` instead exits 3 naming this machine's id file, run
`dev_status.py machine-id --repair` and retry; never edit the id file by hand.""",
        "STEP5_BODY": """\
Load the `spec` skill via opencode's native skill tool
(`skill({ name: "spec" })`) with the item's context/next_steps as the task
and the item's slug as its topic slug, so it saves
`{{TOOLKIT_DATA}}/grill/<slug>-spec.md` — the path step 1's resume check
looks for.
Let it draft and save the spec end-to-end (its steps 1–4) — including its
own internal escalation to `grill-me` if a field's design is genuinely
open; `spec`'s step 3 owns that handoff and the resume-after entirely,
there is nothing to orchestrate here. Decline spec's own step 4 generation
offer — step 7 below owns the handoff decision.

Once spec records its artifact path, add it to the item's related_files if
missing (CLAUDE.md's "Plans and deliverables get a path on record"). If
`spec` delegated into `grill-me` along the way, that session's `plan_path`
is already cited from the spec's Context field — don't also record it as a
second, competing artifact.""",
        "STEP6_BODY": """\
If step 5 set a gate (judgment steps present, or the item has an
`acceptance` record), run the `adversarial-review` skill (same skill tool,
`skill({ name: "adversarial-review" })`) against the resulting plan or spec
file unconditionally, no ask — critique it before committing to an
executor. When the item has `acceptance`, pass a focus file naming the
cited contract files and ask whether the spec meets or weakens each cited
clause. If step 5 left the gate unset (all steps mechanical, no
acceptance), skip this step; a critique adds nothing to a rote
transformation.""",
        "STEP7_BODY": """\
Decide who implements the plan — ask if it isn't already obvious from the
conversation:
- **Same session, now.** Trivial/small item → go to step 8 immediately.
- **Fresh opencode session.** Now run `grill.py mark-pending-execution
  --backlog-slug <slug>` (the plan's session, with this item's slug — not
  its own resolved-topic slug) and tell the user to start a fresh session
  and type `/backlog-item <slug|N>`. opencode has no SessionStart hook to
  auto-surface the marked plan (the hooks→plugin port is still deferred), so
  the typed command IS the resume path — step 1 sees the plan in
  related_files and skips to step 8.
- **Different/cheaper model.** Confirm the model actually exists in
  opencode's catalog (`opencode models`) before invoking — don't assume the
  version number is right, dictation has flubbed it before. From the
  worktree, hand off non-interactively: `opencode run --auto -m
  <provider/model> "Implement <plan path> exactly as written — TDD, run the
  full suite, then STOP without committing and report the diff."`
  (`--auto` is required — without it, opencode auto-rejects its own
  tool-call permission requests in headless mode and silently makes no
  progress). An external executor never gets the commit gate. Once it
  reports back, review — that resumes at step 9.""",
        "STEP8_BODY": (
            "TDD in the worktree: a failing test that proves the gap the plan "
            "names, then the minimal implementation."
        ),
        "STEP10_BODY": _review_step("opencode"),
        "STEP11_BODY": _land_step("opencode"),
        "AUTO_INVOCATION": """\
**Invocation.** A slug/N present after stripping `--auto` runs just that
item under this mode. No slug batch-processes every READY item, in
dashboard order; any IN PROGRESS item is resumed first via the existing
step 1–2 logic; BLOCKED items are skipped by construction (never READY).
The queue is fixed at the start of the run — items added to READY mid-run
aren't picked up until a later invocation. Loop the modified per-item
procedure below across the queue.""",
        "AUTO_STEP5_SPEC": """\
**Step 5 (Spec or plan)** — when loading the `spec` skill
   (`skill({ name: "spec" })`), state explicitly in the task text that this
   backlog-item run is `--auto`: if spec's own step 3 escalates into
   `grill-me` for a genuinely open design branch, tell it to run that inner
   session as `grill-me --auto` too, rather than stopping for live Q&A.""",
        "AUTO_END_BLOCK": """\
in one pass via the `question` tool, offering each queued item exactly as
its originating CLAUDE.md protocol specifies (a backlog `add`, a
`pending add`, an `out-of-scope add`), confirming or declining each in turn.""",
        "SWARM_SECTION": "",
    },
    "agy": {
        "FRONTMATTER": """\
---
name: backlog-item
description: "Runs a dev_status.py backlog item end-to-end: resolve, worktree, spec/plan, adversarial-review critique, execution handoff, TDD implement, verify, commit/merge/push gates, review+approve. Use when the user says 'work on backlog item 4', 'pick up <slug>', 'let's do the next backlog item', or otherwise names a specific item to work end-to-end. Add --auto (optionally with a slug) for an unattended single-item or full-READY-batch run — commit and merge/push gates still stop live, per item."
---""",
        "OPENING_PARAGRAPH": """\
Work the named item to done, one step at a time. If the user's prompt names
`--auto` (with or without a target item), skip straight to the `--auto
mode` section at the end of this file instead of running the numbered
steps live. Otherwise, if the user didn't name a specific item (slug or N),
ask which one — never guess. Every user-approval gate in step 11 (`land`'s
commit and merge gates) stops and waits for the user — never collapse two gates into one
approval. Distinct from those: the item's own `gate` field in
`dev_status.py` (step 5, and `land`'s close in step 11) is a judgment-step verification
checkpoint, not a user-approval stop — same word, different mechanism,
don't conflate them.""",
        "STEP1_BODY": """\
`python3 {{TOOLKIT_SCRIPTS}}/dev_status.py show <slug|N>`. Read the full
record — never start from the dashboard's one-line summary (the shared
instructions file). Empty context/next_steps/related_files: stop and ask
the user to fill them in; don't fabricate a plan from the title. Numeric
id: note the rendered rev for `--if-rev` on the next mutating call.
related_files already names a grill plan (`{{TOOLKIT_DATA}}/grill/<slug>-plan.md`)
or a spec (`{{TOOLKIT_DATA}}/grill/<slug>-spec.md`)? Don't redraft it.
Gated (`show` has `gate.required: true`)? Skip to step 8 only if its
critique already ran against the artifact as it is now: `python3
{{TOOLKIT_SCRIPTS}}/adversarial_review.py check-notes <plan-or-spec path>`
prints `current`. Adversarial-review binds the `<artifact without
.md>-critique-notes.md` companion (e.g.
`{{TOOLKIT_DATA}}/grill/<slug>-spec-critique-notes.md`) to the artifact's
content hash when it finalizes, so any later edit reads `stale`. `stale`,
`unbound` (notes from before binding existed) or `missing`: resume at step
6; once that critique finalizes, continue at step 8 if it changed the plan
or spec in a way existing implemented changes don't satisfy, else at step
9. `no-artifact`: stop and report the recorded plan or spec file is gone —
never pass a missing path to a review, which reads it as inline text. For
a gated item this check runs before the implemented-changes shortcut
below. No gate? An
unset gate can't tell "all steps mechanical" from "paused before
classifying", so redo only step 5's gate classification against that
artifact, then continue at step 6 (which skips itself if the gate stays
unset). Worktree already has implemented, uncommitted changes (e.g. handed
back from an external executor)? Skip straight to step 9 (a gated item
takes the binding check above first). `next_steps` starts with "Resume
backlog-item at step N" (a return pointer left by an earlier suspend, see
step 5–6)? That step N is where to resume, not step 1's normal dispatch.""",
        "STEP2_BODY": """\
If the item is already in-progress: STOP immediately — do not proceed to
step 3 or touch any worktree. Report the existing claim details (`claimed_by`
harness, PID, and timestamp from `show`) to the user and ask how to proceed.
Never attempt a manual PID liveness check (e.g. `ps -p <pid>`) to decide
whether to take over — `dev_status start`'s claim-collision refusal is the
authoritative enforcement path, and `--force` (`-f`) is used only on explicit
user instruction.

Otherwise (item is open): run `dev_status.py start <slug|N>` (`--if-rev <N>`
for numeric ids). On a main/master checkout, `start` now refuses (worktree
guard) — do step 3 first, then run `start` from inside the fresh worktree.
If `start` instead exits 3 naming this machine's id file, run
`dev_status.py machine-id --repair` and retry; never edit the id file by hand.""",
        "STEP5_BODY": """\
Delegate to the spec skill with the item's context/next_steps as the task
and the item's slug as its topic slug, so it saves
`{{TOOLKIT_DATA}}/grill/<slug>-spec.md` — the path step 1's resume check
looks for.
Suspend this procedure while it runs. agy has no discrete "Skill" tool
call — a skill loads by reading its SKILL.md into this same conversation —
so a long sub-conversation inside spec (and any `grill-me` escalation it
makes) can push this procedure's own state out of effective attention.
This is the suspend-and-return framing steps 6, 10, and 11 reuse:
1. Print a literal checkpoint marker: `[CHECKPOINT: suspending backlog-item
   at step 5 for spec; resume recording its artifact when it finishes]`.
2. Persist the same return pointer somewhere that outlives the chat
   transcript — this harness auto-compresses context under length
   pressure, so the marker alone isn't enough: `dev_status.py update
   <slug> '{"next_steps": "Resume backlog-item at step 5 after spec
   finishes - <original next_steps preserved/appended>"}'`.
3. Run spec's protocol to actual completion: let it draft and save the
   spec end-to-end (its steps 1–4) — including its own internal escalation
   to `grill-me` if a field's design is genuinely open; spec's step 3 owns
   that handoff and the resume-after entirely, there is nothing to
   orchestrate here. Decline spec's own step 4 generation offer — step 7
   below owns the handoff decision.
4. On return, read `~/.gemini/antigravity-cli/skills/backlog-item/SKILL.md`'s own
   step 5 text by its literal absolute path before resuming — don't rely on
   recalling it from earlier in the conversation. Then restore the item's
   original next_steps with another `dev_status.py update`, so the resume
   pointer doesn't outlive the suspension.

Once spec records its artifact path, add it to the item's related_files if
missing (the shared instructions file's "Plans and deliverables get a path
on record"). If spec delegated into `grill-me` along the way, that
session's `plan_path` is already cited from the spec's Context field —
don't also record it as a second, competing artifact.""",
        "STEP6_BODY": """\
If step 5 set a gate (judgment steps present, or the item has an
`acceptance` record), run the adversarial-review skill against the resulting
plan or spec file unconditionally, no ask, using the same suspend-and-return
framing as step 5 (checkpoint marker, persisted return pointer,
absolute-path re-read on return, restore of the item's original next_steps
on return) — critique the plan before committing to an executor. When the
item has `acceptance`, pass a focus file naming the cited contract files
and ask whether the spec meets or weakens each cited clause. If step 5
left the gate unset (all steps mechanical, no acceptance), skip this step;
a critique adds nothing to a rote transformation.""",
        "STEP7_BODY": """\
Decide who implements the plan — ask if it isn't already obvious from the
conversation, in plain conversational text with a stated recommendation (agy
has no structured multi-choice widget — state the options, recommend one,
then stop and wait for an actual reply, don't assume the recommended option
was accepted):

- **Same session, now.** Trivial/small item → go to step 8 immediately.
- **Cheaper agy session.** Run `grill.py mark-pending-execution
  --backlog-slug <slug>` (the plan's session, with this item's slug — not
  its own resolved-topic slug), then tell the user to start a fresh agy
  session and type `/backlog-item <slug|N>` themselves. agy has no
  `SessionStart`-equivalent hook (confirmed: `hooks.md` lists only
  `PreToolUse`/`PostToolUse`/`PreInvocation`/`PostInvocation`/`Stop`) to
  auto-surface the marked plan, so the typed command IS the resume path —
  step 1 sees the plan in related_files and skips to step 8.
- **A cheaper agy model, same machine.** Personal projects only, never at
  work. Ask the user to name the specific model id to run (don't parse `agy
  models` stdout and guess which entry is "the cheap one" — that's brittle
  to catalog/format drift). State explicitly, before offering this option,
  that a flash-tier model doing unsupervised TDD (implement, run tests,
  debug, iterate) is a materially weaker executor than the model running
  this session — step 9's review below is not optional for this branch,
  it's the actual safety net. If chosen: this is a blocking subprocess call
  from this session's own Bash access (the same shape as opencode's `run -m
  <model>` handoff on other harnesses), not an out-of-band handoff like the
  cheaper-session option above — say so, so the user knows this session's
  own context/tokens pay for it. Redirect the child's output to a file
  rather than letting the full streaming transcript land in this session's
  context: `agy -p --model <id> "Implement <plan path> exactly as written —
  TDD, run the full suite, then STOP without committing and report the
  diff." > /tmp/<slug>-handoff.log 2>&1`, then read back only the final
  summary/diff from the log. This branch never gets the commit gate. Once
  it reports back, review the diff yourself — that resumes at step 9.

For a work-related item, only the first two options are on the table —
don't offer the cheaper-model branch at all.""",
        "STEP8_BODY": (
            "TDD in the worktree: a failing test that proves the gap the plan "
            "names, then the minimal implementation."
        ),
        "STEP10_BODY": _review_step("agy"),
        "STEP11_BODY": _land_step("agy"),
        "AUTO_INVOCATION": """\
**Invocation.** `--auto` with a slug/N runs just that item under this mode.
`--auto` alone batch-processes every READY item, in dashboard order; any IN
PROGRESS item is resumed first via the existing step 1–2 logic; BLOCKED
items are skipped by construction (never READY). The queue is fixed at the
start of the run — items added to READY mid-run aren't picked up until a
later invocation. Loop the modified per-item procedure below across the
queue. This mode does not remove the need for step 5/6's suspend-and-return
checkpoint discipline around delegating into `spec` and `adversarial-review` —
it still applies unchanged; step 5's checkpoint marker and persisted
`next_steps` pointer just also carry the auto-context note from point 3
below.""",
        "AUTO_STEP5_SPEC": """\
**Step 5 (Spec or plan)** — when delegating to the spec skill, the
   checkpoint marker and persisted `next_steps` pointer step 5 already
   requires also state explicitly that this backlog-item run is `--auto`:
   if spec's own step 3 escalates into `grill-me` for a genuinely open
   design branch, that inner session runs `grill-me --auto` rather than
   stopping for live Q&A.""",
        "AUTO_END_BLOCK": """\
in one pass, asking in plain conversational text for each queued item
exactly as its originating shared-instructions protocol specifies (a
backlog `add`, a `pending add`, an `out-of-scope add`), stating a
recommendation first, then stopping and waiting for an actual reply before
each next entry.""",
        "SWARM_SECTION": "",
    },
    "codex": {
        # Mechanics mirror agy's: no discrete Skill tool call (skills load by
        # reading SKILL.md), no structured multi-choice widget, no provisioned
        # SessionStart hook. Codex-specific: `codex exec` for headless runs.
        "FRONTMATTER": """\
---
name: backlog-item
description: "Runs a dev_status.py backlog item end-to-end: resolve, worktree, spec/plan, adversarial-review critique, execution handoff, TDD implement, verify, commit/merge/push gates, review+approve. Use when the user says 'work on backlog item 4', 'pick up <slug>', 'let's do the next backlog item', or otherwise names a specific item to work end-to-end. Add --auto (optionally with a slug) for an unattended single-item or full-READY-batch run — commit and merge/push gates still stop live, per item."
---""",
        "OPENING_PARAGRAPH": """\
Work the named item to done, one step at a time. If the user's prompt names
`--auto` (with or without a target item), skip straight to the `--auto
mode` section at the end of this file instead of running the numbered
steps live. Otherwise, if the user didn't name a specific item (slug or N),
ask which one — never guess. Every user-approval gate in step 11 (`land`'s
commit and merge gates) stops and waits for the user — never collapse two gates into one
approval. Distinct from those: the item's own `gate` field in
`dev_status.py` (step 5, and `land`'s close in step 11) is a judgment-step verification
checkpoint, not a user-approval stop — same word, different mechanism,
don't conflate them.""",
        "STEP1_BODY": """\
`python3 {{TOOLKIT_SCRIPTS}}/dev_status.py show <slug|N>`. Read the full
record — never start from the dashboard's one-line summary (the shared
instructions file). Empty context/next_steps/related_files: stop and ask
the user to fill them in; don't fabricate a plan from the title. Numeric
id: note the rendered rev for `--if-rev` on the next mutating call.
related_files already names a grill plan (`{{TOOLKIT_DATA}}/grill/<slug>-plan.md`)
or a spec (`{{TOOLKIT_DATA}}/grill/<slug>-spec.md`)? Don't redraft it.
Gated (`show` has `gate.required: true`)? Skip to step 8 only if its
critique already ran against the artifact as it is now: `python3
{{TOOLKIT_SCRIPTS}}/adversarial_review.py check-notes <plan-or-spec path>`
prints `current`. Adversarial-review binds the `<artifact without
.md>-critique-notes.md` companion (e.g.
`{{TOOLKIT_DATA}}/grill/<slug>-spec-critique-notes.md`) to the artifact's
content hash when it finalizes, so any later edit reads `stale`. `stale`,
`unbound` (notes from before binding existed) or `missing`: resume at step
6; once that critique finalizes, continue at step 8 if it changed the plan
or spec in a way existing implemented changes don't satisfy, else at step
9. `no-artifact`: stop and report the recorded plan or spec file is gone —
never pass a missing path to a review, which reads it as inline text. For
a gated item this check runs before the implemented-changes shortcut
below. No gate? An
unset gate can't tell "all steps mechanical" from "paused before
classifying", so redo only step 5's gate classification against that
artifact, then continue at step 6 (which skips itself if the gate stays
unset). Worktree already has implemented, uncommitted changes (e.g. handed
back from an external executor)? Skip straight to step 9 (a gated item
takes the binding check above first). `next_steps` starts with "Resume
backlog-item at step N" (a return pointer left by an earlier suspend, see
step 5–6)? That step N is where to resume, not step 1's normal dispatch.""",
        "STEP2_BODY": """\
If the item is already in-progress: STOP immediately — do not proceed to
step 3 or touch any worktree. Report the existing claim details (`claimed_by`
harness, PID, and timestamp from `show`) to the user and ask how to proceed.
Never attempt a manual PID liveness check (e.g. `ps -p <pid>`) to decide
whether to take over — `dev_status start`'s claim-collision refusal is the
authoritative enforcement path, and `--force` (`-f`) is used only on explicit
user instruction.

Otherwise (item is open): run `dev_status.py start <slug|N>` (`--if-rev <N>`
for numeric ids). On a main/master checkout, `start` now refuses (worktree
guard) — do step 3 first, then run `start` from inside the fresh worktree.
If `start` instead exits 3 naming this machine's id file, run
`dev_status.py machine-id --repair` and retry; never edit the id file by hand.""",
        "STEP5_BODY": """\
Delegate to the spec skill with the item's context/next_steps as the task
and the item's slug as its topic slug, so it saves
`{{TOOLKIT_DATA}}/grill/<slug>-spec.md` — the path step 1's resume check
looks for.
Suspend this procedure while it runs. Codex has no discrete "Skill" tool
call — a skill loads by reading its SKILL.md into this same conversation —
so a long sub-conversation inside spec (and any `grill-me` escalation it
makes) can push this procedure's own state out of effective attention.
This is the suspend-and-return framing steps 6, 10, and 11 reuse:
1. Print a literal checkpoint marker: `[CHECKPOINT: suspending backlog-item
   at step 5 for spec; resume recording its artifact when it finishes]`.
2. Persist the same return pointer somewhere that outlives the chat
   transcript: `dev_status.py update <slug> '{"next_steps": "Resume
   backlog-item at step 5 after spec finishes - <original next_steps
   preserved/appended>"}'`.
3. Run spec's protocol to actual completion: let it draft and save the
   spec end-to-end (its steps 1–4) — including its own internal escalation
   to `grill-me` if a field's design is genuinely open; spec's step 3 owns
   that handoff and the resume-after entirely, there is nothing to
   orchestrate here. Decline spec's own step 4 generation offer — step 7
   below owns the handoff decision.
4. On return, read `~/.codex/skills/backlog-item/SKILL.md`'s own
   step 5 text by its literal absolute path before resuming — don't rely on
   recalling it from earlier in the conversation. Then restore the item's
   original next_steps with another `dev_status.py update`, so the resume
   pointer doesn't outlive the suspension.

Once spec records its artifact path, add it to the item's related_files if
missing (the shared instructions file's "Plans and deliverables get a path
on record"). If spec delegated into `grill-me` along the way, that
session's `plan_path` is already cited from the spec's Context field —
don't also record it as a second, competing artifact.""",
        "STEP6_BODY": """\
If step 5 set a gate (judgment steps present, or the item has an
`acceptance` record), run the adversarial-review skill against the resulting
plan or spec file unconditionally, no ask, using the same suspend-and-return
framing as step 5 (checkpoint marker, persisted return pointer,
absolute-path re-read on return, restore of the item's original next_steps
on return) — critique the plan before committing to an executor. When the
item has `acceptance`, pass a focus file naming the cited contract files
and ask whether the spec meets or weakens each cited clause. If step 5
left the gate unset (all steps mechanical, no acceptance), skip this step;
a critique adds nothing to a rote transformation.""",
        "STEP7_BODY": """\
Decide who implements the plan — ask if it isn't already obvious from the
conversation, in plain conversational text with a stated recommendation (Codex
has no structured multi-choice widget — state the options, recommend one,
then stop and wait for an actual reply, don't assume the recommended option
was accepted):

- **Same session, now.** Trivial/small item → go to step 8 immediately.
- **Cheaper codex session.** Run `grill.py mark-pending-execution
  --backlog-slug <slug>` (the plan's session, with this item's slug — not
  its own resolved-topic slug), then tell the user to start a fresh codex
  session, invoke this skill explicitly (`$backlog-item <slug|N>`), and
  follow it. Codex has a `SessionStart` hook event, but this toolkit
  provisions no codex hooks (per-definition trust review via `/hooks` is a
  poor fit for provisioned files), so the explicit invocation IS the resume
  path — step 1 sees the plan in related_files and skips to step 8.
- **A cheaper codex model, same machine.** Personal projects only, never at
  work. Ask the user to name the specific model id to run (don't parse
  `codex exec` catalog output and guess which entry is "the cheap one" —
  that's brittle to catalog/format drift). State explicitly, before
  offering this option, that a small-tier model doing unsupervised TDD
  (implement, run tests, debug, iterate) is a materially weaker executor
  than the model running this session — step 9's review below is not
  optional for this branch, it's the actual safety net. If chosen: this is
  a blocking subprocess call from this session's own shell access, not an
  out-of-band handoff — say so, so the user knows this session's own
  context/tokens pay for it. Redirect the child's output to a file rather
  than letting the full streaming transcript land in this session's
  context: `codex exec "Implement <plan path> exactly as written — TDD,
  run the full suite, then STOP without committing and report the diff."
  > /tmp/<slug>-handoff.log 2>&1`, then read back only the final
  summary/diff from the log. This branch never gets the commit gate. Once
  it reports back, review the diff yourself — that resumes at step 9.

For a work-related item, only the first two options are on the table —
don't offer the cheaper-model branch at all.""",
        "STEP8_BODY": """\
TDD in the worktree: a failing test that proves the gap the plan names, then the minimal implementation.""",
        "STEP10_BODY": _review_step("codex"),
        "STEP11_BODY": _land_step("codex"),
        "AUTO_INVOCATION": """\
**Invocation.** `--auto` with a slug/N runs just that item under this mode.
`--auto` alone batch-processes every READY item, in dashboard order; any IN
PROGRESS item is resumed first via the existing step 1–2 logic; BLOCKED
items are skipped by construction (never READY). The queue is fixed at the
start of the run — items added to READY mid-run aren't picked up until a
later invocation. Loop the modified per-item procedure below across the
queue. This mode does not remove the need for step 5/6's suspend-and-return
checkpoint discipline around delegating into `spec` and `adversarial-review` —
it still applies unchanged; step 5's checkpoint marker and persisted
`next_steps` pointer just also carry the auto-context note from point 3
below.""",
        "AUTO_STEP5_SPEC": """\
**Step 5 (Spec or plan)** — when delegating to the spec skill, the
   checkpoint marker and persisted `next_steps` pointer step 5 already
   requires also state explicitly that this backlog-item run is `--auto`:
   if spec's own step 3 escalates into `grill-me` for a genuinely open
   design branch, that inner session runs `grill-me --auto` rather than
   stopping for live Q&A.""",
        "AUTO_END_BLOCK": """\
in one pass, asking in plain conversational text for each queued item
exactly as its originating shared-instructions protocol specifies (a
backlog `add`, a `pending add`, an `out-of-scope add`), stating a
recommendation first, then stopping and waiting for an actual reply before
each next entry.""",
        "SWARM_SECTION": "",
    },
    "pi": {
        "FRONTMATTER": """\
---
name: backlog-item
description: "Runs a dev_status.py backlog item end-to-end: resolve, worktree, spec (escalating to grill-me only for a genuinely open design branch), adversarial-review critique, execution handoff, TDD implement, verify, commit/merge/push gates, review+approve. Use when the user says 'work on backlog item 4', 'pick up <slug>', 'let's do the next backlog item', or otherwise names a specific item to work end-to-end. Add --auto (optionally with a slug) for an unattended single-item or full-READY-batch run — commit and merge/push gates still stop live, per item. Supports --swarm[=N] concurrent and --serial prefix-queue modes via herdr; see pi/prompts/backlog-item.md for the full procedure."
---""",
        "OPENING_PARAGRAPH": """\
Work the named item to done, one step at a time. If the invocation names
`--auto` (with or without a target item), skip straight to the `--auto
mode` section at the end of this file instead of running the numbered
steps live. Otherwise, if no target item (slug or N) was named, ask which
one — never guess. Every user-approval gate in step 11 (`land`'s commit and merge gates) stops
and waits for the user — never collapse two gates into one approval.
Distinct from those: the item's own `gate` field in `dev_status.py` (step
5, and `land`'s close in step 11) is a judgment-step verification checkpoint, not a
user-approval stop — same word, different mechanism, don't conflate them.

There is also a `--swarm[=N]` mode -- `N` concurrent recursive pi workers
via herdr fanning out over the full READY queue, instead of one item at a
time. This generated copy doesn't carry that procedure (avoids a second copy
drifting out of sync); type `/backlog-item --swarm[=N]` directly, which runs
`pi/prompts/backlog-item.md` -- read that file for the full `--swarm[=N]
mode` section.""",
        "STEP1_BODY": """\
Call the `dev_status` tool with `action: "show", slug: "<slug|N>"` (works
whether the identifier is a real slug or a numeric position — `show` is
read-only except for the dead-claim sweep: a dead session's stale claim on
any in-progress item it sees is reverted to open, live claims are never
touched). Its response's `id` field is this item's real slug — use that
resolved slug for every remaining step below (every mutating `dev_status`
action refuses a numeric slug outright). Read the full record — never start
from the dashboard's one-line summary (CLAUDE.md). Empty
context/next_steps/related_files: stop and ask the user to fill them in;
don't fabricate a plan from the title. related_files already names a grill
plan (`{{TOOLKIT_DATA}}/grill/<slug>-plan.md`) or a spec
(`{{TOOLKIT_DATA}}/grill/<slug>-spec.md`)? Don't redraft it. Gated (`show`
has `gate.required: true`)? Skip to step 8 only if its critique already
ran against the artifact as it is now: the `adversarial_review` tool's
`check-notes` action with `planFile` set to that plan or spec path prints
`current`. Adversarial-review binds the `<artifact without
.md>-critique-notes.md` companion (e.g.
`{{TOOLKIT_DATA}}/grill/<slug>-spec-critique-notes.md`) to the artifact's
content hash when it finalizes, so any later edit reads `stale`. `stale`,
`unbound` (notes from before binding existed) or `missing`: resume at step
6; once that critique finalizes, continue at step 8 if it changed the plan
or spec in a way existing implemented changes don't satisfy, else at step
9. `no-artifact`: stop and report the recorded plan or spec file is gone —
never pass a missing path to a review, which reads it as inline text. For
a gated item this check runs before the implemented-changes shortcut
below. No gate? An
unset gate can't tell "all steps mechanical" from "paused before
classifying", so redo only step 5's gate classification against that
artifact, then continue at step 6 (which skips itself if the gate stays
unset). Worktree already has implemented, uncommitted changes (e.g. handed
back from an external executor)? Skip straight to step 9 (a gated item
takes the binding check above first). If the `dev_status` tool is
genuinely unavailable (e.g.
the session was started with `--no-extensions`), fall back to
`python3 {{TOOLKIT_SCRIPTS}}/dev_status.py show <slug|N>` for this and every
other step below — in that fallback path only, a numeric id needs a fresh,
non-quiet `render` immediately before each mutating call to read the
current rev for `--if-rev` (CLAUDE.md's Backlog section).""",
        "STEP2_BODY": """\
If the item is already in-progress: STOP immediately — do not proceed to
step 3 or touch any worktree. Report the existing claim details (`claimed_by`
harness, PID, and timestamp from `show`) to the user and ask how to proceed.
Never attempt a manual PID liveness check (e.g. `ps -p <pid>`) to decide
whether to take over — `dev_status start`'s claim-collision refusal is the
authoritative enforcement path, and `--force` (`-f`) is used only on explicit
user instruction.

Otherwise (item is open): call the `dev_status` tool with `action: "start",
slug: "<resolved slug>"` (or the bash fallback named in step 1). On a
main/master checkout, `start` now refuses (worktree guard), and the typed tool
has no `--allow-main` escape hatch — do step 3 first, then run `start` from
inside the fresh worktree. If `start` fails naming this machine's id file, call
`dev_status` with `action: "machine_id", repair: true` and retry; never edit
the id file by hand.""",
        "STEP5_BODY": """\
Load the `spec` skill via `/skill:spec` with the item's context/next_steps
as the task and the item's slug as its topic slug, so it saves
`{{TOOLKIT_DATA}}/grill/<slug>-spec.md` — the path step 1's resume check
looks for. Let it draft and save the spec end-to-end (its steps 1–4) —
including its own internal escalation to `grill-me` if a field's design is
genuinely open; `spec`'s step 3 owns that handoff and the resume-after
entirely, there is nothing to orchestrate here. Decline spec's own step 4
generation offer — step 7 below owns the handoff decision.

Once spec records its artifact path, add it to the item's related_files if
missing (CLAUDE.md's "Plans and deliverables get a path on record"). If
`spec` delegated into `grill-me` along the way, that session's `plan_path`
is already cited from the spec's Context field — don't also record it as a
second, competing artifact.""",
        "STEP6_BODY": """\
If step 5 set a gate (judgment steps present), run the `adversarial-review`
skill (`/skill:adversarial-review`) against the resulting plan or spec file
unconditionally, no ask — critique it before committing to an executor. If
step 5 left the gate unset (all steps mechanical), skip this step; a
critique adds nothing to a rote transformation.""",
        "STEP7_BODY": """\
Decide who implements the plan — ask if it isn't already obvious from the
conversation, in plain conversational text with a stated recommendation
(this repo's `question` extension tool is also available for an
interactive session — either way, state the options, recommend one, then
stop and wait for an actual reply; headless `-p`/JSON modes have no
structured-choice tool at all, so plain text is the only option there):

- **Same session, now.** Trivial/small item → go to step 8 immediately.
- **Fresh Pi session.** Use the `grill` tool's `mark_pending_execution`
  action with `backlogSlug` set to this item's slug (the plan's session,
  with this item's slug — not its own resolved-topic slug) and tell the
  user to start a fresh session and type `/backlog-item <slug|N>`. Pi
  supports a `session_start` extension event (`docs/extensions.md`), but
  this repo doesn't ship an extension hooked to it to auto-surface the
  marked plan, so the typed command IS the resume path — step 1 sees the
  plan in related_files and skips to step 8.
- **Different/cheaper model, or another harness.** Confirm the model
  actually exists first — `pi --list-models <search>` (documented in
  `docs/usage.md`), not a guess at the id. Then use the `delegate` tool
  with `cwd` set to the worktree, a `prompt` along the lines of "Implement
  <plan path> exactly as written — TDD, run the full suite, then STOP
  without committing and report the diff", and the `harness`/`model` you
  settled on. Never hand-compose an `opencode run` / `agy -p` / `pi -p`
  bash command: `delegate` keeps the child's transcript out of this
  session's context and gets the per-harness invocation right, including
  two forms that fail silently by hand (opencode's `-p` is `--password`,
  and a bare `agy -p` swallows the following flag as its prompt). Set
  `autoApprove: true` for opencode or agy — without it opencode makes no
  progress headless. Pi needs no such flag: it has no built-in
  permission-prompt system (`docs/usage.md`'s Design Principles), so tool
  calls execute freely in `-p` mode, gated only by whatever this repo's
  `permission-gate.ts` denies (see `pi/CLAUDE_CODE_PARITY.md`). opencode is
  for personal projects only — never a work-related item. An external
  executor never gets the commit gate. Once it reports back, review — that
  resumes at step 9.""",
        "STEP8_BODY": (
            "TDD in the worktree: a failing test that proves the gap the plan "
            "names, then the minimal implementation."
        ),
        "AUTO_INVOCATION": """\
**Invocation.** `--auto` with a slug/N runs just that item under this mode.
`--auto` alone batch-processes every READY item, in dashboard order; any IN
PROGRESS item is resumed first via the existing step 1–2 logic; BLOCKED
items are skipped by construction (never READY). The queue is fixed at the
start of the run — items added to READY mid-run aren't picked up until a
later invocation. Loop the modified per-item procedure below across the
queue.""",
        "AUTO_STEP5_SPEC": """\
**Step 5 (Spec or plan)** — when loading the `spec` skill
   (`/skill:spec`), state explicitly in the task text that this
   backlog-item run is `--auto`: if spec's own step 3 escalates into
   `grill-me` for a genuinely open design branch, tell it to run that inner
   session as `grill-me --auto` too, rather than stopping for live Q&A.""",
        "AUTO_END_BLOCK": """\
subject to the mandatory digest-offer check below:

**Digest-offer check — mandatory, before the run may be reported
finished.** A digest entry that exists only in this session's context is
a finding that dies with the session: in a swarm worker, ending the turn
to "ask in plain text" is indistinguishable from finishing, so the entry
never reaches the orchestrator's relay and a manual end-of-run audit
becomes the only backstop (the 2026-09-07 full atk run lost two real
findings this way and recovered them only by that audit). Which branch
applies is decided by one environment variable:

- **`PI_SWARM_CAPTURE_FILE` set** — this session is a swarm worker, and
  the plain-text walk cannot work here. Write every queued digest entry
  to that file, verbatim as this shape:

  ```json
  {"offers": [{"kind": "backlog", "id": "<slug>", "summary": "<one line>"}]}
  ```

  `kind` mirrors the CLAUDE.md protocol each entry would otherwise have
  been offered under: `backlog` for a backlog `add`, `pending` for a
  pending-item `add`, `out-of-scope` for a rejected concept; `id` is the
  slug (or concept slug); `summary` is the one-line offer text, verdict included. Write the
  file only when there is at least one entry — an absent file already
  means "nothing to offer" downstream. Do NOT also ask the entries in
  plain text: the orchestrator reads this file when the worker settles
  and owns the single end-of-run ask for the whole run. Before ending,
  re-check every queued entry against the file — refuse to report the
  item finished with a queued-but-unwritten entry still pending.
- **`PI_SWARM_CAPTURE_FILE` unset** (ordinary unattended run) — walk the
  accumulated digest in one pass, asking in plain text for each queued
  item exactly as its originating CLAUDE.md protocol specifies (a backlog
  `add`, a `pending add`, an `out-of-scope add`), stating a recommendation
  first and confirming or declining each in turn.""",
        "SWARM_SECTION": """\
---

## `--swarm[=N]` and `--serial` queue-runner modes

Runs the READY queue through recursive pi workers via herdr, concurrently for
`--swarm=N` or one worker at a time for `--serial`. This generated copy only points at
`pi/prompts/backlog-item.md` (the file `/backlog-item` actually runs in Pi) —
read that file for the full queue-runner procedure.""",
    },
    "pi-prompt": {
        "FRONTMATTER": """\
---
description: "Runs a dev_status.py backlog item end-to-end: resolve, worktree, spec (escalating to grill-me only for a genuinely open design branch), adversarial-review critique, execution handoff, TDD implement, verify, commit/merge/push gates, review+approve. Use when the user says 'work on backlog item 4', 'pick up <slug>', 'let's do the next backlog item', or otherwise names a specific item to work end-to-end. Add --auto for unattended single-item or READY-batch work, --swarm[=N] for a concurrent prefix queue, or --serial for a one-worker prefix queue. Queue modes require HERDR_ENV=1."
argument-hint: "[--auto] [--swarm[=N] | --serial] [--prefix <prefix>] [slug|N]"
---""",
    },
}

# land: steps 10-12 moved out of backlog-item (which now delegates to it).
LAND_PARAMS: dict[str, dict[str, str]] = {
    "claude": {
        "FRONTMATTER": _land_frontmatter("claude"),
        "ARGS": _ARGS["claude"],
        "COMMIT_GATE_BODY": (
            "Show the staged diff with `git diff --cached` (`--stat` plus the files that need review when it runs past ~50 lines; a full diff is re-sent on every later call). Stop — AskUserQuestion for explicit commit "
            "approval. No exceptions for being mid-pipeline, and no exception for "
            "code an external executor wrote (CLAUDE.md)."
        ),
        "LAND_BODY": (
            """\
**Independent-verifier handoff, before merge, workers only.** After the
commit below and before any merge/push: an explicit `--handoff` run always
stops here, token or not — leave the branch unmerged and report the
`FOREMAN-HANDOFF` line; never merge, push, clean up, or run Close.
Otherwise, if the item has `acceptance.independent_verifier` and
`python3 {{TOOLKIT_SCRIPTS}}/dev_status.py verifier-check <slug> --verifier-token-file <path>`
does not succeed for this session's token path
(`DEVSTATUS_VERIFIER_TOKEN_FILE`, or none), stop exactly as `--handoff`
does — leave the branch unmerged. A session holding the verifier token is
the verifier and continues through merge and Close normally.

On approval, commit (conventional format) — this gate is never bundled with
what follows. Personal project (this repo, a personal side project — never
a `work-`-prefixed item or a work repo): offer the follow-on sequence as one
bundled question (CLAUDE.md's Git section) — "merge to main, push, and
clean up the worktree?" — then merge locally, push, `git worktree remove`,
`git branch -d` on that single approval. Work-related or ambiguous: ask
separately for merge and for push — never bundle.

When landing work on an `integration_branch` (declared via `update`): merge
through a temporary worktree via `python3 {{TOOLKIT_SCRIPTS}}/dev_status.py integration-merge <slug> [--push]`
— never by checking the branch out in the live main checkout."""
        ),
        "CLOSE_BODY": (
            """\
`dev_status.py review <slug>` then `approve <slug>` — never a bare
`done` on an in-review item. The lifecycle order is commit → local merge →
review → approve → done: all three refuse with a typed error while the
item's attributable local work is uncommitted or not merged into its
merge target: the repo's local default branch, or instead the item's
declared `integration_branch` when one is set via `update` (e.g.
`release-1` work that lands before main). Merge ancestry is the contract — a
squash/rebase merge clears the check only by deleting the stale local
branch or worktree, after a human confirms the content reached the
merge target; planning-only items with no attributable local work
pass. If `approve` refuses citing an unmet gate,
actually check each criterion from `show <slug>` against the diff — don't
pass it reflexively — then cover every criterion with evidence:
`dev_status.py run <slug> -- <command>` executes and records a command —
in the item's own worktree by default; once that is gone it refuses unless
the main checkout is on the merge target with the work merged, so pass
`--cwd <a checkout of the merge target>` —
and `gate-pass <slug> '{"coverage": {"<N>": "run:<run_id>" or
"manual:<note>"}}'` refuses until each criterion cites a recorded run or a
manual note. Then retry `approve`. Display the full dashboard stdout these
print; don't just narrate a one-line confirmation.\nA tokenless agent — one that does not hold the item's verifier token —\nnever runs `gate-pass` on an `acceptance.independent_verifier` item; the\nverifier does, passing `--verifier-token-file <path>` (never the token\nvalue)."""
        ),
    },
    "copilot": {
        "FRONTMATTER": _land_frontmatter("copilot"),
        "ARGS": _ARGS["copilot"],
        "COMMIT_GATE_BODY": (
            """\
Show the staged diff (read from the worktree, not root) (`--stat` plus the files that need review when it runs past ~50 lines; a full diff is re-sent on every later call). Stop — ask in
plain text for explicit commit approval, stating your recommendation
first. No exceptions for being mid-pipeline, and no exception for code an
external executor wrote (the shared instructions file)."""
        ),
        "LAND_BODY": (
            """\
**Independent-verifier handoff, before merge, workers only.** After the
commit below and before any merge/push: an explicit `--handoff` run always
stops here, token or not — leave the branch unmerged and report the
`FOREMAN-HANDOFF` line; never merge, push, clean up, or run Close.
Otherwise, if the item has `acceptance.independent_verifier` and
`python3 {{TOOLKIT_SCRIPTS}}/dev_status.py verifier-check <slug> --verifier-token-file <path>`
does not succeed for this session's token path
(`DEVSTATUS_VERIFIER_TOKEN_FILE`, or none), stop exactly as `--handoff`
does — leave the branch unmerged. A session holding the verifier token is
the verifier and continues through merge and Close normally.

On approval, commit (conventional format) — this gate is never bundled
with what follows. Personal project (this repo, a personal side project —
never a `work-`-prefixed item or a work repo): offer the follow-on
sequence as one bundled plain-text question (the shared instructions
file's Git section) — "merge to main, push, and clean up the worktree?" —
then merge locally, push, `git worktree remove`, `git branch -d` on that
single approval. Work-related or ambiguous: ask separately for merge and
for push — never bundle. Run merge, push, `git worktree remove`, and `git
branch -d` from the main checkout (`git -C <repo> merge <slug>` etc.), not
from inside the worktree being removed — a branch cannot merge into
itself.

When landing work on an `integration_branch` (declared via `update`): merge
through a temporary worktree via `python3 {{TOOLKIT_SCRIPTS}}/dev_status.py integration-merge <slug> [--push]`
— never by checking the branch out in the live main checkout."""
        ),
        "CLOSE_BODY": (
            """\
`dev_status.py review <slug>` then `approve <slug>` — never a bare
`done` on an in-review item. The lifecycle order is commit → local merge →
review → approve → done: all three refuse with a typed error while the
item's attributable local work is uncommitted or not merged into its
merge target: the repo's local default branch, or instead the item's
declared `integration_branch` when one is set via `update` (e.g.
`release-1` work that lands before main). Merge ancestry is the contract — a
squash/rebase merge clears the check only by deleting the stale local
branch or worktree, after a human confirms the content reached the
merge target; planning-only items with no attributable local work
pass. If `approve` refuses citing an unmet gate,
actually check each criterion from `show <slug>` against the diff — don't
pass it reflexively — then cover every criterion with evidence:
`dev_status.py run <slug> -- <command>` executes and records a command —
in the item's own worktree by default; once that is gone it refuses unless
the main checkout is on the merge target with the work merged, so pass
`--cwd <a checkout of the merge target>` —
and `gate-pass <slug> '{"coverage": {"<N>": "run:<run_id>" or
"manual:<note>"}}'` refuses until each criterion cites a recorded run or a
manual note. Then retry `approve`. Display the full dashboard stdout these
print; don't just narrate a one-line confirmation.\nA tokenless agent — one that does not hold the item's verifier token —\nnever runs `gate-pass` on an `acceptance.independent_verifier` item; the\nverifier does, passing `--verifier-token-file <path>` (never the token\nvalue)."""
        ),
    },
    "opencode": {
        "FRONTMATTER": _land_frontmatter("opencode"),
        "ARGS": _ARGS["opencode"],
        "COMMIT_GATE_BODY": (
            "Show the staged diff with `git diff --cached` (`--stat` plus the files that need review when it runs past ~50 lines; a full diff is re-sent on every later call). Stop — use the `question` tool for explicit "
            "commit approval. No exceptions for being mid-pipeline, and no "
            "exception for code an external executor wrote (the shared "
            "instructions file)."
        ),
        "LAND_BODY": (
            """\
**Independent-verifier handoff, before merge, workers only.** After the
commit below and before any merge/push: an explicit `--handoff` run always
stops here, token or not — leave the branch unmerged and report the
`FOREMAN-HANDOFF` line; never merge, push, clean up, or run Close.
Otherwise, if the item has `acceptance.independent_verifier` and
`python3 {{TOOLKIT_SCRIPTS}}/dev_status.py verifier-check <slug> --verifier-token-file <path>`
does not succeed for this session's token path
(`DEVSTATUS_VERIFIER_TOKEN_FILE`, or none), stop exactly as `--handoff`
does — leave the branch unmerged. A session holding the verifier token is
the verifier and continues through merge and Close normally.

On approval, commit (conventional format) — this gate is never bundled with
what follows. Personal project (this repo, a personal side project — never
a `work-`-prefixed item or a work repo): offer the follow-on sequence as one
bundled question (the shared instructions file's Git section) — "merge to
main, push, and clean up the worktree?" — then merge locally, push, `git
worktree remove`, `git branch -d` on that single approval. Work-related or
ambiguous: ask separately for merge and for push — never bundle.

When landing work on an `integration_branch` (declared via `update`): merge
through a temporary worktree via `python3 {{TOOLKIT_SCRIPTS}}/dev_status.py integration-merge <slug> [--push]`
— never by checking the branch out in the live main checkout."""
        ),
        "CLOSE_BODY": (
            """\
`dev_status.py review <slug>` then `approve <slug>` — never a bare
`done` on an in-review item. The lifecycle order is commit → local merge →
review → approve → done: all three refuse with a typed error while the
item's attributable local work is uncommitted or not merged into its
merge target: the repo's local default branch, or instead the item's
declared `integration_branch` when one is set via `update` (e.g.
`release-1` work that lands before main). Merge ancestry is the contract — a
squash/rebase merge clears the check only by deleting the stale local
branch or worktree, after a human confirms the content reached the
merge target; planning-only items with no attributable local work
pass. If `approve` refuses citing an unmet gate,
actually check each criterion from `show <slug>` against the diff —
don't pass it reflexively — then cover every criterion with evidence:
`dev_status.py run <slug> -- <command>` executes and records a command —
in the item's own worktree by default; once that is gone it refuses unless
the main checkout is on the merge target with the work merged, so pass
`--cwd <a checkout of the merge target>` —
and `gate-pass <slug> '{"coverage": {"<N>": "run:<run_id>" or
"manual:<note>"}}'` refuses until each criterion cites a recorded run or a
manual note. Then retry `approve`. Display the full dashboard stdout these
print; don't just narrate a one-line confirmation.\nA tokenless agent — one that does not hold the item's verifier token —\nnever runs `gate-pass` on an `acceptance.independent_verifier` item; the\nverifier does, passing `--verifier-token-file <path>` (never the token\nvalue)."""
        ),
    },
    "agy": {
        "FRONTMATTER": _land_frontmatter("agy"),
        "ARGS": _ARGS["agy"],
        "COMMIT_GATE_BODY": (
            """\
Show the staged diff with `git diff --cached` (`--stat` plus the files that need review when it runs past ~50 lines; a full diff is re-sent on every later call). Ask for explicit commit approval, then stop and yield
the turn. Do not run `git commit` under any circumstances until the user's
next message contains an explicit yes — stating the question is not the
same as getting an answer. No exceptions for being mid-pipeline, and no
exception for code an external executor wrote (the shared instructions
file)."""
        ),
        "LAND_BODY": (
            """\
**Independent-verifier handoff, before merge, workers only.** After the
commit below and before any merge/push: an explicit `--handoff` run always
stops here, token or not — leave the branch unmerged and report the
`FOREMAN-HANDOFF` line; never merge, push, clean up, or run Close.
Otherwise, if the item has `acceptance.independent_verifier` and
`python3 {{TOOLKIT_SCRIPTS}}/dev_status.py verifier-check <slug> --verifier-token-file <path>`
does not succeed for this session's token path
(`DEVSTATUS_VERIFIER_TOKEN_FILE`, or none), stop exactly as `--handoff`
does — leave the branch unmerged. A session holding the verifier token is
the verifier and continues through merge and Close normally.

On approval, commit (conventional format) — this gate is never bundled with
what follows. Personal project (this repo, a personal side project — never
a `work-`-prefixed item or a work repo): offer the follow-on sequence as one
bundled question (the shared instructions file's Git section) — "merge to
main, push, and clean up the worktree?" — then merge locally, push, `git
worktree remove`, `git branch -d` on that single approval. Work-related or
ambiguous: ask separately for merge and for push — never bundle.

When landing work on an `integration_branch` (declared via `update`): merge
through a temporary worktree via `python3 {{TOOLKIT_SCRIPTS}}/dev_status.py integration-merge <slug> [--push]`
— never by checking the branch out in the live main checkout."""
        ),
        "CLOSE_BODY": (
            """\
`dev_status.py review <slug>` then `approve <slug>` — never a bare
`done` on an in-review item. The lifecycle order is commit → local merge →
review → approve → done: all three refuse with a typed error while the
item's attributable local work is uncommitted or not merged into its
merge target: the repo's local default branch, or instead the item's
declared `integration_branch` when one is set via `update` (e.g.
`release-1` work that lands before main). Merge ancestry is the contract — a
squash/rebase merge clears the check only by deleting the stale local
branch or worktree, after a human confirms the content reached the
merge target; planning-only items with no attributable local work
pass. If `approve` refuses citing an unmet gate,
actually check each criterion from `show <slug>` against the diff — don't
pass it reflexively — then cover every criterion with evidence:
`dev_status.py run <slug> -- <command>` executes and records a command —
in the item's own worktree by default; once that is gone it refuses unless
the main checkout is on the merge target with the work merged, so pass
`--cwd <a checkout of the merge target>` —
and `gate-pass <slug> '{"coverage": {"<N>": "run:<run_id>" or
"manual:<note>"}}'` refuses until each criterion cites a recorded run or a
manual note. Then retry `approve`. Display the full dashboard stdout these
print; don't just narrate a one-line confirmation.\nA tokenless agent — one that does not hold the item's verifier token —\nnever runs `gate-pass` on an `acceptance.independent_verifier` item; the\nverifier does, passing `--verifier-token-file <path>` (never the token\nvalue)."""
        ),
    },
    "codex": {
        "FRONTMATTER": _land_frontmatter("codex"),
        "ARGS": _ARGS["codex"],
        "COMMIT_GATE_BODY": (
            """\
Show the staged diff with `git diff --cached` (`--stat` plus the files that need review when it runs past ~50 lines; a full diff is re-sent on every later call). Ask for explicit commit approval, then stop and yield
the turn. Do not run `git commit` under any circumstances until the user's
next message contains an explicit yes — stating the question is not the
same as getting an answer. No exceptions for being mid-pipeline, and no
exception for code an external executor wrote (the shared instructions
file)."""
        ),
        "LAND_BODY": (
            """\
**Independent-verifier handoff, before merge, workers only.** After the
commit below and before any merge/push: an explicit `--handoff` run always
stops here, token or not — leave the branch unmerged and report the
`FOREMAN-HANDOFF` line; never merge, push, clean up, or run Close.
Otherwise, if the item has `acceptance.independent_verifier` and
`python3 {{TOOLKIT_SCRIPTS}}/dev_status.py verifier-check <slug> --verifier-token-file <path>`
does not succeed for this session's token path
(`DEVSTATUS_VERIFIER_TOKEN_FILE`, or none), stop exactly as `--handoff`
does — leave the branch unmerged. A session holding the verifier token is
the verifier and continues through merge and Close normally.

On approval, commit (conventional format) — this gate is never bundled with
what follows. Personal project (this repo, a personal side project — never
a `work-`-prefixed item or a work repo): offer the follow-on sequence as one
bundled question (the shared instructions file's Git section) — "merge to
main, push, and clean up the worktree?" — then merge locally, push, `git
worktree remove`, `git branch -d` on that single approval. Work-related or
ambiguous: ask separately for merge and for push — never bundle.

When landing work on an `integration_branch` (declared via `update`): merge
through a temporary worktree via `python3 {{TOOLKIT_SCRIPTS}}/dev_status.py integration-merge <slug> [--push]`
— never by checking the branch out in the live main checkout."""
        ),
        "CLOSE_BODY": (
            """\
`dev_status.py review <slug>` then `approve <slug>` — never a bare
`done` on an in-review item. The lifecycle order is commit → local merge →
review → approve → done: all three refuse with a typed error while the
item's attributable local work is uncommitted or not merged into its
merge target: the repo's local default branch, or instead the item's
declared `integration_branch` when one is set via `update` (e.g.
`release-1` work that lands before main). Merge ancestry is the contract — a
squash/rebase merge clears the check only by deleting the stale local
branch or worktree, after a human confirms the content reached the
merge target; planning-only items with no attributable local work
pass. If `approve` refuses citing an unmet gate,
actually check each criterion from `show <slug>` against the diff — don't
pass it reflexively — then cover every criterion with evidence:
`dev_status.py run <slug> -- <command>` executes and records a command —
in the item's own worktree by default; once that is gone it refuses unless
the main checkout is on the merge target with the work merged, so pass
`--cwd <a checkout of the merge target>` —
and `gate-pass <slug> '{"coverage": {"<N>": "run:<run_id>" or
"manual:<note>"}}'` refuses until each criterion cites a recorded run or a
manual note. Then retry `approve`. Display the full dashboard stdout these
print; don't just narrate a one-line confirmation.\nA tokenless agent — one that does not hold the item's verifier token —\nnever runs `gate-pass` on an `acceptance.independent_verifier` item; the\nverifier does, passing `--verifier-token-file <path>` (never the token\nvalue)."""
        ),
    },
    "pi": {
        "FRONTMATTER": _land_frontmatter("pi"),
        "ARGS": _ARGS["pi"],
        "COMMIT_GATE_BODY": """\
Show the staged diff with `git diff --cached` (`--stat` plus the files that need review when it runs past ~50 lines; a full diff is re-sent on every later call). Stop — use the `question` tool for explicit commit
approval, recommended option first (e.g. "Yes, commit (Recommended)" / "No,
don't commit"), per CLAUDE.md's judgment-call convention. No exceptions for
being mid-pipeline, and no exception for code an external executor wrote
(CLAUDE.md). Use `question`, not plain text: its interactive prompt is what
herdr's pi integration reports as agent state `blocked` — asking in plain
text instead ends the turn like normal completion does, leaving this gate
indistinguishable from the agent simply finishing, to anything watching
over herdr's socket API (`--swarm` mode's relay, in particular).

`herdr-blocked-bridge.ts` is what raises that state, not the question tool
itself: it listens to pi's own `ui_prompt_start`/`ui_prompt_end` events, so
every blocking prompt reports `blocked` without each call site having to
remember to emit anything. The consequence worth knowing: a session started
with `-ne`/`--no-extensions` has no bridge and no herdr integration, so
nothing it does will ever report `blocked`.""",
        "LAND_BODY": """\
In a `--handoff` run (the invoking backlog-item was `/backlog-item --auto
<slug> --handoff`), commit exactly as below (conventional format), then stop:
print the single line
`FOREMAN-HANDOFF slug=<slug> branch=<branch> commit=<sha> worktree=<path> untracked=<n>`
whose `<sha>` is the commit you just made and `<n>` the count `shunt-artifacts`
reported in step 1, and do **not** merge, push, or
clean up the worktree — the foreman lands. Never run Close below in a handoff
run.

**Independent-verifier handoff, before merge, workers only.** Token or not,
a `--handoff` run always stops above. Otherwise, if the item has
`acceptance.independent_verifier` and
`python3 {{TOOLKIT_SCRIPTS}}/dev_status.py verifier-check <slug> --verifier-token-file <path>`
does not succeed for this session's token path
(`DEVSTATUS_VERIFIER_TOKEN_FILE`, or none), stop exactly as `--handoff` does —
leave the branch unmerged and report a handoff record including a
`contract-touch` result for the commit. A session holding the verifier
token is the verifier and continues through merge and Close normally.

On approval, commit (conventional format) — this gate is never bundled with
what follows. Personal project (this repo, a personal side project — never
a `work-`-prefixed item or a work repo): offer the follow-on sequence as one
bundled question via the `question` tool (CLAUDE.md's Git section) — "merge
to main, push, and clean up the worktree?" — then merge locally, push,
`git worktree remove`, `git branch -d` on that single approval. Work-related
or ambiguous: ask separately for merge and for push via the `question`
tool — never bundle. Same reason as step 1: `question`, not plain text, so
this gate registers as `blocked`, not indistinguishable from done.

When landing work on an `integration_branch` (declared via `update`): merge
through a temporary worktree via `python3 {{TOOLKIT_SCRIPTS}}/dev_status.py integration-merge <slug> [--push]`
(or `git worktree add --detach <tmp> <branch>; git merge <slug>; git update-ref refs/heads/<branch> HEAD; git push origin <branch>; git worktree remove <tmp>`)
— never by checking the branch out in the live main checkout. Then remove the
worktree and branch as normal.""",
        "CLOSE_BODY": """\
Call the tool with `action: "review", slug: "<slug>"`, then
`action: "approve", slug: "<slug>"` — never a bare `done` on an
in-review item. The lifecycle order is commit → local merge → review →
approve → done: `review`, `approve` and `done` all refuse with a typed
error while the item's attributable local work is uncommitted or not yet
merged into its merge target: the repo's local default branch, or instead
the item's declared `integration_branch` when one is set via `update`
(e.g. `release-1` work that lands before main). Merge ancestry is the
contract — a squash/rebase merge clears the check only by deleting the
stale local branch or worktree, after a human confirms the content
actually reached the merge target; planning-only items with no
attributable local work pass. If `approve` refuses citing an unmet gate,
actually check
each criterion from `show`'s record against the diff — don't pass it
reflexively — then cover every criterion with evidence (`action: "run"`
executes and records a command, in the item's own worktree by default —
once that is gone it refuses unless the main checkout is on the merge target
with the work merged, so pass `cwd` pointing at a checkout of it; `action:
"gate_pass"` takes a `patch`
`{"coverage": {"<N>": "run:<run_id>" or "manual:<note>"}}` and refuses
until each criterion cites a recorded run or a manual note) and retry
`approve`. Display the full dashboard text these return; don't just
narrate a one-line confirmation.

A tokenless agent — one that does not hold the item's verifier token —
never runs `gate_pass` on an `acceptance.independent_verifier` item; the
verifier does, passing `verifier_token_file` (a path, never the token
value).

If the `dev_status` tool is genuinely unavailable at any of the steps
above, fall back to the equivalent bash `dev_status.py` command named in
this repo's other harness prompts (`show`/`start`/`gate-set`/`review`/
`approve`/`gate-pass <slug|N> [--if-rev <N>]`) — in that fallback path
only, a numeric id needs a fresh, non-quiet `render` immediately before
each mutating call to read the current rev for `--if-rev` (CLAUDE.md's
Backlog section).""",
    },
}
_SHUNT_HOW = {
    "claude": _DELEGATE_HOW["claude"].format(skill="shunt-artifacts"),
    "copilot": _DELEGATE_HOW["copilot"].format(skill="shunt-artifacts"),
    "opencode": _DELEGATE_HOW["opencode"].format(skill="shunt-artifacts"),
    "agy": "the shunt-artifacts skill (follow it, then return here)",
    "codex": "the shunt-artifacts skill (follow it, then return here)",
    "pi": "`/skill:shunt-artifacts`",
}
for _harness, _how in _SHUNT_HOW.items():
    LAND_PARAMS[_harness]["SHUNT_HOW"] = _how

LAND_PARAMS["pi-prompt"] = {
    **LAND_PARAMS["pi"],
    "FRONTMATTER": _land_frontmatter("pi-prompt"),
    "ARGS": _ARGS["pi-prompt"],
}

# The real harness behind each synthetic one (see gen_skills.SYNTHETIC_HARNESSES).
_BASE_HARNESS = {"pi-prompt": "pi", "opencode-skill": "opencode"}

REVIEW_DIFF_PARAMS: dict[str, dict[str, str]] = {
    harness: {
        "FRONTMATTER": _frontmatter(
            harness,
            "review-diff",
            _REVIEW_DIFF_PI_DESCRIPTION
            if harness in ("pi", "pi-prompt")
            else _REVIEW_DIFF_DESCRIPTION,
        ),
        "ARGS": _ARGS[harness],
        # Never let the harness that wrote the change review it.
        "EXCLUDE_SELF": (
            ""
            if harness == "claude"
            else f" --exclude-backend {_BASE_HARNESS.get(harness, harness)}"
        ),
    }
    for harness in _ARGS
}

MAKE_SKILL_PARAMS: dict[str, dict[str, str]] = {
    "claude": {
        "FRONTMATTER": """\
---
name: make-skill
description: "Author or revise a Claude Code skill (slash command) using a trigger/structure/steering/pruning rubric. Use when the user wants to create a new skill, improve or simplify an existing one, or complains a skill isn't triggering or isn't being followed."
---""",
        "TRIGGER_SECTION": """\
Ask (or infer and confirm): model-invoked, user-invoked, or both?

- **Model-invoked** costs context in every session and can silently not fire; it buys hands-off convenience. **User-invoked** is reliable and cheap but the user must remember it exists.
- The frontmatter `description` IS the model-invoke surface. Write it as: what the skill does + "use when" + the literal phrases the user actually says (steal them from real transcripts), one per distinct case: synonyms for the same case cost context and add no reach. For user-invoked-only skills, keep the description one terse line.""",
        "STRUCTURE_REF_NOTE": (
            "- Supporting material (schemas, long examples, lookup tables) does "
            "NOT go in the body. Put it in "
            f"{edit_root('claude/commands/ref/<skill>-<topic>.md')} and point to it "
            'from the step that needs it: "Read `~/.claude/commands/ref/...` '
            'when X." Reference files need their own symlink lines (step 5).'
        ),
        "STEERING_WIDGET_NOTE": "",
        "VERIFY_PROBE": f"""\
Probe with headless runs: `claude -p '<a real trigger phrase>'` for model-invoke, `claude -p '/<name> <args>'` for behavior. Pass `--add-dir {probe_add_dir()}` when the probe must read a skill file — the headless sandbox won't follow the `~/.claude/commands` symlinks otherwise. A trigger probe on a skill whose frontmatter declares `allowed-tools` (guidance-audit, grill-me, adversarial-review, spec, standup and to-tickets today) also needs the Skill tool granted: pass `--allowedTools Skill` — the grant only permits the call, so read the load off the Skill result, never off a plausible answer. A refused load comes back as `Execute skill: <name>` with no body; a real one comes back as `Launching skill: <name>` followed by the skill body. Plain `-p` output hides that result: `--output-format stream-json --verbose` shows it. A typed `/<name>` probe needs no grant. Check the output (and reasoning, if visible) repeats your leading words back and that the skill's own steps ran. If the agent skips a step, that step needs splitting or stronger steering — not more prose.""",
        "PLUMBING_STEPS": f"""\
1. File lives at {edit_root("claude/commands/<name>.md")}.
2. Add a `[[link]]` entry (`src = "claude/commands/<name>.md"`, `dest = "~/.claude/commands/<name>.md"`, `harness = "claude"`) in `links.toml` next to the existing ones (same for any ref files).
3. Create the live symlink now: {symlink_cmd("claude/commands/<name>.md", "~/.claude/commands/<name>.md")}.
4. Conventional commit, scope `claude`: `feat` for a new skill, `refactor`/`docs` for revisions.""",
    },
    "copilot": {
        "FRONTMATTER": """\
---
name: make-skill
description: "Author or revise a Copilot CLI skill using a trigger/structure/steering/pruning rubric. Use when the user wants to create a new skill, improve or simplify an existing one, or complains a skill isn't triggering or isn't being followed."
allowed-tools: shell
---""",
        "TRIGGER_SECTION": """\
Copilot supports both model-decision activation (based on your prompt and
the skill's description) and explicit user-typed invocation — put the skill
name in the prompt preceded by a slash, e.g. `/dashboard`
(`copilot/CLAUDE_CODE_PARITY.md` §1/§3, confirmed live). Ask (or infer and
confirm) whether this skill needs strong trigger phrasing for the
model-decision path, a terse one-liner for a user-invoked-only skill, or
both — the same trade-off Claude Code's model-invoked/user-invoked split
names. The frontmatter `description` IS the model-invoke surface either
way: write it as what the skill does + "use when" + the literal phrases the
user actually says (steal them from real transcripts), one per distinct case: synonyms for the same case cost context and add no reach. A vague description
means the skill silently never fires on the model-decision path; that
failure mode is invisible until you go looking for it, so err toward
over-specifying trigger phrases.""",
        "STRUCTURE_REF_NOTE": (
            "- Supporting material (schemas, long examples, lookup tables) does "
            "NOT go in the body. Put it in "
            f"{edit_root('copilot/skills/<skill>/ref/<topic>.md')} and point to it "
            "from the step that needs it. Reference files need their own symlink "
            "lines (step 5)."
        ),
        "STEERING_WIDGET_NOTE": (
            "- Copilot has no `AskUserQuestion`-style structured prompt "
            "(`copilot/CLAUDE_CODE_PARITY.md` §1: confirmed absent from `-p` "
            "invocations). Any step that needs a multi-choice decision from the "
            "user must be written as plain conversational text: state the "
            "question, give a recommendation, wait for a plain-text reply. Don't "
            "design a skill step around a UI widget Copilot doesn't have in this "
            "invocation mode."
        ),
        "VERIFY_PROBE": """\
Probe with `copilot -p '<a real trigger phrase>' --allow-all-tools`
(confirmed non-interactive print-mode flags, `copilot/CLAUDE_CODE_PARITY.md`
§1) for model-invoke, `copilot -p '/<name> <args>' --allow-all-tools` for a
direct user-typed invocation. Check the output (and reasoning, if visible)
repeats your leading words back. If the agent skips a step, that step needs
splitting or stronger steering — not more prose.""",
        "PLUMBING_STEPS": f"""\
1. File lives at {edit_root("copilot/skills/<name>/SKILL.md")} (same for any ref files, under {edit_root("copilot/skills/<name>/ref/")}).
2. Add a `[[link]]` entry (`src = "copilot/skills/<name>/SKILL.md"`, `dest = "~/.copilot/skills/<name>/SKILL.md"`, `harness = "copilot"`) in `links.toml` next to the existing ones (same for any ref files).
3. Create the live symlink now: {symlink_cmd("copilot/skills/<name>/SKILL.md", "~/.copilot/skills/<name>/SKILL.md")}.
4. Conventional commit, scope `copilot`: `feat` for a new skill, `refactor`/`docs` for revisions.""",
    },
    "opencode": {
        "FRONTMATTER": """\
---
description: "Author or revise an opencode skill (SKILL.md) using a trigger/structure/steering/pruning rubric. Use when the user wants to create a new skill, improve or simplify an existing one, or complains a skill isn't triggering or isn't being followed."
---""",
        "TRIGGER_SECTION": """\
Ask (or infer and confirm): model-invoked, user-invoked, or both?

- **Model-invoked** costs context in every session and can silently not fire; it buys hands-off convenience. **User-invoked** is reliable and cheap but the user must remember it exists.
- The frontmatter `description` IS the model-invoke surface. Write it as: what the skill does + "use when" + the literal phrases the user actually says (steal them from real transcripts), one per distinct case: synonyms for the same case cost context and add no reach. For user-invoked-only skills, keep the description one terse line.""",
        "STRUCTURE_REF_NOTE": (
            "- Supporting material (schemas, long examples, lookup tables) does "
            "NOT go in the body. Put it in "
            "`~/.config/opencode/skills/ref/<skill>-<topic>.md` and point to it "
            'from the step that needs it: "Read `~/.config/opencode/skills/ref/...` '
            'when X."'
        ),
        "STEERING_WIDGET_NOTE": "",
        "VERIFY_PROBE": """\
Probe with headless runs: `opencode -p '<a real trigger phrase>'` for model-invoke, `opencode -p '/<name> <args>'` for behavior. Check the output (and reasoning, if visible) repeats your leading words back. If the agent skips a step, that step needs splitting or stronger steering — not more prose.""",
        "PLUMBING_STEPS": f"""\
1. Create the repo file at {edit_root("opencode/skills/<name>/SKILL.md")} with frontmatter (`name`, `description`) and the skill body.
2. Add a `[[link]]` entry (`src = "opencode/skills/<name>/SKILL.md"`, `dest = "~/.config/opencode/skills/<name>/SKILL.md"`, `harness = "opencode"`) in `links.toml` next to the existing ones.
3. Create the live symlink now: {symlink_cmd("opencode/skills/<name>/SKILL.md", "~/.config/opencode/skills/<name>/SKILL.md")}.
   Discovery is automatic — opencode picks up any `SKILL.md` under `~/.config/opencode/skills/` with no enabling config — but a skill dropped straight into the live path without steps 1–2 won't reproduce on other machines. The repo file + `links.toml` entry is what makes it reproducible; discovery alone is not reproducibility.
4. Conventional commit, scope `skills`: `feat` for a new skill, `refactor`/`docs` for revisions.""",
    },
    "agy": {
        "FRONTMATTER": """\
---
name: make-skill
description: "Author or revise an agy (Antigravity CLI) skill using a trigger/structure/steering/pruning rubric. Use when the user wants to create a new skill, improve or simplify an existing one, or complains a skill isn't triggering or isn't being followed."
---""",
        "TRIGGER_SECTION": """\
agy skills use progressive disclosure: only `name` + `description` are ever
injected into context; the full body loads only once "the model (or the
user) explicitly decides to activate it" (agy's own customization docs). As
of agy 1.1.12, typed `/<skill-name>` prompts also expand and run a skill
directly (`agy/CLAUDE_CODE_PARITY.md` §3, confirmed live) — model-decision
activation still works too, so the frontmatter `description` remains the
model-invoke trigger surface either way. Write it as: what the skill does +
"use when" + the literal phrases the user actually says (steal them from
real transcripts), one per distinct case: synonyms for the same case cost context and add no reach.""",
        "STRUCTURE_REF_NOTE": (
            "- Supporting material (schemas, long examples, lookup tables) does "
            "NOT go in the body. agy's own docs specify a `references/` "
            "subdirectory for this (not `ref/` — matches agy's documented "
            "skill-folder convention, distinct from this repo's "
            "`claude`/`copilot` naming). Put it in "
            f"{edit_root('agy/skills/<skill>/references/<topic>.md')} and point to "
            "it from the step that needs it. Reference files need their own "
            "symlink lines (step 5)."
        ),
        "STEERING_WIDGET_NOTE": (
            "- agy has no `AskUserQuestion`-style structured prompt "
            "(`agy/CLAUDE_CODE_PARITY.md` §3: confirmed absent from `--help`, "
            "docs, and probes). Any step that needs a multi-choice decision "
            "from the user must be written as plain conversational text: state "
            "the question, give a recommendation, wait for a plain-text reply. "
            "Don't design a skill step around a UI widget agy doesn't have."
        ),
        "VERIFY_PROBE": (
            "Probe with `agy -p '<a real trigger phrase>'` (confirmed "
            "non-interactive print-mode flag). Check the output (and reasoning, "
            "if visible) repeats your leading words back. If the agent skips a "
            "step, that step needs splitting or stronger steering — not more "
            "prose."
        ),
        "PLUMBING_STEPS": f"""\
1. File lives at {edit_root("agy/skills/<name>/SKILL.md")} (same for any reference files, under {edit_root("agy/skills/<name>/references/")}).
2. Add a `[[link]]` entry (`src = "agy/skills/<name>/SKILL.md"`, `dest = "~/.gemini/antigravity-cli/skills/<name>/SKILL.md"`, `harness = "agy"`) in `links.toml` next to the existing ones (same for any reference files).
3. Create the live symlink now: {symlink_cmd("agy/skills/<name>/SKILL.md", "~/.gemini/antigravity-cli/skills/<name>/SKILL.md")}.
4. Conventional commit, scope `agy`: `feat` for a new skill, `refactor`/`docs` for revisions.""",
    },
    "codex": {
        "FRONTMATTER": """\
---
name: make-skill
description: "Author or revise a Codex CLI skill using a trigger/structure/steering/pruning rubric. Use when the user wants to create a new skill, improve or simplify an existing one, or complains a skill isn't triggering or isn't being followed."
---""",
        "TRIGGER_SECTION": """\
Codex skills use progressive disclosure: only `name` + `description` are
injected into context up front; the full SKILL.md body loads only once the
skill is selected, and references/scripts only when actually needed (Codex's
own build-skills docs). Skills can be invoked explicitly (`$skill-name`, or
`/skills`) and Codex also activates them implicitly when the task matches the
`description` — so the frontmatter `description` is the trigger surface both
ways. Write it as: what the skill does + "use when" + the literal phrases
the user actually says (steal them from real transcripts), one per distinct case: synonyms for the same case cost context and add no reach. Keep it concise
and discriminating: Codex caps the initial skill list at 2% of the context
window (8,000 characters when unknown) and shortens or omits verbose
descriptions first.""",
        "STRUCTURE_REF_NOTE": """\
- Supporting material (schemas, long examples, lookup tables) does NOT go in the body. Codex's own docs specify a `references/` subdirectory for this (not `ref/` — matches Codex's documented skill-folder convention, distinct from this repo's `claude`/`copilot` naming). Put it in the repo's `codex/skills/<skill>/references/<topic>.md` and point to it from the step that needs it. `install.py`'s `sync_codex_skills()` only copies each skill's `SKILL.md` today — extend it to also copy a `references/` tree before relying on one (step 5).""",
        "STEERING_WIDGET_NOTE": """\
- Codex has no `AskUserQuestion`-style structured prompt (verified against Codex CLI 0.153.4's docs and `--help` surface). Any step that needs a multi-choice decision from the user must be written as plain conversational text: state the question, give a recommendation, wait for a plain-text reply. Don't design a skill step around a UI widget Codex doesn't have.""",
        "VERIFY_PROBE": """\
Probe with `codex exec '<a real trigger phrase>'` (verified non-interactive mode: `codex exec [OPTIONS] [PROMPT]`). Check the output (and reasoning, if visible) repeats your leading words back. If the agent skips a step, that step needs splitting or stronger steering — not more prose.""",
        "PLUMBING_STEPS": """\
1. File lives at the repo's `codex/skills/<name>/SKILL.md` (same for any reference files, under the repo's `codex/skills/<name>/references/` — but see the note above, `sync_codex_skills()` doesn't copy those yet).
2. Nothing to add to `links.toml`: unlike every other harness here, Codex's skills are NOT `[[link]]` symlink rows. Codex's skill scanner does not follow symlinks for USER-scope discovery — verified live via `codex debug prompt-input`'s skill-roots table and by swapping a symlink for a real file at the identical path (2026-09-08, atk-codex-skill-copy-fix). A new skill directory under `codex/skills/` is picked up automatically by `install.py`'s `sync_codex_skills()`, which globs that directory — no per-skill registration needed there either.
3. Apply it now: run `python3 install.py --harness=codex` (from this repo's root) to copy the new `~/.codex/skills/<name>/SKILL.md` into place immediately, rather than waiting for the next full install.
4. Conventional commit, scope `codex`: `feat` for a new skill, `refactor`/`docs` for revisions.""",
    },
    "pi": {
        "FRONTMATTER": """\
---
name: make-skill
description: "Author or revise a skill Pi can use, using a trigger/structure/steering/pruning rubric. Use when the user wants to create a new skill, improve or simplify an existing one, or complains a skill isn't triggering or isn't being followed."
---""",
        "TRIGGER_SECTION": """\
Ask (or infer and confirm): model-invoked, user-invoked, or both?

- **Model-invoked** costs context in every session and can silently not fire; it buys hands-off convenience. **User-invoked** is reliable and cheap but the user must remember it exists.
- The frontmatter `description` IS the model-invoke surface. Write it as: what the skill does + "use when" + the literal phrases the user actually says (steal them from real transcripts), one per distinct case: synonyms for the same case cost context and add no reach. For user-invoked-only skills, keep the description one terse line.""",
        "STRUCTURE_REF_NOTE": (
            "- Supporting material (schemas, long examples, lookup tables) does "
            "NOT go in the body. Pi implements the Agent Skills standard, whose "
            "documented subdirectory for this is `references/` (not `ref/` — "
            "this repo's claude/copilot convention). Put it in "
            f"{edit_root('pi/skills/<skill>/references/<topic>.md')} and point to "
            "it from the step that needs it. Reference files need their own "
            "symlink lines (step 5)."
        ),
        "STEERING_WIDGET_NOTE": (
            "- Any step that needs a multi-choice decision from the user "
            "should phrase it as a plain conversational question: state the "
            "question, give a recommendation, wait for a plain-text reply. "
            "These skills are also read by agy, which at present exposes no "
            "structured-choice widget, so a multi-choice ask must not depend "
            "on a widget only Pi has — this repo's `question-tool.ts` "
            "extension is Pi-only; plain text is the portable form."
        ),
        "VERIFY_PROBE": """\
Probe with `pi -p '<a real trigger phrase>'` for model-invoke, or
`pi -p '/skill:<name> <args>'` for a direct user-typed invocation (Pi
registers every discovered skill as a `/skill:<name>` command —
`docs/skills.md`'s "Skill Commands"). Check the output (and reasoning, if
visible) repeats your leading words back. If the agent skips a step, that
step needs splitting or stronger steering — not more prose.""",
        "PLUMBING_STEPS": f"""\
1. File lives at {edit_root("pi/skills/<name>/SKILL.md")} (same for any reference files, under {edit_root("pi/skills/<name>/references/")}). `pi/skills` is already wired into `links.toml` as one `dir = true` row, symlinked straight to `~/.pi/agent/skills/` — a new file under it needs no new `links.toml` row of its own, just the file.
2. If this skill should also be shared with agy (a skill agy itself should offer, not just Pi), separately author it at `agy/skills/<name>/SKILL.md` too and follow agy's own plumbing steps — the two are independent files, not a shared one.
3. Conventional commit, scope `pi` (or `agy`, if authored there instead): `feat` for a new skill, `refactor`/`docs` for revisions.""",
    },
    "pi-prompt": {
        "FRONTMATTER": """\
---
description: "Author or revise a skill Pi can use, using a trigger/structure/steering/pruning rubric. Use when the user wants to create a new skill, improve or simplify an existing one, or complains a skill isn't triggering or isn't being followed."
---""",
        "TRIGGER_SECTION": """\
Ask (or infer and confirm): model-invoked, user-invoked, or both?

- **Model-invoked** costs context in every session and can silently not fire; it buys hands-off convenience. **User-invoked** is reliable and cheap but the user must remember it exists.
- The frontmatter `description` IS the model-invoke surface. Write it as: what the skill does + "use when" + the literal phrases the user actually says (steal them from real transcripts), one per distinct case: synonyms for the same case cost context and add no reach. For user-invoked-only skills, keep the description one terse line.""",
        "STRUCTURE_REF_NOTE": (
            "- Supporting material (schemas, long examples, lookup tables) does "
            "NOT go in the body. Pi implements the Agent Skills standard, whose "
            "documented subdirectory for this is `references/` (not `ref/` — "
            "this repo's claude/copilot convention). Put it in "
            f"{edit_root('pi/skills/<skill>/references/<topic>.md')} and point to "
            "it from the step that needs it. Reference files need their own "
            "symlink lines (step 5)."
        ),
        "STEERING_WIDGET_NOTE": (
            "- Any step that needs a multi-choice decision from the user "
            "should phrase it as a plain conversational question: state the "
            "question, give a recommendation, wait for a plain-text reply. "
            "These skills are also read by agy, which at present exposes no "
            "structured-choice widget, so a multi-choice ask must not depend "
            "on a widget only Pi has — this repo's `question-tool.ts` "
            "extension is Pi-only; plain text is the portable form."
        ),
        "VERIFY_PROBE": """\
Probe with `pi -p '<a real trigger phrase>'` for model-invoke, or
`pi -p '/skill:<name> <args>'` for a direct user-typed invocation (Pi
registers every discovered skill as a `/skill:<name>` command —
`docs/skills.md`'s "Skill Commands"). Check the output (and reasoning, if
visible) repeats your leading words back. If the agent skips a step, that
step needs splitting or stronger steering — not more prose.""",
        "PLUMBING_STEPS": f"""\
1. File lives at {edit_root("pi/skills/<name>/SKILL.md")} (same for any reference files, under {edit_root("pi/skills/<name>/references/")}). `pi/skills` is already wired into `links.toml` as one `dir = true` row, symlinked straight to `~/.pi/agent/skills/` — a new file under it needs no new `links.toml` row of its own, just the file.
2. If this skill should also be shared with agy (a skill agy itself should offer, not just Pi), separately author it at `agy/skills/<name>/SKILL.md` too and follow agy's own plumbing steps — the two are independent files, not a shared one.
3. Conventional commit, scope `pi` (or `agy`, if authored there instead): `feat` for a new skill, `refactor`/`docs` for revisions.""",
    },
}

SPEC_PARAMS: dict[str, dict[str, str]] = {
    "claude": {
        "FRONTMATTER": """\
---
name: spec
description: "Turn a vague coding task into a structured specification (objective, context, inputs, output format, constraints, evaluation criteria, edge cases, verification steps) before generation begins. Use when the user wants to formalize a task, write a spec, or invokes /spec."
argument-hint: [task description]
allowed-tools: [Read, Glob, Grep, Write, AskUserQuestion, "Bash(python3 {{TOOLKIT_SCRIPTS}}/adversarial_review.py:*)"]
---""",
        "OPENING_LINE": (
            "If $ARGUMENTS is empty, use the task under discussion in the "
            "conversation; if neither exists, ask what to spec."
        ),
        "ARGS_TOKEN": "$ARGUMENTS",
        "STEP2_BODY": (
            "For each field you can't confidently fill, ask one at a time, "
            "applying CLAUDE.md's recommendation-first convention. Skip fields "
            "already unambiguous from context — a trivial task doesn't need "
            "all eight interrogated."
        ),
        "STEP3_ESCALATION": (
            "A missing fact gets asked directly (step 2). A genuinely open "
            "branch — multiple viable designs, unclear tradeoffs, a decision "
            "that cascades into others — gets handed to `grill-me` (Skill "
            "tool): invoke it for that specific decision, with the blocked "
            "field's question as topic. Let it own its full protocol — Q&A, "
            "`--verify`, executor-readiness — don't hand-roll `grill.py` calls "
            "here. Decline grill-me's own clear-and-go offer — drafting isn't "
            "done yet, so grill-me resolving the branch doesn't get to be the "
            "last word."
        ),
        "BACKLOG_ITEM_REF": "`/backlog-item`",
        "STEP4_ASK": (
            'ask, via AskUserQuestion: "Start generation against this spec '
            'now?" — `Yes (recommended)` / `No, stop here`.'
        ),
        "STEP6_AUDIT_OFFER": (
            "Once verification passes (or is stopped-and-reported), ask via "
            'AskUserQuestion: "Run an audit pass for specification gaming?" — '
            "`Yes (recommended unless this is trivial)` / `No, done`. A yes "
            "reuses `/adversarial-review`'s adversarial critique loop against the "
            "result and the spec's Objective — does it satisfy the letter "
            "while missing the intent? — rather than self-grading."
        ),
    },
    "opencode": {
        "FRONTMATTER": """\
---
description: "Turn a vague coding task into a structured specification (objective, context, inputs, output format, constraints, evaluation criteria, edge cases, verification steps) before generation begins. Use when the user wants to formalize a task, write a spec, or invokes /spec."
---""",
        "OPENING_LINE": (
            "If $ARGUMENTS is empty, use the task under discussion in the "
            "conversation; if neither exists, ask what to spec."
        ),
        "ARGS_TOKEN": "$ARGUMENTS",
        "STEP2_BODY": (
            "For each field you can't confidently fill, ask one at a time. "
            "When the plausible answers are enumerable (2–4 real options), "
            "use the `question` tool with your recommendation as the first "
            'option, labeled "(Recommended)". When the question is genuinely '
            "open-ended, state it directly, give your recommended answer with "
            "brief reasoning, and wait for the response. Skip fields already "
            "unambiguous from context — a trivial task doesn't need all eight "
            "interrogated."
        ),
        "STEP3_ESCALATION": (
            "A missing fact gets asked directly (step 2). A genuinely open "
            "branch — multiple viable designs, unclear tradeoffs, a decision "
            "that cascades into others — gets handed to `grill-me`: load it "
            '(`skill({ name: "grill-me" })`) for that specific decision, with '
            "the blocked field's question as topic. Let it own its full "
            "protocol — Q&A, `--verify`, executor-readiness — don't hand-roll "
            "`grill.py` calls here. Decline grill-me's own clear-and-go offer "
            "— drafting isn't done yet, so grill-me resolving the branch "
            "doesn't get to be the last word."
        ),
        "BACKLOG_ITEM_REF": "`backlog-item`",
        "STEP4_ASK": (
            'ask, via the `question` tool: "Start generation against this '
            'spec now?" — `Yes (recommended)` / `No, stop here`.'
        ),
        "STEP6_AUDIT_OFFER": (
            "Once verification passes (or is stopped-and-reported), ask via "
            'the `question` tool: "Run an audit pass for specification '
            'gaming?" — `Yes (recommended unless this is trivial)` / `No, '
            "done`. A yes checks whether the result satisfies the letter "
            "while missing the Objective, via adversarial critique — prefer "
            "the native path since you're already running inside opencode: "
            "spawn the `adversary` agent (Task tool, no subprocess) with the "
            "spec's Objective, the result, and a prompt that argues the "
            "result games the spec rather than satisfies it. Fall back to "
            "`/adversarial-review`'s `adversarial_review.py review` loop only if "
            "`adversary` is erroring or unavailable."
        ),
    },
    "pi": {
        "FRONTMATTER": """\
---
name: spec
description: "Turn a vague coding task into a structured specification (objective, context, inputs, output format, constraints, evaluation criteria, edge cases, verification steps) before generation begins. Use when the user wants to formalize a task, write a spec, or invokes /spec."
---""",
        "OPENING_LINE": (
            "If the user didn't name a specific task (and isn't asking to "
            "formalize something already under discussion), ask what to spec "
            "before proceeding. Otherwise spec the named task, or the task "
            "under discussion in the conversation."
        ),
        "ARGS_TOKEN": "the named task",
        "STEP2_BODY": (
            "For each field you can't confidently fill, ask one at a time. "
            "Use the `question` tool for an enumerable choice (2–4 real "
            "options), your recommendation as the first option labeled "
            '"(Recommended)" — it is a hard error (not a silent fallback) in '
            "headless `-p`/JSON modes, since there's no UI to prompt through "
            "there; state it in plain text with your recommendation instead "
            "when running headless. When the question is genuinely "
            "open-ended, state it directly, give your recommended answer with "
            "brief reasoning, and wait for the response. Skip fields already "
            "unambiguous from context — a trivial task doesn't need all eight "
            "interrogated."
        ),
        "STEP3_ESCALATION": (
            "A missing fact gets asked directly (step 2). A genuinely open "
            "branch — multiple viable designs, unclear tradeoffs, a decision "
            "that cascades into others — gets handed to `grill-me`: load it "
            "via `/skill:grill-me` (Pi registers every discovered skill as a "
            "`/skill:<name>` command, confirmed in `docs/skills.md`; the "
            "agent can also load it on its own once the topic matches the "
            "skill's description in the `<available_skills>` block, per the "
            'same doc\'s "How Skills Work") for that specific decision, with '
            "the blocked field's question as topic. Let it own its full "
            "protocol — Q&A, `--verify`, executor-readiness — don't hand-roll "
            "`grill.py` calls here. Decline grill-me's own clear-and-go offer "
            "— drafting isn't done yet, so grill-me resolving the branch "
            "doesn't get to be the last word."
        ),
        "BACKLOG_ITEM_REF": "`backlog-item`",
        "STEP4_ASK": (
            'ask, in plain text with a recommendation: "Start generation '
            'against this spec now?" — recommend yes.'
        ),
        "STEP6_AUDIT_OFFER": (
            "Once verification passes (or is stopped-and-reported), ask in "
            'plain text with a recommendation: "Run an audit pass for '
            'specification gaming?" — recommend yes unless this is trivial. '
            "A yes reuses `/adversarial-review`'s `adversarial_review.py review` loop "
            "against the spec's Objective and the result — does it satisfy "
            "the letter while missing the intent? Pi's own design principles "
            "rule out built-in sub-agents (`docs/usage.md`'s \"Design "
            'Principles": "it intentionally does not include built-in MCP, '
            "sub-agents, permission popups, plan mode, to-dos, or background "
            'bash"), so there is no native path to spawn an adversarial '
            "critique agent of its own the way opencode's `adversary` agent "
            "does — this always goes through the shared `adversarial_review.py` "
            "critique loop instead."
        ),
    },
    "pi-prompt": {
        "FRONTMATTER": """\
---
description: "Turn a vague coding task into a structured specification (objective, context, inputs, output format, constraints, evaluation criteria, edge cases, verification steps) before generation begins. Use when the user wants to formalize a task, write a spec, or invokes /spec."
argument-hint: [task description]
---""",
    },
    "copilot": {
        "FRONTMATTER": """\
---
name: spec
description: "Turn a vague coding task into a structured specification (objective, context, inputs, output format, constraints, evaluation criteria, edge cases, verification steps) before generation begins. Use when the user wants to formalize a task, write a spec, or invokes /spec."
allowed-tools: shell
---""",
        "OPENING_LINE": (
            "If the user didn't name a specific task (and isn't asking to "
            "formalize something already under discussion), ask what to spec "
            "before proceeding. Otherwise spec the named task, or the task "
            "under discussion in the conversation."
        ),
        "ARGS_TOKEN": "the named task",
        "STEP2_BODY": (
            "For each field you can't confidently fill, ask one at a time, "
            "applying the shared instructions file's convention for asking the "
            "user to choose. Skip fields already unambiguous from context — "
            "a trivial task doesn't need all eight interrogated."
        ),
        "STEP3_ESCALATION": (
            "A missing fact gets asked directly (step 2). A genuinely open "
            "branch — multiple viable designs, unclear tradeoffs, a decision "
            "that cascades into others — gets handed to `grill-me`: use it for "
            "that specific decision, with the blocked field's question as topic. "
            "Let it own its full protocol — Q&A, `--verify`, executor-readiness. "
            "Decline grill-me's own clear-and-go offer — drafting isn't done yet, "
            "so grill-me resolving the branch doesn't get to be the last word."
        ),
        "BACKLOG_ITEM_REF": "`backlog-item`",
        "STEP4_ASK": (
            'ask, in plain text with a recommendation: "Start generation '
            'against this spec now?" — recommend yes.'
        ),
        "STEP6_AUDIT_OFFER": (
            "Once verification passes (or is stopped-and-reported), ask, in "
            'plain text with a recommendation: "Run an audit pass for '
            'specification gaming?" — recommend yes unless this is trivial. '
            "A yes reuses `/adversarial-review`'s `adversarial_review.py review` loop "
            "against the spec's Objective and the result — does it satisfy "
            "the letter while missing the intent? — rather than self-grading."
        ),
    },
    "agy": {
        "FRONTMATTER": """\
---
name: spec
description: "Turn a vague coding task into a structured specification (objective, context, inputs, output format, constraints, evaluation criteria, edge cases, verification steps) before generation begins. Use when the user wants to formalize a task, write a spec, or invokes /spec."
---""",
        "OPENING_LINE": (
            "If the user didn't name a specific task (and isn't asking to "
            "formalize something already under discussion), ask what to spec "
            "before proceeding. Otherwise spec the named task, or the task "
            "under discussion in the conversation."
        ),
        "ARGS_TOKEN": "the named task",
        "STEP2_BODY": (
            "For each field you can't confidently fill, ask one at a time, "
            "applying the shared instructions file's convention for asking the "
            "user to choose. Skip fields already unambiguous from context — "
            "a trivial task doesn't need all eight interrogated."
        ),
        "STEP3_ESCALATION": (
            "A missing fact gets asked directly (step 2). A genuinely open "
            "branch — multiple viable designs, unclear tradeoffs, a decision "
            "that cascades into others — gets handed to `grill-me`: use it for "
            "that specific decision, with the blocked field's question as topic. "
            "Let it own its full protocol — Q&A, `--verify`, executor-readiness. "
            "Decline grill-me's own clear-and-go offer — drafting isn't done yet, "
            "so grill-me resolving the branch doesn't get to be the last word."
        ),
        "BACKLOG_ITEM_REF": "`backlog-item`",
        "STEP4_ASK": (
            'ask, in plain text with a recommendation: "Start generation '
            'against this spec now?" — recommend yes.'
        ),
        "STEP6_AUDIT_OFFER": (
            "Once verification passes (or is stopped-and-reported), ask, in "
            'plain text with a recommendation: "Run an audit pass for '
            'specification gaming?" — recommend yes unless this is trivial. '
            "A yes reuses `/adversarial-review`'s `adversarial_review.py review` loop "
            "against the spec's Objective and the result — does it satisfy "
            "the letter while missing the intent? — rather than self-grading."
        ),
    },
    "codex": {
        "FRONTMATTER": """\
---
name: spec
description: "Turn a vague coding task into a structured specification (objective, context, inputs, output format, constraints, evaluation criteria, edge cases, verification steps) before generation begins. Use when the user wants to formalize a task, write a spec, or invokes /spec."
---""",
        "OPENING_LINE": (
            "If the user didn't name a specific task (and isn't asking to "
            "formalize something already under discussion), ask what to spec "
            "before proceeding. Otherwise spec the named task, or the task "
            "under discussion in the conversation."
        ),
        "ARGS_TOKEN": "the named task",
        "STEP2_BODY": (
            "For each field you can't confidently fill, ask one at a time, "
            "applying the shared instructions file's convention for asking the "
            "user to choose. Skip fields already unambiguous from context — "
            "a trivial task doesn't need all eight interrogated."
        ),
        "STEP3_ESCALATION": (
            "A missing fact gets asked directly (step 2). A genuinely open "
            "branch — multiple viable designs, unclear tradeoffs, a decision "
            "that cascades into others — gets handed to `grill-me`: use it for "
            "that specific decision, with the blocked field's question as topic. "
            "Let it own its full protocol — Q&A, `--verify`, executor-readiness. "
            "Decline grill-me's own clear-and-go offer — drafting isn't done yet, "
            "so grill-me resolving the branch doesn't get to be the last word."
        ),
        "BACKLOG_ITEM_REF": "`backlog-item`",
        "STEP4_ASK": (
            'ask, in plain text with a recommendation: "Start generation '
            'against this spec now?" — recommend yes.'
        ),
        "STEP6_AUDIT_OFFER": (
            "Once verification passes (or is stopped-and-reported), ask, in "
            'plain text with a recommendation: "Run an audit pass for '
            'specification gaming?" — recommend yes unless this is trivial. '
            "A yes reuses `/adversarial-review`'s `adversarial_review.py review` loop "
            "against the spec's Objective and the result — does it satisfy "
            "the letter while missing the intent? — rather than self-grading."
        ),
    },
}

STANDUP_PARAMS: dict[str, dict[str, str]] = {
    "claude": {
        "FRONTMATTER": """\
---
name: standup
description: "Gather assigned work, chat signal, calendar events, pending replies, git commits, and backlog activity into a daily standup draft, saved to a dated file. Use when the user says 'standup', 'prep for standup', or wants their daily status pulled together."
allowed-tools: [Read, Write, Glob, Grep, "Bash(python3 {{TOOLKIT_SCRIPTS}}/standup.py:*)", "Bash(python3 {{TOOLKIT_SCRIPTS}}/dev_status.py:*)", "Bash(git log:*)"]
---""",
        "FETCH_MECHANISM": """\
```
python3 {{TOOLKIT_SCRIPTS}}/standup.py fetch [--date YYYY-MM-DD]
```

`--date` overrides the reference date (defaults to today) — use it after a
gap longer than one working day (holiday, PTO) where the default
last-working-day boundary would land on the wrong day.""",
        "RECONCILE_BODY": """\
Apply CLAUDE.md's pending-item status-transition rule (one step at a time,
never jump straight to `resolved`). For each entry in `pending_items_open`,
check `chat_thread_updates` / `email_thread_updates` (and
`messages`/`email_correspondence` for anything those targeted fetches
missed) for a reply. Propose the transition to the user in chat first —
nothing gets written until they confirm, since "was this actually answered"
is a judgment call, not a pattern match. Only move an item to `resolved`
when the user confirms it's actually done, and record the `outcome`.

For anything in the fetched data that looks like a new item worth tracking
across days (an email/chat message still awaiting a reply, an access
request not yet approved) but isn't already in `pending_items_open`,
propose adding it per CLAUDE.md's pending-item protocol.

`<id>` can be the pending item's slug — `dev_status.py`'s cross-section
numbering (visible via `/dashboard`) also works, but its numbers shift as
items change, so prefer the slug here since `standup.py`'s `fetch` output
already gives you it directly.""",
        "EDIT_ROOT": edit_root("agent-scripts/standup_adapters.py"),
    },
    "opencode": {
        "FRONTMATTER": """\
---
description: "Gather assigned work, chat signal, calendar events, pending replies, git commits, and backlog activity into a daily standup draft, saved to a dated file. Use when the user says 'standup', 'prep for standup', or wants their daily status pulled together."
---""",
        "FETCH_MECHANISM": """\
```
python3 {{TOOLKIT_SCRIPTS}}/standup.py fetch [--date YYYY-MM-DD]
```

`--date` overrides the reference date (defaults to today) — use it after a
gap longer than one working day (holiday, PTO) where the default
last-working-day boundary would land on the wrong day.""",
        "RECONCILE_BODY": """\
Status moves one step at a time: `waiting_for_reply` → `reply_received` →
`resolved`. A reply landing doesn't mean the thing is closed out — it means
it needs a look. Don't jump straight to `resolved` on a hunch.

For each entry in `pending_items_open`, check `chat_thread_updates` /
`email_thread_updates` (and `messages`/`email_correspondence` for anything
those targeted fetches missed) for a reply. Propose the transition to the
user in chat first — nothing gets written until they confirm, since "was
this actually answered" is a judgment call, not a pattern match:

```
python3 {{TOOLKIT_SCRIPTS}}/dev_status.py pending update <id> '{"status": "reply_received"}'
```

Only move an item to `resolved` when the user confirms it's actually done,
and record what happened:

```
python3 {{TOOLKIT_SCRIPTS}}/dev_status.py pending update <id> '{"status": "resolved", "outcome": "what actually happened"}'
```

For anything in the fetched data that looks like a new item worth tracking
across days (an email/chat message still awaiting a reply, an access
request not yet approved) but isn't already in `pending_items_open`,
propose adding it:

```
python3 {{TOOLKIT_SCRIPTS}}/dev_status.py pending add '{"id", "description", "kind", "source_ref": {...}, "context", "next_steps": [...], "sent_at", "due"}'
```

`<id>` can be the pending item's slug — `dev_status.py`'s cross-section
numbering (visible via `/dashboard`) also works, but its numbers shift as
items change, so prefer the slug here since `standup.py`'s `fetch` output
already gives you it directly.

`kind` is one of `email`, `chat`, `approval`. `source_ref` is a structured
object appropriate to the kind (e.g. `{"to", "subject"}` for email) — not a
free-text string. A standup-found ask has usually already gone out: pass
its send date as top-level `sent_at` (`YYYY-MM-DD`), never inside
`source_ref` — the dashboard counts the wait from `sent_at`. Add `due` when
the ask has a date to act by.""",
        "EDIT_ROOT": edit_root("agent-scripts/standup_adapters.py"),
    },
    "pi": {
        "FRONTMATTER": """\
---
name: standup
description: "Gather assigned work, chat signal, calendar events, pending replies, git commits, and backlog activity into a daily standup draft, saved to a dated file. Use when the user says 'standup', 'prep for standup', or wants their daily status pulled together."
---""",
        "FETCH_MECHANISM": """\
Call the `standup` tool with action `fetch` — never `standup.py` via bash.

Its optional `date` field (`YYYY-MM-DD`) overrides the reference date
(defaults to today) — use it after a gap longer than one working day
(holiday, PTO) where the default last-working-day boundary would land on the
wrong day.""",
        "RECONCILE_BODY": """\
Status moves one step at a time: `waiting_for_reply` → `reply_received` →
`resolved`. A reply landing doesn't mean the thing is closed out — it means
it needs a look. Don't jump straight to `resolved` on a hunch.

For each entry in `pending_items_open`, check `chat_thread_updates` /
`email_thread_updates` (and `messages`/`email_correspondence` for anything
those targeted fetches missed) for a reply. Propose the transition to the
user in chat first — nothing gets written until they confirm, since "was
this actually answered" is a judgment call, not a pattern match — then call
the `dev_status` tool with `action: "pending_update", slug: "<id>", patch:
{"status": "reply_received"}`.

Only move an item to `resolved` when the user confirms it's actually done,
and record what happened: `action: "pending_update", slug: "<id>", patch:
{"status": "resolved", "outcome": "what actually happened"}`.

For anything in the fetched data that looks like a new item worth tracking
across days (an email/chat message still awaiting a reply, an access
request not yet approved) but isn't already in `pending_items_open`,
propose adding it: `action: "pending_add", patch: {"id", "description",
"kind", "source_ref": {...}, "context", "next_steps": [...], "sent_at",
"due"}`.

`<id>` must be the pending item's real slug — `standup.py`'s `fetch` output
already gives you it directly. The `dev_status` tool refuses a numeric
`slug` on `pending_update` outright (call it with `action: "show", slug:
"<N>"` first if you only have a cross-section number, e.g. from the
dashboard).

If the `dev_status` tool is genuinely unavailable, fall back to bash —
`python3 {{TOOLKIT_SCRIPTS}}/dev_status.py pending update <id> '{...}'` /
`pending add '{...}'`, same JSON shapes as above.

`kind` is one of `email`, `chat`, `approval`. `source_ref` is a structured
object appropriate to the kind (e.g. `{"to", "subject"}` for email) — not a
free-text string. A standup-found ask has usually already gone out: pass
its send date as top-level `sent_at` (`YYYY-MM-DD`), never inside
`source_ref` — the dashboard counts the wait from `sent_at`. Add `due` when
the ask has a date to act by.""",
        "EDIT_ROOT": edit_root("agent-scripts/standup_adapters.py"),
    },
    "pi-prompt": {
        "FRONTMATTER": """\
---
description: "Gather assigned work, chat signal, calendar events, pending replies, git commits, and backlog activity into a daily standup draft, saved to a dated file. Use when the user says 'standup', 'prep for standup', or wants their daily status pulled together."
---""",
    },
    "copilot": {
        "FRONTMATTER": """\
---
name: standup
description: "Gather assigned work, chat signal, calendar events, pending replies, git commits, and backlog activity into a daily standup draft, saved to a dated file. Use when the user says 'standup', 'prep for standup', or wants their daily status pulled together."
allowed-tools: shell
---""",
        "FETCH_MECHANISM": """\
```
python3 {{TOOLKIT_SCRIPTS}}/standup.py fetch [--date YYYY-MM-DD]
```

`--date` overrides the reference date (defaults to today) — use it after a
gap longer than one working day (holiday, PTO) where the default
last-working-day boundary would land on the wrong day.""",
        "RECONCILE_BODY": """\
Status moves one step at a time: `waiting_for_reply` → `reply_received` →
`resolved`. A reply landing doesn't mean the thing is closed out — it means
it needs a look. Don't jump straight to `resolved` on a hunch.

For each entry in `pending_items_open`, check `chat_thread_updates` /
`email_thread_updates` (and `messages`/`email_correspondence` for anything
those targeted fetches missed) for a reply. Propose the transition to the
user in chat first — nothing gets written until they confirm, since "was
this actually answered" is a judgment call, not a pattern match:

```
python3 {{TOOLKIT_SCRIPTS}}/dev_status.py pending update <id> '{"status": "reply_received"}'
```

Only move an item to `resolved` when the user confirms it's actually done,
and record what happened:

```
python3 {{TOOLKIT_SCRIPTS}}/dev_status.py pending update <id> '{"status": "resolved", "outcome": "what actually happened"}'
```

For anything in the fetched data that looks like a new item worth tracking
across days (an email/chat message still awaiting a reply, an access
request not yet approved) but isn't already in `pending_items_open`,
propose adding it:

```
python3 {{TOOLKIT_SCRIPTS}}/dev_status.py pending add '{"id", "description", "kind", "source_ref": {...}, "context", "next_steps": [...], "sent_at", "due"}'
```

`<id>` can be the pending item's slug — `dev_status.py`'s cross-section
numbering (visible via `/dashboard`) also works, but its numbers shift as
items change, so prefer the slug here since `standup.py`'s `fetch` output
already gives you it directly.

`kind` is one of `email`, `chat`, `approval`. `source_ref` is a structured
object appropriate to the kind (e.g. `{"to", "subject"}` for email) — not a
free-text string. A standup-found ask has usually already gone out: pass
its send date as top-level `sent_at` (`YYYY-MM-DD`), never inside
`source_ref` — the dashboard counts the wait from `sent_at`. Add `due` when
the ask has a date to act by.""",
        "EDIT_ROOT": edit_root("agent-scripts/standup_adapters.py"),
    },
    "agy": {
        "FRONTMATTER": """\
---
name: standup
description: "Gather assigned work, chat signal, calendar events, pending replies, git commits, and backlog activity into a daily standup draft, saved to a dated file. Use when the user says 'standup', 'prep for standup', or wants their daily status pulled together."
---""",
        "FETCH_MECHANISM": """\
```
python3 {{TOOLKIT_SCRIPTS}}/standup.py fetch [--date YYYY-MM-DD]
```

`--date` overrides the reference date (defaults to today) — use it after a
gap longer than one working day (holiday, PTO) where the default
last-working-day boundary would land on the wrong day.""",
        "RECONCILE_BODY": """\
Status moves one step at a time: `waiting_for_reply` → `reply_received` →
`resolved`. A reply landing doesn't mean the thing is closed out — it means
it needs a look. Don't jump straight to `resolved` on a hunch.

For each entry in `pending_items_open`, check `chat_thread_updates` /
`email_thread_updates` (and `messages`/`email_correspondence` for anything
those targeted fetches missed) for a reply. Propose the transition to the
user in chat first — nothing gets written until they confirm, since "was
this actually answered" is a judgment call, not a pattern match:

```
python3 {{TOOLKIT_SCRIPTS}}/dev_status.py pending update <id> '{"status": "reply_received"}'
```

Only move an item to `resolved` when the user confirms it's actually done,
and record what happened:

```
python3 {{TOOLKIT_SCRIPTS}}/dev_status.py pending update <id> '{"status": "resolved", "outcome": "what actually happened"}'
```

For anything in the fetched data that looks like a new item worth tracking
across days (an email/chat message still awaiting a reply, an access
request not yet approved) but isn't already in `pending_items_open`,
propose adding it:

```
python3 {{TOOLKIT_SCRIPTS}}/dev_status.py pending add '{"id", "description", "kind", "source_ref": {...}, "context", "next_steps": [...], "sent_at", "due"}'
```

`<id>` can be the pending item's slug — `dev_status.py`'s cross-section
numbering (visible via `/dashboard`) also works, but its numbers shift as
items change, so prefer the slug here since `standup.py`'s `fetch` output
already gives you it directly.

`kind` is one of `email`, `chat`, `approval`. `source_ref` is a structured
object appropriate to the kind (e.g. `{"to", "subject"}` for email) — not a
free-text string. A standup-found ask has usually already gone out: pass
its send date as top-level `sent_at` (`YYYY-MM-DD`), never inside
`source_ref` — the dashboard counts the wait from `sent_at`. Add `due` when
the ask has a date to act by.""",
        "EDIT_ROOT": edit_root("agent-scripts/standup_adapters.py"),
    },
    "codex": {
        "FRONTMATTER": """\
---
name: standup
description: "Gather assigned work, chat signal, calendar events, pending replies, git commits, and backlog activity into a daily standup draft, saved to a dated file. Use when the user says 'standup', 'prep for standup', or wants their daily status pulled together."
---""",
        "FETCH_MECHANISM": """\
```
python3 {{TOOLKIT_SCRIPTS}}/standup.py fetch [--date YYYY-MM-DD]
```

`--date` overrides the reference date (defaults to today) — use it after a
gap longer than one working day (holiday, PTO) where the default
last-working-day boundary would land on the wrong day.""",
        "RECONCILE_BODY": """\
Status moves one step at a time: `waiting_for_reply` → `reply_received` →
`resolved`. A reply landing doesn't mean the thing is closed out — it means
it needs a look. Don't jump straight to `resolved` on a hunch.

For each entry in `pending_items_open`, check `chat_thread_updates` /
`email_thread_updates` (and `messages`/`email_correspondence` for anything
those targeted fetches missed) for a reply. Propose the transition to the
user in chat first — nothing gets written until they confirm, since "was
this actually answered" is a judgment call, not a pattern match:

```
python3 {{TOOLKIT_SCRIPTS}}/dev_status.py pending update <id> '{"status": "reply_received"}'
```

Only move an item to `resolved` when the user confirms it's actually done,
and record what happened:

```
python3 {{TOOLKIT_SCRIPTS}}/dev_status.py pending update <id> '{"status": "resolved", "outcome": "what actually happened"}'
```

For anything in the fetched data that looks like a new item worth tracking
across days (an email/chat message still awaiting a reply, an access
request not yet approved) but isn't already in `pending_items_open`,
propose adding it:

```
python3 {{TOOLKIT_SCRIPTS}}/dev_status.py pending add '{"id", "description", "kind", "source_ref": {...}, "context", "next_steps": [...], "sent_at", "due"}'
```

`<id>` can be the pending item's slug — `dev_status.py`'s cross-section
numbering (visible via `/dashboard`) also works, but its numbers shift as
items change, so prefer the slug here since `standup.py`'s `fetch` output
already gives you it directly.

`kind` is one of `email`, `chat`, `approval`. `source_ref` is a structured
object appropriate to the kind (e.g. `{"to", "subject"}` for email) — not a
free-text string. A standup-found ask has usually already gone out: pass
its send date as top-level `sent_at` (`YYYY-MM-DD`), never inside
`source_ref` — the dashboard counts the wait from `sent_at`. Add `due` when
the ask has a date to act by.""",
        "EDIT_ROOT": edit_root("agent-scripts/standup_adapters.py"),
    },
}

TO_TICKETS_PARAMS: dict[str, dict[str, str]] = {
    "claude": {
        "FRONTMATTER": """\
---
name: to-tickets
description: "Decompose a plan or spec into multiple linked dev_status.py backlog items — vertical-slice/tracer-bullet tickets joined by blocked_by edges — after confirming the breakdown with the user. Use when the user wants a plan broken into tickets, wants a spec turned into backlog items, or invokes /to-tickets."
argument-hint: [plan or spec file path]
allowed-tools: [Read, Glob, Grep, Write, AskUserQuestion, "Bash(python3 {{TOOLKIT_SCRIPTS}}/to_tickets_runner.py:*)"]
---""",
        "OPENING_LINE": (
            "If $ARGUMENTS is empty, use the plan or spec under discussion in "
            "the conversation; if neither exists, ask what to decompose."
        ),
        "STEP4_CONFIRM_MECHANISM": "Use `AskUserQuestion` for this.",
        "RUNNER_INVOKE": (
            "run `python3 {{TOOLKIT_SCRIPTS}}/to_tickets_runner.py run <that path>`."
        ),
        "RUNNER_MKDIR_OWNER": "`to_tickets_runner.py`",
        "RESUME_MECHANISM": (
            "simply re-invoke the same `to_tickets_runner.py run` command on "
            "the same batch file —"
        ),
        "SHELL_SAFETY_NOTE": (
            "Every batch-JSON write and every `to_tickets_runner.py` "
            "invocation you make inherits this repo's shell-safety rule "
            "(CLAUDE.md): a summary/context field containing an apostrophe "
            "never goes into an inline single-quoted shell string — write "
            "the JSON with the `Write` tool, never construct it inline in a "
            "`Bash` command."
        ),
    },
    "opencode": {
        "FRONTMATTER": """\
---
description: "Decompose a plan or spec into multiple linked dev_status.py backlog items — vertical-slice/tracer-bullet tickets joined by blocked_by edges — after confirming the breakdown with the user. Use when the user wants a plan broken into tickets, wants a spec turned into backlog items, or invokes /to-tickets."
---""",
        "OPENING_LINE": (
            "If $ARGUMENTS is empty, use the plan or spec under discussion in "
            "the conversation; if neither exists, ask what to decompose."
        ),
        "STEP4_CONFIRM_MECHANISM": "Use the `question` tool for this.",
        "RUNNER_INVOKE": (
            "run `python3 {{TOOLKIT_SCRIPTS}}/to_tickets_runner.py run <that path>`."
        ),
        "RUNNER_MKDIR_OWNER": "`to_tickets_runner.py`",
        "RESUME_MECHANISM": (
            "simply re-invoke the same `to_tickets_runner.py run` command on "
            "the same batch file —"
        ),
        "SHELL_SAFETY_NOTE": (
            "Every batch-JSON write and every `to_tickets_runner.py` "
            "invocation you make inherits this repo's shell-safety rule: a "
            "summary/context field containing an apostrophe never goes into "
            "an inline single-quoted shell string — write the JSON file "
            "directly, never construct it inline in a shell command."
        ),
    },
    "pi": {
        "FRONTMATTER": """\
---
name: to-tickets
description: "Decompose a plan or spec into multiple linked dev_status.py backlog items — vertical-slice/tracer-bullet tickets joined by blocked_by edges — after confirming the breakdown with the user. Use when the user wants a plan broken into tickets, wants a spec turned into backlog items, or invokes /to-tickets."
---""",
        "OPENING_LINE": (
            "If the user didn't name a specific plan or spec (and isn't "
            "asking to decompose something already under discussion), ask "
            "what to decompose before proceeding. Otherwise decompose the "
            "named plan/spec, or the one under discussion in the "
            "conversation."
        ),
        "STEP4_CONFIRM_MECHANISM": (
            "Ask with the `question` tool, your recommendation first — Pi "
            "ships no built-in question/select tool, but this repo's "
            "`question-tool.ts` extension supplies one, loaded unless the "
            "session was started with `--no-extensions`. It is a hard error "
            "(not a silent fallback) in headless `-p`/JSON modes, since "
            "there's no UI to prompt through there, so asking in plain text "
            "is correct only in a session where the tool is genuinely absent."
        ),
        "RUNNER_INVOKE": (
            "call the `to_tickets` tool with action `run` and that path as "
            "`batchFile` — never `to_tickets_runner.py` via bash."
        ),
        "RUNNER_MKDIR_OWNER": "the `to_tickets` tool's runner",
        "RESUME_MECHANISM": (
            "simply call `to_tickets` again with the same `batchFile` —"
        ),
        "SHELL_SAFETY_NOTE": (
            "Every batch-JSON write inherits this repo's shell-safety rule: "
            "a summary/context field containing an apostrophe never goes "
            "into an inline single-quoted shell string — write the JSON file "
            "directly, never construct it inline in a shell command. The "
            "`to_tickets` tool takes the path as a discrete argument, so no "
            "shell parses it."
        ),
    },
    "pi-prompt": {
        "FRONTMATTER": """\
---
description: "Decompose a plan or spec into multiple linked dev_status.py backlog items — vertical-slice/tracer-bullet tickets joined by blocked_by edges — after confirming the breakdown with the user. Use when the user wants a plan broken into tickets, wants a spec turned into backlog items, or invokes /to-tickets."
argument-hint: [plan or spec file path]
---""",
    },
    "copilot": {
        "FRONTMATTER": """\
---
name: to-tickets
description: "Decompose a plan or spec into multiple linked dev_status.py backlog items — vertical-slice/tracer-bullet tickets joined by blocked_by edges — after confirming the breakdown with the user. Use when the user wants a plan broken into tickets, wants a spec turned into backlog items, or invokes /to-tickets."
allowed-tools: shell
---""",
        "OPENING_LINE": (
            "If the user didn't name a specific plan or spec (and isn't "
            "asking to decompose something already under discussion), ask "
            "what to decompose before proceeding. Otherwise decompose the "
            "named plan/spec, or the one under discussion in the "
            "conversation."
        ),
        "STEP4_CONFIRM_MECHANISM": (
            "Ask in plain text with your recommendation first."
        ),
        "RUNNER_INVOKE": (
            "run `python3 {{TOOLKIT_SCRIPTS}}/to_tickets_runner.py run <that path>`."
        ),
        "RUNNER_MKDIR_OWNER": "`to_tickets_runner.py`",
        "RESUME_MECHANISM": (
            "simply re-invoke the same `to_tickets_runner.py run` command on "
            "the same batch file —"
        ),
        "SHELL_SAFETY_NOTE": (
            "Every batch-JSON write and every `to_tickets_runner.py` "
            "invocation you make inherits this repo's shell-safety rule: a "
            "summary/context field containing an apostrophe never goes into "
            "an inline single-quoted shell string — write the JSON file "
            "directly, never construct it inline in a shell command."
        ),
    },
    "agy": {
        "FRONTMATTER": """\
---
name: to-tickets
description: "Decompose a plan or spec into multiple linked dev_status.py backlog items — vertical-slice/tracer-bullet tickets joined by blocked_by edges — after confirming the breakdown with the user. Use when the user wants a plan broken into tickets, wants a spec turned into backlog items, or invokes /to-tickets."
---""",
        "OPENING_LINE": (
            "If the user didn't name a specific plan or spec (and isn't "
            "asking to decompose something already under discussion), ask "
            "what to decompose before proceeding. Otherwise decompose the "
            "named plan/spec, or the one under discussion in the "
            "conversation."
        ),
        "STEP4_CONFIRM_MECHANISM": (
            "Ask in plain text with your recommendation first."
        ),
        "RUNNER_INVOKE": (
            "run `python3 {{TOOLKIT_SCRIPTS}}/to_tickets_runner.py run <that path>`."
        ),
        "RUNNER_MKDIR_OWNER": "`to_tickets_runner.py`",
        "RESUME_MECHANISM": (
            "simply re-invoke the same `to_tickets_runner.py run` command on "
            "the same batch file —"
        ),
        "SHELL_SAFETY_NOTE": (
            "Every batch-JSON write and every `to_tickets_runner.py` "
            "invocation you make inherits this repo's shell-safety rule: a "
            "summary/context field containing an apostrophe never goes into "
            "an inline single-quoted shell string — write the JSON file "
            "directly, never construct it inline in a shell command."
        ),
    },
    "codex": {
        "FRONTMATTER": """\
---
name: to-tickets
description: "Decompose a plan or spec into multiple linked dev_status.py backlog items — vertical-slice/tracer-bullet tickets joined by blocked_by edges — after confirming the breakdown with the user. Use when the user wants a plan broken into tickets, wants a spec turned into backlog items, or invokes /to-tickets."
---""",
        "OPENING_LINE": (
            "If the user didn't name a specific plan or spec (and isn't "
            "asking to decompose something already under discussion), ask "
            "what to decompose before proceeding. Otherwise decompose the "
            "named plan/spec, or the one under discussion in the "
            "conversation."
        ),
        "STEP4_CONFIRM_MECHANISM": (
            "Ask in plain text with your recommendation first."
        ),
        "RUNNER_INVOKE": (
            "run `python3 {{TOOLKIT_SCRIPTS}}/to_tickets_runner.py run <that path>`."
        ),
        "RUNNER_MKDIR_OWNER": "`to_tickets_runner.py`",
        "RESUME_MECHANISM": (
            "simply re-invoke the same `to_tickets_runner.py run` command on "
            "the same batch file —"
        ),
        "SHELL_SAFETY_NOTE": (
            "Every batch-JSON write and every `to_tickets_runner.py` "
            "invocation you make inherits this repo's shell-safety rule: a "
            "summary/context field containing an apostrophe never goes into "
            "an inline single-quoted shell string — write the JSON file "
            "directly, never construct it inline in a shell command."
        ),
    },
}

SWARM_PARAMS: dict[str, dict[str, str]] = {
    "claude": {
        "FRONTMATTER": """\
---
name: swarm
description: "Hand READY backlog items to pi or copilot queue agents, or one item to an agy or codex worker, in herdr tabs. Use when the user says 'swarm', 'run the queue serially', 'hand this to pi', 'hand this to copilot', 'hand this to agy', 'hand this to codex', or 'delegate to a worker'. Requires HERDR_ENV=1; says so and stops otherwise."
---""",
        # Transcribed verbatim from the hand-authored original this
        # generated output replaces (ff05d19) -- byte-for-byte, so the
        # generated claude/commands/swarm.md differs from that original by
        # the do-not-edit marker only.
        "SWARM_SCOPE_ASK": """\
Otherwise **ask via AskUserQuestion**, one option per eligible prefix labelled
with its real count, recommending the first row. For concurrent mode eligible
means `worker_safe`; for an explicitly serial queue include every known
personal prefix and let per-item `serial_safe` enforce the narrower boundary.
Never pick a prefix silently — the user asked for a queue, not for a guess
about which project.""",
    },
    "copilot": {
        "FRONTMATTER": """\
---
name: swarm
description: "Hand READY backlog items to pi or copilot queue agents, or one item to an agy or codex worker, in herdr tabs. Use when the user says 'swarm', 'run the queue serially', 'hand this to pi', 'hand this to copilot', 'hand this to agy', 'hand this to codex', or 'delegate to a worker'. Requires HERDR_ENV=1; says so and stops otherwise."
allowed-tools: shell
---""",
        # Same mechanics adaptation as every copilot params entry: no
        # AskUserQuestion widget -- the ask goes out as a plain-text numbered
        # list with the recommendation first (the shared instructions file's
        # convention). Everything else in the body is harness-neutral: the
        # herdr/pi command surface and the HERDR_ENV preflight are identical,
        # and the unattended-worker env mechanics belong to pi's
        # permission-gate.ts, not to the launching harness.
        "SWARM_SCOPE_ASK": """\
Otherwise ask in plain text, listing the eligible prefixes together in the
same message, numbered, each labelled with its real count and stating your
recommendation first. For concurrent mode eligible means `worker_safe`; for
an explicitly serial queue include every known personal prefix and let
per-item `serial_safe` enforce the narrower boundary. Never pick a prefix
silently — the user asked for a queue, not for a guess about which project.""",
    },
}

FOREMAN_PARAMS: dict[str, dict[str, str]] = {
    "claude": {
        "FRONTMATTER": """\
---
name: foreman
description: "Manually schedule single-item pi workers in herdr tabs, review their work, send it back via the answer tool, and land it yourself. Use when the user wants one interactive session to act as scheduler and reviewer instead of the hands-off /swarm orchestrator, or says 'foreman', 'run this like a foreman', 'review and send back'."
---""",
    },
    "copilot": {
        "FRONTMATTER": """\
---
name: foreman
description: "Manually schedule single-item pi workers in herdr tabs, review their work, send it back via the answer tool, and land it yourself. Use when the user wants one interactive session to act as scheduler and reviewer instead of the hands-off /swarm orchestrator, or says 'foreman', 'run this like a foreman', 'review and send back'."
allowed-tools: shell
---""",
    },
}

_ANALYZE_SESSIONS_DESCRIPTION = (
    "Analyze coding-agent sessions across pi, Claude Code, opencode, Copilot CLI, "
    "agy, and Codex: calculate token/USD cost rollups, report first-write milestones, list user prompts, or search message "
    "transcripts. Use when the user asks about session costs, token usage, previous "
    "prompts, time to first write, or wants to search past coding session transcripts across harnesses."
)

ANALYZE_SESSIONS_PARAMS: dict[str, dict[str, str]] = {
    "claude": {
        "FRONTMATTER": f"""\
---
name: analyze-sessions
description: "{_ANALYZE_SESSIONS_DESCRIPTION}"
---""",
    },
    "copilot": {
        "FRONTMATTER": f"""\
---
name: analyze-sessions
description: "{_ANALYZE_SESSIONS_DESCRIPTION}"
allowed-tools: shell
---""",
    },
    "opencode": {
        "FRONTMATTER": f"""\
---
description: "{_ANALYZE_SESSIONS_DESCRIPTION}"
---""",
    },
    "agy": {
        "FRONTMATTER": f"""\
---
name: analyze-sessions
description: "{_ANALYZE_SESSIONS_DESCRIPTION}"
---""",
    },
    "pi": {
        "FRONTMATTER": f"""\
---
name: analyze-sessions
description: "{_ANALYZE_SESSIONS_DESCRIPTION}"
---""",
    },
    "pi-prompt": {
        "FRONTMATTER": f"""\
---
description: "{_ANALYZE_SESSIONS_DESCRIPTION}"
---""",
    },
    "codex": {
        "FRONTMATTER": f"""\
---
name: analyze-sessions
description: "{_ANALYZE_SESSIONS_DESCRIPTION}"
---""",
    },
}

_GUIDANCE_AUDIT_DESCRIPTION = (
    "Audit this repo's hand-authored, agent-facing docs (AGENTS.md, README.md, "
    "STYLE.md, CHANGELOG.md, etc.) for mechanically-broken citations — dead file "
    "paths, dead command/flag references — and surface which `##` sections haven't "
    "had a human-confirmed review in a while. Use when the user says 'refresh guidance', "
    "'audit the docs', 'check the docs for staleness', 'run guidance-audit', or asks "
    "which doc sections need review."
)

GUIDANCE_AUDIT_PARAMS: dict[str, dict[str, str]] = {
    "claude": {
        "FRONTMATTER": f"""\
---
name: guidance-audit
description: "{_GUIDANCE_AUDIT_DESCRIPTION}"
allowed-tools: [Read, "Bash(python3 {{{{TOOLKIT_SCRIPTS}}}}/guidance_audit.py:*)", "Bash(git rev-parse:*)"]
---""",
    },
    "copilot": {
        "FRONTMATTER": f"""\
---
name: guidance-audit
description: "{_GUIDANCE_AUDIT_DESCRIPTION}"
allowed-tools: shell
---""",
    },
    "opencode": {
        "FRONTMATTER": f"""\
---
description: "{_GUIDANCE_AUDIT_DESCRIPTION}"
---""",
    },
    "agy": {
        "FRONTMATTER": f"""\
---
name: guidance-audit
description: "{_GUIDANCE_AUDIT_DESCRIPTION}"
---""",
    },
    "pi": {
        "FRONTMATTER": f"""\
---
name: guidance-audit
description: "{_GUIDANCE_AUDIT_DESCRIPTION}"
---""",
    },
    "pi-prompt": {
        "FRONTMATTER": f"""\
---
description: "{_GUIDANCE_AUDIT_DESCRIPTION}"
---""",
    },
    "codex": {
        "FRONTMATTER": f"""\
---
name: guidance-audit
description: "{_GUIDANCE_AUDIT_DESCRIPTION}"
---""",
    },
}

# ── opencode-skill: opencode/skills/<name>/SKILL.md ─────────────────────────
#
# The copy opencode's native `skill({ name })` tool loads, for the skills
# other skills delegate to that way. Same facts as the opencode command copy;
# only what differs between the two surfaces is overridden: the frontmatter
# (a skill needs `name:`, and takes no `argument-hint`), and anything that
# reads `$ARGUMENTS`, since skill() passes no arguments.


def _opencode_skill_frontmatter(skill: str, command_frontmatter: str) -> str:
    """The opencode command frontmatter, plus `name:`, minus `argument-hint`."""
    lines = [
        line
        for line in command_frontmatter.splitlines()
        if not line.startswith("argument-hint:")
    ]
    return "\n".join([lines[0], f"name: {skill}", *lines[1:]])


SPEC_PARAMS["opencode-skill"] = {
    **SPEC_PARAMS["opencode"],
    "FRONTMATTER": _opencode_skill_frontmatter(
        "spec", SPEC_PARAMS["opencode"]["FRONTMATTER"]
    ),
    "OPENING_LINE": (
        "If the invoking context names a task (e.g. another command or skill "
        "delegated to you with an item's context/next_steps), spec that task. "
        "Otherwise spec the task under discussion in the conversation; if "
        "neither applies, ask the user what to spec."
    ),
    "ARGS_TOKEN": "the named task",
    "STEP6_AUDIT_OFFER": SPEC_PARAMS["opencode"]["STEP6_AUDIT_OFFER"].replace(
        "`/adversarial-review`'s", "the `adversarial-review` skill's"
    ),
}

GRILL_ME_PARAMS["opencode-skill"] = {
    **GRILL_ME_PARAMS["opencode"],
    "FRONTMATTER": _opencode_skill_frontmatter(
        "grill-me", GRILL_ME_PARAMS["opencode"]["FRONTMATTER"]
    ),
    "DEFAULT_MODE_OPENING": (
        "If the invoking context names a topic (e.g. another command or skill "
        "delegated to you with a specific subject), grill that topic. Otherwise "
        "grill the plan under discussion when the conversation makes it "
        "obvious; if neither applies, ask the user what to grill before "
        "proceeding. Explicit `--verify` and `--auto` requests each run their "
        "own section below instead of this Q&A loop."
    ),
}

LAND_PARAMS["opencode-skill"] = {
    **LAND_PARAMS["opencode"],
    "FRONTMATTER": _frontmatter("opencode-skill", "land", _LAND_DESCRIPTION),
    "ARGS": _ARGS["opencode-skill"],
}

_OBE_TRIAGE_DESCRIPTION = (
    "Find open backlog items overtaken by events (OBE) -- delivered elsewhere "
    "or no longer needed -- and close the ones the user confirms. Use when the "
    "user asks 'which of these are OBE', 'what's been overtaken by events', or "
    "says 'obe triage'."
)

OBE_TRIAGE_PARAMS: dict[str, dict[str, str]] = {
    harness: {
        "FRONTMATTER": _frontmatter(harness, "obe-triage", _OBE_TRIAGE_DESCRIPTION),
        "ARGS": _ARGS[harness],
    }
    for harness in ("claude", "copilot", "opencode", "agy", "pi", "pi-prompt", "codex")
}

_RETRO_DESCRIPTION = (
    "Run a retrospective on a coding session and offer environment fixes "
    "(pointers, checks, steering, tools) as backlog items."
)

RETRO_PARAMS: dict[str, dict[str, str]] = {
    harness: {
        "FRONTMATTER": _frontmatter(harness, "retro", _RETRO_DESCRIPTION),
        "ARGS": _ARGS[harness],
    }
    for harness in ("claude", "copilot", "opencode", "agy", "pi", "pi-prompt", "codex")
}

_SHUNT_ARTIFACTS_DESCRIPTION = (
    "Shunt a ticket worktree's untracked files out of the repo: move personal "
    "artifacts (runbooks, demo decks, screenshots) to a per-ticket folder, "
    "stage forgotten code, leave junk in place, each after the user confirms "
    "its label. Never deletes. Use when the user says 'shunt my artifacts', "
    "'file away my runbook', 'move my notes out of the worktree', 'what is "
    "untracked here', or when land delegates its untracked-files step."
)

SHUNT_ARTIFACTS_PARAMS: dict[str, dict[str, str]] = {
    harness: {
        "FRONTMATTER": _frontmatter(
            harness, "shunt-artifacts", _SHUNT_ARTIFACTS_DESCRIPTION
        ),
        "ARGS": _ARGS[harness],
    }
    for harness in (
        "claude",
        "copilot",
        "opencode",
        "opencode-skill",
        "agy",
        "pi",
        "pi-prompt",
        "codex",
    )
}

SKILL_PARAMS: dict[str, dict[str, dict[str, str]]] = {
    "dashboard": DASHBOARD_PARAMS,
    "recap": RECAP_PARAMS,
    "grill-me": GRILL_ME_PARAMS,
    "backlog-item": BACKLOG_ITEM_PARAMS,
    "make-skill": MAKE_SKILL_PARAMS,
    "spec": SPEC_PARAMS,
    "standup": STANDUP_PARAMS,
    "to-tickets": TO_TICKETS_PARAMS,
    "swarm": SWARM_PARAMS,
    "foreman": FOREMAN_PARAMS,
    "analyze-sessions": ANALYZE_SESSIONS_PARAMS,
    "guidance-audit": GUIDANCE_AUDIT_PARAMS,
    "review-diff": REVIEW_DIFF_PARAMS,
    "land": LAND_PARAMS,
    "obe-triage": OBE_TRIAGE_PARAMS,
    "retro": RETRO_PARAMS,
    "shunt-artifacts": SHUNT_ARTIFACTS_PARAMS,
}
