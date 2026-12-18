# opencode → Claude Code parity notes

Goal: make opencode (running GLM-5.2) feel like Claude Code — same muscle
memory for keybinds, same instruction-file behavior, same slash commands,
same session-resume workflow. Compiled 2026-07-24 from opencode's official
docs (opencode.ai/docs/*).

This is a planning/reference doc, not applied config yet. Once decisions
below are made, the actual config files should live alongside this one
(`opencode/agent/`, `opencode/command/`, `opencode/plugin/`,
`opencode/opencode.json`) mirroring the existing `claude/` and `copilot/`
directories in this repo, and get symlinked into `~/.config/opencode/` by
`install.sh` the same way `claude/settings.json` etc. are wired up.

---

## 1. Already matches — no work needed

| Claude Code behavior | opencode equivalent | Notes |
|---|---|---|
| `CLAUDE.md` project/global instructions | **Project:** `AGENTS.md` only, from cwd up to the project root — a project `CLAUDE.md` is never loaded. **Global:** reads `~/.claude/CLAUDE.md` automatically. | Our existing global `~/.claude/CLAUDE.md` is already picked up — nothing to port. See the note below on a wrong correction made and reverted. |
| `Esc` interrupts current turn | `session_interrupt: escape` (default) | Exact match |
| `Shift+Tab` cycles Default→AcceptEdits→Plan→Auto | `Tab` / `Shift+Tab` → `agent_cycle` / `agent_cycle_reverse`, cycles Build ↔ Plan | Same gesture, but only 2 states by default vs Claude Code's 4 — see §3 |
| `Ctrl+G` opens external editor | `editor_open: <leader>e` (default) | Same feature, different key — rebind if wanted, see §4 |
| `Ctrl+C` / `Ctrl+D` exit | `app_exit: ctrl+c,ctrl+d,<leader>q` (default) | Exact match |
| `Ctrl+V` paste (incl. images) | `input_paste: ctrl+v` (default) | Works with opencode-vision (installed separately as a plugin) |
| `claude --continue` / `--resume` | `opencode run --continue` / `-c`, `--session`/`-s <id>` | Same concept, different flag names |
| Subagent naming (Explore, general-purpose) | Built-in subagents: `general`, `explore`, `scout` | opencode's `explore` is close to Claude Code's `Explore` agent already |

### Correction, 2026-08-30 — itself wrong, reverted 2026-08-31

On 2026-08-30 this section was rewritten to claim opencode had dropped its
`~/.claude/CLAUDE.md` fallback and was therefore loading no instructions at
all, and a `links.toml` entry was added pointing `claude/CLAUDE.md` at
`~/.config/opencode/AGENTS.md`. **That correction was wrong and has been
reverted.**

The evidence behind it was a fixture repo holding an `AGENTS.md` and a
`CLAUDE.md` at both a root and a subdirectory, each with a distinct token.
Only the `AGENTS.md` tokens came back. That is a real result — but it tests
**project-level discovery only**, because every file in the fixture sat
inside the project. It says nothing about the global fallback, which reads a
path in the home directory the fixture never touched. The conclusion "no
`CLAUDE.md` fallback of any kind" did not follow from it.

Bisected properly on 2026-08-31, from a cwd (`/tmp`) with no `AGENTS.md`
anywhere up the tree:

- shadow `HOME` with `.config`, `.local`, `.cache`, `.opencode` symlinked
  but **no** `.claude` → opencode could not see the global instructions.
- same shadow `HOME` with `.claude` symlinked back in → it could.

The live `~/.config/opencode/opencode.jsonc` has no `instructions` key and
`opencode debug config` reports `instructions: null`, ruling out
config-driven injection as the source.

So both halves are true at once, and neither implies the other:
**project-level discovery is `AGENTS.md`-only; global instructions still
come from `~/.claude/CLAUDE.md`.** The added link was redundant — opencode
already had that content — so it has been removed and this section restored.

---

## 2. Slash commands — DONE (6 repo-tracked as of 2026-08-03)

**Status (2026-08-03): all 6 commands are tracked in the repo.** All 6
(`dashboard`, `grill-me`, `make-skill`, `adversarial-review`, `standup`,
`backlog-item`) live at `opencode/command/<name>.md` and are symlinked into
`~/.config/opencode/commands/<name>.md` by install.sh — so `git pull` +
`install.sh --harness=opencode` reproduces the full command set on a fresh
machine. This closes the drift class the earlier version of this section
flagged: as of 2026-07-24 only `dashboard.md` and `grill-me.md` were in the
repo, with the other 3 (`make-skill`, `adversarial-review`, `standup`) sitting as
untracked manual copies in `~/.config/opencode/commands/` that a fresh
`install.sh` run would silently drop. The 3 missing files have now been
pulled into the repo and wired into install.sh alongside the existing two.

**Update (2026-08-12): 7th command added.** `spec.md` was added at
`opencode/command/spec.md` (plus a delegated `opencode/skills/spec/SKILL.md`
copy, same split as `grill-me`/`adversarial-review` below) and symlinked via
`links.toml` — the actual current linking mechanism; "install.sh" above is
this doc's original, now-imprecise, shorthand for it.
`backlog-item` was ported from Claude Code on 2026-08-03; because it
delegates planning/critique to `grill-me`/`adversarial-review` at runtime, the
port also introduced this repo's first two opencode **skills** (see the
Commands-vs-skills subsection below).

**Update, 2026-09-18: 9 commands.** `recap.md` and `to-tickets.md` were
added at `opencode/command/`, same generated-via-`gen_skills.py`/linked-via-
`links.toml` mechanism as `spec.md` above. Current full set:
`backlog-item`, `dashboard`, `grill-me`, `make-skill`, `recap`,
`adversarial-review`, `spec`, `standup`, `to-tickets`.

### Format (informed by the official Commands doc, `opencode.ai/docs/commands/`)

opencode's custom-command format is nearly identical to Claude Code's, with
the schema differences below. The live `.md` files in
`~/.config/opencode/commands/` are the canonical source for this repo's
port — every frontmatter decision was originally a deliberate adaptation
pass from `claude/commands/`, not a blind copy.

- **Location**: `~/.config/opencode/commands/` (global) or
  `.opencode/commands/` (project) — vs Claude Code's `~/.claude/commands/`
  / `.claude/commands/`. (`COPILOT_HOME` / `OPENCODE_HOME` overrides the
  global root, but is not set on this machine.)
- **Filename = command name**: `test.md` → `/test`. There is **no `name`
  frontmatter field** in opencode commands (the filename plays that role),
  which is why the live files dropped Claude Code's `name:` field.
- **Frontmatter schema** (per the official doc's "Options" section):
  - `description` (optional) — shown in the TUI when typing the command.
    Not strictly required by the specifier, but every repo command carries
    one since model-decision and user-discovery both depend on it.
  - `agent` (optional) — override which agent executes the command. None of
    the 5 repo commands use this; they all inherit the current agent.
  - `model` (optional) — override the model. Unused here.
  - `subtask` (optional bool) — force subagent invocation. Unused here.
  - `template` is marked "required" in the doc — but that's for the
    `opencode.json` JSON form, where the template is a string field. In the
    markdown-file form, **the file body is the template**; no `template:`
    frontmatter key is needed.
  - **No `argument-hint`, no `allowed-tools`** — neither exists in
    opencode's command frontmatter. Tool-access control lives in the agent's
    `permission` block instead (see §3). Both fields were dropped from the
    Claude Code originals during the manual adaptation pass.
- **Placeholders in the template body** (per the official "Prompt config"
  section, identical to Claude Code):
  - `$ARGUMENTS` — all args as one string. Also `$1`, `$2`, … for positional
    access (`/create-file config.json src "..."` → `$1`=config.json etc.).
  - `` !`shell cmd` `` — bash output injection; the command runs in the
    project root and its stdout becomes part of the prompt. `dashboard.md`
    and `standup.md` don't use this (they invoke scripts via the agent
    shell tool, not as inline command output) — `standup.md` does describe
    shell-invocation patterns in its body, which the agent runs, not opencode's
    parser.
  - `@filepath` — file content inclusion. Unused by the 5 repo commands.
- **Built-in command override**: a custom command with the same name as a
  built-in (`/init`, `/undo`, `/redo`, `/share`, `/help`) **overrides** it.
  None of the 5 repo commands collide with built-ins.
- **Custom commands can also live inline in `opencode.json`** under a
  `"command"` key. This repo uses the markdown-file form exclusively —
  keeping each command in its own file is easier to author, lint, and review
  than a single growing JSON object.

### Commands vs skills (different layers — both supported, different use)

opencode exposes two distinct extension surfaces that the official docs keep
separate (see `opencode.ai/docs/commands/` vs `opencode.ai/docs/skills/`):

- **Commands** (used by this repo): user-typed `/x` invocation, file body IS
  the prompt template. The commands in this repo are deliberately
  user-typed — `/dashboard`, `/grill-me`, `/standup`, `/adversarial-review`,
  `/make-skill`, `/backlog-item`, `/spec`, plus `/recap` and `/to-tickets`
  added 2026-09-18 (9 total; see the "Update, 2026-09-18" note above) —
  because the user explicitly initiates each one in a session the same way
  they would in Claude Code.
- **Skills** (used by this repo as of 2026-08-03, for `backlog-item`'s
  delegation): model-invoked via the **native `skill` tool** — agents see
  the available-skills list (name + description in a `<available_skills>`
  block) and load a skill with `skill({ name: "..." })` when relevant.
  opencode's `skill` tool only loads `SKILL.md` files — commands are
  invisible to it — so `backlog-item`'s runtime delegation to
  grill-me/adversarial-review/spec (which Claude Code does through its own Skill
  tool) needs real skills here. This repo originally tracked three,
  `opencode/skills/grill-me/SKILL.md`,
  `opencode/skills/adversarial-review/SKILL.md`, and
  `opencode/skills/spec/SKILL.md` (added 2026-08-12, once `backlog-item`
  started delegating to `spec` too), symlinked into
  `~/.config/opencode/skills/<name>/SKILL.md` via `links.toml`. They are
  model-invoked copies of the same protocols the user-typed `/grill-me`,
  `/adversarial-review`, and `/spec` commands carry — deliberate full
  duplication, one copy per layer, each adapted to how its layer is
  invoked. **Update, 2026-09-18:** two more joined them,
  `opencode/skills/analyze-sessions/SKILL.md` and
  `opencode/skills/refresh-guidance/SKILL.md` — 5 total now. Unlike the
  original three, these aren't `backlog-item` delegation copies; they're
  standalone skills meant for spontaneous model-invocation rather than a
  user-typed command surface, which is why they exist as skills only, with
  no `opencode/command/` counterpart. Skills are
  auto-discovered from `~/.config/opencode/skills/<name>/SKILL.md`,
  `.opencode/skills/<name>/`, and **also from the Claude-Code-compat
  paths** `~/.claude/skills/<name>/` and `~/.agents/skills/<name>/` (per
  `OPENCODE_DISABLE_CLAUDE_CODE_SKILLS=1` env-toggle in §1). Frontmatter:
  `name` (required, lowercase-with-hyphens, 1-64 chars, must match the
  directory name), `description` (required, 1-1024 chars), plus optional
  `license` / `compatibility` / `metadata` (string→string map); unknown
  frontmatter fields are ignored. `permission.skill` (with `*` wildcard
  patterns) gates access per-agent. The `make-skill` command in this repo
  documents the skill-authoring rubric for opencode; **note that
  `make-skill`'s step-5 claim "no symlinks needed — opencode auto-discovers
  skills in configured paths" is accurate as far as discovery goes** (a
  `SKILL.md` dropped into `~/.config/opencode/skills/<name>/` is
  immediately discoverable, no enabling config needed), but a skill just
  dropped there won't reproduce across machines without repo+symlink
  wiring analogous to commands — the same drift class this section was
  written to close, and the reason the two `backlog-item` skills are
  repo-tracked + wired rather than dropped in place.
  **Update, 2026-09-29:** analyze-sessions and refresh-guidance have since
  moved to generated `opencode/command/` copies, and none of these skills
  is hand-kept any more. The hand-kept `spec` and `grill-me` copies had
  drifted from their commands (older Output-format wording, a pre-`--search`
  vitals step), so a delegated `skill({ name: "spec" })` load got stale
  instructions. `gen_skills.py` now renders `opencode/skills/{spec,grill-me,
  review-diff,land}/SKILL.md` from the same templates as the commands (its
  `opencode-skill` harness), and `gen_adversarial_review.py` renders
  `opencode/skills/adversarial-review/SKILL.md`. `backlog-item`'s review and
  land steps load `review-diff` and `land` through `skill({ name })` too.

### History of the staged pull-into-repo (kept for reference)

- **2026-07-23**: original manual port — all 5 commands placed directly at
  `~/.config/opencode/commands/` as plain (non-symlinked) `.md` files,
  adapted from the Claude Code originals.
- **2026-07-24**: Claude Code's command was renamed `status.md` →
  `dashboard.md` (collided with Claude Code's built-in `/status`). Rather
  than require a manual fix on whatever machine has opencode configured,
  `dashboard.md` was pulled into the repo properly at
  `opencode/command/dashboard.md` and wired into install.sh. The stale,
  un-symlinked `~/.config/opencode/commands/status.md` from the old manual
  port is harmless leftover clutter on any pre-rename machine — delete it
  whenever, or leave it.
- **2026-07-25**: `grill-me.md` similarly pulled into the repo at
  `opencode/command/grill-me.md` + wired into install.sh.
- **2026-07-28**: the remaining 3 — `make-skill.md`,
  `adversarial-review.md`, `standup.md` — pulled into the repo at
  `opencode/command/<name>.md` and wired into install.sh. All 5 commands
  are now repo-tracked.
- **2026-08-03 (this commit)**: `backlog-item.md` ported from Claude Code
  at `opencode/command/backlog-item.md` and wired into install.sh (6th
  command). Its runtime delegation to grill-me/adversarial-review goes through
  opencode's native `skill` tool, so this also adds the repo's first two
  opencode skills — `opencode/skills/{grill-me,adversarial-review}/SKILL.md` —
  likewise wired into install.sh. All 6 commands are now repo-tracked.

---

## 3. Extra permission-mode states (Claude Code's 4-way cycle) — DECIDED: skip

**Decision (2026-07-24): not doing this.** Build/Plan's 2-state Tab cycle is
fine as-is — no need to replicate Claude Code's 4-mode Default/AcceptEdits/
Plan/Auto cycle. Section kept for reference in case this gets revisited.

Claude Code's Shift+Tab cycles four named modes: **Default → AcceptEdits →
Plan → Auto**. opencode ships only Build (full access) and Plan (edit/bash →
`ask`) as primary agents.

**Plan**: define additional primary agents in `opencode.json` (or as markdown
files in `~/.config/opencode/agents/`) with `mode: primary` and different
`permission` blocks:

```json
{
  "agent": {
    "auto": {
      "mode": "primary",
      "description": "Auto-accept edits, still ask before bash",
      "permission": { "edit": "allow", "bash": "ask" }
    },
    "yolo": {
      "mode": "primary",
      "description": "Bypass permissions entirely",
      "permission": { "*": "allow" }
    }
  }
}
```

`agent_cycle` (Tab) should then cycle through all `mode: primary` agents —
**needs verification once configured**: does Tab cycle built-ins + custom in
a stable, predictable order? Not confirmed from docs alone.

Permission value reference: `"allow"` / `"ask"` / `"deny"`, wildcard `*` for
global default, per-tool override (`read`, `edit`, `bash`, `grep`, `glob`,
`webfetch`, `websearch`, `external_directory`, `task`, `skill`). Bash also
supports pattern rules: `{"bash": {"*": "ask", "git *": "allow", "rm *": "deny"}}`.

CLI-level equivalent of "bypass everything for this run": `opencode run --auto`
(auto-approves anything not explicitly `deny`d — different semantics from
setting everything to `allow`, since explicit `deny` rules still apply).

---

## 4. Keybind conflicts to resolve

Harness-owned chords, added 2026-09-25. `<leader>d` toggles trust mode for the
current session (guard-rails + permission prompts); `<leader>p` toggles the
permission gate alone; `<leader>o` opens the model comparison overlay. All
three are chosen from the free letters below (the model picker moved off
`<leader>i`, which 2.4.4 gave to `prompt_images_view`).

### Core leader chords

Source: the keybind definitions object in the pinned opencode binary (2.4.4:
183 keybinds, 28 leader chords), which is what the generator reads.
[opencode.ai/docs/keybinds](https://opencode.ai/docs/keybinds) is the published
reference; it was cross-checked exactly once, against the 1.18.35 binary
(184 keybinds, 26 leader chords) on 2026-09-30, and the 2.4.4 table below is
verified from the binary alone (the locally installed 2.4.4 and the
npm-packed pinned platform package render identically). Do not read this as a
fresh docs cross-check.

The block below is **generated** — edit
`agent-scripts/gen_keybinds.py`, never the table. It tracks the **pinned**
opencode release (the `@opencode/plugin` version in `opencode/package.json` —
the v2 SDK the plugins build against, whose release number tracks the CLI's; it
pins the SDK and this check, not the CLI you have installed). Regenerate with
`python3 agent-scripts/gen_keybinds.py --fetch-pinned`, which downloads that
release's platform package (`@opencode/cli-<os>-<arch>`) with `npm pack` and
extracts the table from it; writing from any other build is refused.

What checks it:

- **CI** runs `gen_keybinds.py --check --fetch-pinned` in the `python-quality`
  workflow. So a pin bump to a release that changes these chords fails CI until
  the table is regenerated (and then the `CORE_LETTERS` snapshot below fails
  until a human updates it). A fetch or parse failure also fails CI (exit 2),
  never passes it.
- **Locally**, `test/test_opencode_trust_wiring.py` runs `--check
  --allow-unpinned` against the `opencode` on `PATH`, whatever its version, so
  a development build that diverges from the pinned table fails the suite on
  that machine.
- **Weekly**, the `opencode-upstream-chords` workflow runs `--check
  --fetch-latest` against the newest release (npm `latest` of
  `@opencode/cli`),
  so a release nobody has pinned or installed yet is reported before the pin
  is bumped. It only reports: a scheduled run fails (and GitHub notifies) on
  drift or when that release cannot be read, but it has no push or PR trigger,
  so it never gates main, and it never writes to the repo.
- **Not caught**: chords registered by third-party plugins rather than core.

`test/test_opencode_trust_wiring.py` derives the harness denylist from this
table and pins the letter set separately, so a regenerated table fails the suite
until someone confirms the change was intended. If a harness chord ever appears
here, move the harness chord — never delete a core row. Note that
`app_exit` shares `<leader>q` with `session_queued_prompts`, and in 2.4.4 each
digit `1`-`9` carries `session_tab_select_N` beside `session_quick_switch_N`
(while `<leader>0` is `session_tab_select_10` alone), so there is not one row
per command. Digits 0-9 and `<leader>return` (`prompt_queue`) are chords too and
are listed here like any other; `<leader>w` is `session_tab_close`. (2.4.4's
ingest table no longer lists v1's `<leader>h` or `<leader>down` — but see the
next paragraph before treating `down` as free: the description catalogue still
binds the arrow chords.)

Free letters in `core` at 2.4.4: `d f h j k o p v z`. Two of those are spoken
for by harness commands (`d`, `p`), one by the model picker (`o`), and one more
— `f` — is **reserved anyway**: the 2.4.4 binary also binds `f`, `down`, `up`,
`left` and `right` in a compiled description catalogue outside the object this
generator parses (`<leader>f` is "Find in session"; the arrows focus panes and
terminals). Those five have no row here because the generator cannot read that
surface yet, so the harness guard carries them as a hand-kept reservation
instead — bind none of them.

<!-- leader-chords-core:begin -->

| Chord | Core keybind |
|---|---|
| `<leader>0` | `session_tab_select_10` |
| `<leader>1` | `session_quick_switch_1`, `session_tab_select_1` |
| `<leader>2` | `session_quick_switch_2`, `session_tab_select_2` |
| `<leader>3` | `session_quick_switch_3`, `session_tab_select_3` |
| `<leader>4` | `session_quick_switch_4`, `session_tab_select_4` |
| `<leader>5` | `session_quick_switch_5`, `session_tab_select_5` |
| `<leader>6` | `session_quick_switch_6`, `session_tab_select_6` |
| `<leader>7` | `session_quick_switch_7`, `session_tab_select_7` |
| `<leader>8` | `session_quick_switch_8`, `session_tab_select_8` |
| `<leader>9` | `session_quick_switch_9`, `session_tab_select_9` |
| `<leader>a` | `agent_list` |
| `<leader>b` | `sidebar_toggle` |
| `<leader>c` | `session_compact` |
| `<leader>e` | `editor_open` |
| `<leader>g` | `session_timeline` |
| `<leader>i` | `prompt_images_view` |
| `<leader>l` | `session_list` |
| `<leader>m` | `model_list` |
| `<leader>n` | `session_new` |
| `<leader>q` | `app_exit`, `session_queued_prompts` |
| `<leader>r` | `messages_redo` |
| `<leader>return` | `prompt_queue` |
| `<leader>s` | `status_view` |
| `<leader>t` | `theme_list` |
| `<leader>u` | `messages_undo` |
| `<leader>w` | `session_tab_close` |
| `<leader>x` | `session_export` |
| `<leader>y` | `messages_copy` |

<!-- leader-chords-core:end -->

Letters free in `core` at 2.4.4: `d f h j k o p v z` — and of those, `f` is
reserved for the catalogue (see above), and `d`/`o`/`p` are harness chords.
What is genuinely available: `h j k v z`.

### Harness-owned chords

All live in `opencode/tui/*/tui.ts` as v2 `ctx.keymap.layer` bindings, never
in a config file's `keybinds` block — see §8 for why, and for why they are
not typed slash commands.

<!-- leader-chords-harness:begin -->

| Chord | Command | Scope |
|---|---|---|
| `<leader>d` | `trust-session.toggle` | this session |
| `<leader>p` | `permission-gate.toggle` | this session |
| `<leader>o` | `model-picker.open` | global |

<!-- leader-chords-harness:end -->


`test/test_opencode_trust_wiring.py` asserts that no plugin binds a chord from
the core table, and that each bound chord appears exactly once above. Those
checks are only as current as the core table, which the generator keeps in step
with the pinned release (see above).

Full default keybind list pulled from `opencode.ai/docs/keybinds`. Verified
against Claude Code's actual shortcuts (corrected from an earlier draft of
this doc, which had `Ctrl+R`/`Ctrl+O` swapped):

- **Claude Code `Ctrl+O`** = transcript/log viewer (verbose tool output,
  thinking tokens). Clean 1:1 in opencode: v1's
  `session_toggle_generic_tool_output` became `session.verbosity.cycle`
  ("Cycle transcript verbosity", unbound by default in v2 — verified in an
  isolated 2.4.4 TUI: each press cycles the transcript between `+ 1 command`
  and the expanded `$ <command>`/output rendering). **Done (2026-12-04,
  mechanism changed for v2)**: v2 ignores `tui.json` whenever a migrated
  `cli.json` exists and, worse, its one-time migration of a `tui.json`
  writes `"keybinds": {}` even when the source carried one — measured both
  ways. So the repo ships no `tui.json`; the binding is merged into the
  user's own `~/.config/opencode/cli.json` by
  `install.py:merge_opencode_cli_config` (set-if-absent — a deliberate user
  binding always wins; the former toolkit `./tui/*.ts` plugin entries are
  removed and every user entry is preserved):
  ```json
  { "keybinds": { "session.verbosity.cycle": "ctrl+o" } }
  ```
  Note v2 re-assigned `ctrl+o` to `open.menu` by default; the explicit
  binding above overrides it (verified — no menu opens).

- **Claude Code `Ctrl+R`** = fuzzy search through past prompt history
  (`Ctrl+S` cycles scope: session/project/all). opencode's `Ctrl+R` is
  `session_rename` by default — genuinely different feature, and **no clean
  opencode equivalent for history *search* exists** (`history_previous`/
  `history_next` on Up/Down only step through recent entries, no fuzzy
  search; confirmed open feature request `anomalyco/opencode#5062`, not
  implemented in core).

  **Decision (2026-07-24): gap accepted, not pursuing.** Considered
  `opencode-history-search` (npm plugin) as a substitute, but it's an
  agent-invoked tool ("search my history for X" in chat), not an inline
  `Ctrl+R`-style popup — different enough interaction model that it's not
  worth installing just to approximate the muscle memory. Revisit if
  opencode ships native history search later.

- **Claude Code `Ctrl+G`** = open external editor. Already matches
  functionally: opencode's `editor_open` is bound to `<leader>e`. Same
  feature, different key — rebind `editor_open` to `ctrl+g` if the muscle
  memory matters more than the leader-key consistency.

- **Leader key** — **decided (2026-07-24): keep default `ctrl+x`, no
  remap needed.** No collision with tmux prefix (`C-a`, confirmed against
  the user's tmux configuration). User wants the leader shortcuts as-is — nothing to
  configure, they already work out of the box. Reference list of what it
  gates (new
  session `<leader>n`, model list `<leader>m`, agent list `<leader>a`,
  sidebar toggle `<leader>b`, session export `<leader>x`, compact
  `<leader>c`, undo/redo `<leader>u`/`<leader>r`, etc.) — Claude Code has no
  leader-key paradigm at all, so this is pure upside: opencode-only
  shortcuts on top of everything else.

Config file (v2): `cli.json` (global: `~/.config/opencode/cli.json`, project:
`.opencode/cli.json`). v1's `tui.json` is read only when no `cli.json`
exists yet — a fresh config migrates it into a `cli.json` once (dropping
its `keybinds`); after that `tui.json` is ignored entirely. Syntax:
`"command.id": "key"`, comma-separated for multiple bindings, array
form also accepted, `"command.id": "none"` or `false` to disable a bind.
Command ids are dotted (`session.verbosity.cycle`), not v1's snake_case;
unknown ids are ignored.

Other keybinds worth knowing about (not necessarily changes, just
awareness — full list in this doc's source research, available on request):
- `messages_undo` / `messages_redo`: `<leader>u` / `<leader>r` — opencode's
  loose analog to Claude Code's double-Esc rewind-to-edit-previous-message,
  though the trigger gesture differs
- `model_cycle_recent`: `f2` — quick model switch
- `session_child_cycle` / `session_child_first`: navigate subagent/session
  tree — no direct Claude Code equivalent (Claude Code doesn't expose this)

---

## 5. Hooks → plugin system (bigger lift, separate decision)

Claude Code hooks (`settings.json` — `SessionStart`, `PreToolUse`,
`PostToolUse`, etc., declarative JSON shelling out to scripts) have **no
declarative equivalent** in opencode. The analog is a TypeScript **plugin**
system.

> **Shape changed in opencode v2.4.4 (2026-12-04).** The bullets and probe
> records below describe the pre-v2 plugin API. Server plugins now
> default-export a Plugin.define definition with an id and a setup function
> from the @opencode/plugin package, and register hooks through the setup
> context's per-domain hook method instead of returning a hooks object. TUI
> plugins are the same Plugin.define shape from @opencode/plugin/tui, and
> need no config entry at all: v2 auto-discovers
> `~/.config/opencode/plugins/<name>/tui.ts` (verified in an isolated
> live-like setup with a migrated cli.json present — the three ported
> plugins load and their slash commands dispatch). The ported files
> under opencode/plugin/, opencode/plugins/, and opencode/tui/*/ follow
> that shape; links.toml maps the TUI sources into the auto-discovery
> directory.

- **Location**: `~/.config/opencode/plugin/*.ts` (global) or
  `.opencode/plugin/*.ts` (project) — or an npm package referenced in config
- **Shape**: an async function receiving `PluginInput` (SDK client, project
  info, project dir, git worktree root, server URL, a Bun shell for running
  commands), returning a hooks object
- **25+ lifecycle events** documented, including `chat.message`,
  `chat.params`, `permission.ask`, `tool.execute.before` /
  `tool.execute.after` — the opencode-vision plugin we already installed
  uses `experimental.chat.messages.transform` as one example of this system
- Two config surfaces exist: hand-written `.ts` files, or npm packages
  declared in `opencode.json`

**Not scoped in this doc**: whether to actually port the SessionStart
backlog-dashboard hook (`work_tracker.py` dashboard render) into an opencode
plugin. That's a real engineering task (TypeScript, not JSON config) and
should be its own decision/backlog item once the keybind/command/agent
parity work above is done and evaluated.

**`tool.execute.after`: ported (2026-08-13) and confirmed live, with a
richer real payload than the SDK's own type comments suggest.** Ported the
Claude Code/Copilot/agy ruff-format-on-edit hook as
`opencode/plugin/ruff-format-on-edit.ts` → `~/.config/opencode/plugin/`
(global, singular `plugin/` — confirmed correct against a stray web source
that claimed plural `plugins/`; `@opencode-ai/plugin`'s own installed
`index.d.ts` was pulled from the npm tarball and checked directly rather
than trusted from docs prose). The hook's exact signature, from that same
`.d.ts`:

```ts
"tool.execute.after"?: (input: {
    tool: string;
    sessionID: string;
    callID: string;
    args: any;
}, output: {
    title: string;
    output: string;
    metadata: any;
}) => Promise<void>;
```

`args` is typed `any` — the SDK doesn't publish built-in tool arg shapes,
so the actual field names came from a diagnostic plugin dumping raw
`input`/`output` to a file, then a real `opencode run --auto` edit and a
real create. Confirmed: the edit tool is named `"edit"`, the create tool
`"write"`, and **both** put the target path at `input.args.filePath`
(edit also carries `oldString`/`newString`; write carries the new file's
content). Runs `ruff format` + `ruff check --fix` via the plugin's `$`
(Bun shell) on any `.py` `filePath`, inside a uv/ruff project (walks up
for `pyproject.toml`). Verified end-to-end: introduced a real formatting
violation, ran a live `opencode run --auto` edit, confirmed the hook
auto-fixed it before the next tool call saw the file.

> **v2 correction (2026-12-04).** In opencode 2.4.4 the `.after` hook
> receives one event object (`event.tool`, `event.input`), the target path is
> `input.path` (relative to `process.cwd()`), not `input.args.filePath`, and
> `write` carries `{path, content}`. `ruff-format-on-edit.ts` resolves the
> path against `process.cwd()`; `test/ruff-format-on-edit.test.ts` covers the
> red-first v2 shape.

---

## 6. Config file location reference

| File | Global | Project |
|---|---|---|
| Main config | `~/.config/opencode/opencode.json` | `opencode.json` in repo root |
| Keybinds/TUI | `~/.config/opencode/cli.json` | `.opencode/cli.json` |
| Commands | `~/.config/opencode/commands/` | `.opencode/commands/` |
| Agents | `~/.config/opencode/agents/` (or inline in `opencode.json`) | inline in project `opencode.json` |
| Plugins | `~/.config/opencode/plugin/` | `.opencode/plugin/` |
| Instructions | `~/.config/opencode/AGENTS.md` (or legacy `~/.claude/CLAUDE.md`) | `AGENTS.md` (or legacy `CLAUDE.md`) |

Global and project configs **merge** (project overrides global on
conflicting keys), same pattern as Claude Code's `~/.claude/settings.json` +
`.claude/settings.json`.

Instruction-file discovery is verified per machine: `harness_discovery_check.py`
probes a new opencode binary in the background on the next Claude Code or
Copilot session start.

---

## 7. Open decisions (need user input before implementing)

1. ~~Which extra permission-mode agents to define beyond Build/Plan~~ —
   **decided: none, 2-state Build/Plan cycle is fine as-is (see §3)**
2. ~~v1 (superseded): bind `session_toggle_generic_tool_output` → `ctrl+o`
   (no conflict, low-risk) — yes/no?~~ **Done: yes — under v2 that action is
   `session.verbosity.cycle`, merged into the user's
   `~/.config/opencode/cli.json` by `install.py:merge_opencode_cli_config`**
   (see §4)
3. ~~Remap the leader key off `ctrl+x`~~ — **decided: no, keep default**
   (no tmux collision, user wants the shortcuts as-is)
4. ~~Scope of command porting~~ — **decided/done: all 6 commands already
   ported, incl. backlog-item (see §2)**
5. ~~Whether to pursue the hooks→plugin port at all right now, or leave
   opencode without dashboard/backlog integration for the time being.~~
   **Decided (2026-07-24): defer the port** (real TypeScript lift, not
   config parity work) — captured as its own backlog item so it survives
   independently of this doc. Revisit when there's a real need or when the
   opencode plugin API stabilizes further.
6. ~~Whether `opencode.jsonc` (the bash permission allowlist, `~/.config/
   opencode/opencode.jsonc`) should be tracked in this repo~~ — **Decided
   (2026-07-24): yes.** It existed only as an untracked local file on the
   machine it was set up on, so pulling this repo to a fresh machine would
   have silently dropped back to per-command permission prompts for
   everything. Pulled into the repo at `opencode/opencode.jsonc` and wired
   into `install.sh` copy-once + drift-check, same pattern as
   `claude/settings.json` (not symlinked — opencode likely rewrites this
   file in place as permissions get approved live, same detach risk
   `settings.json`'s comment warns about).
7. ~~Whether `AGENTS.md` needs a repo-tracked equivalent for the backlog
   "show before start" guidance~~ — **Decided (2026-07-24): no.** Per §1,
   opencode already reads `~/.claude/CLAUDE.md` directly as a legacy
   fallback when no `AGENTS.md` exists — the guidance is already live
   without any extra file. Confirmed no local `AGENTS.md` shadows it on
   this machine.

## 8. Plugins (`opencode/plugin/`)

- **`ruff-format-on-edit.ts`** — auto-formats Python files on `tool.execute.after` for `edit` and `write`.
- **`notify.ts`** — listens to `session.idle` event and dispatches cross-platform desktop toasts with the official OpenCode logo via `~/.agent-toolkit/scripts/notify.py`.
- **`guard-rails.ts`** — delegates to `agent-scripts/guard_rails.py` on `tool.execute.before`; this list previously omitted it despite it being covered in detail in the "Pre-tool guard" section below — see that section for the verified payload shape and the no-warn-channel limitation.

Both directories are scanned: the loader globs `{plugin,plugins}/*.{ts,js}`,
so `opencode/plugin/` (singular) and `opencode/plugins/` (plural) are
equivalent. The official docs list only the plural form; the implementation
accepts either.

### The TUI plugin layer (`opencode/tui/`) — v2 keymap commands

`opencode/tui/trust-session/tui.ts`, `opencode/tui/permission-gate/tui.ts`,
and `opencode/tui/model-picker/tui.ts` are **TUI** plugins, a different layer
from the ones above. Each default-exports the same v2 definition shape as the
server plugins, imported from `@opencode/plugin/tui`:

```ts
export const PermissionGate = Plugin.define({
  id: "permission-gate-tui",
  setup(ctx) {
    ctx.keymap.layer(() => ({
      mode: "global",
      commands: [{ id, title, group, bind, palette: true, slash: { name }, run }],
      bindings: [id],
    }))
  },
})
```

- `mode: "global"` is required. The default `base` mode made the command
  invisible to the palette and slash registry in an isolated probe ("No
  matching commands"); `global` reaches both from the home screen and a
  session.
- **Loading needs no config entry.** v2 auto-discovers
  `~/.config/opencode/plugins/<name>/tui.ts`; links.toml installs each
  `opencode/tui/<name>/tui.ts` there. This was verified in a live-like
  isolated setup (a copy of the real migrated `cli.json`, whose stale
  `./tui/*.ts` file entries v2 skips): all three plugins load and their
  slash commands dispatch with zero cli.json plugin entries. The repo ships
  no `tui.json` — v2 ignores it whenever a migrated `cli.json` exists, and
  its one-time migration of a `tui.json` drops `keybinds` (a source that
  carried one still migrated to `"keybinds": {}`), so a shipped `tui.json`
  is dead weight at best and a fresh machine's migration trap at worst. (A
  bare
  `.ts` file path in a config `plugins` array is skipped with a warning in
  v2; entries must name directories.)
- `ctx.ui.toast.show({ title, message, variant })` replaces v1's
  `api.ui.toast(...)`.
- `ctx.ui.router.current()` returns the active route; the session id is on a
  `{ type: "session", sessionID }` route. In v2 the hook payload always
  carries `sessionID`, so the TUI toggle only has to handle the "no session
  open" case.
- `ctx.keymap.layer` with `mode: "global"` registers real palette and typed
  slash entries in an isolated v2 probe: typing the slash name and pressing
  enter dispatched the command (v1's overlay-only `slashName` did not).

The supported invocations are:

<!-- cheatsheet-chords:begin -->

| What you want | How |
|---|---|
| Trust mode for this session | `<leader>d` |
| Permission gate for this session | `<leader>p` |
| Model comparison overlay | `<leader>o` |
| Any, discovered | `ctrl+p`, then search `trust` / `permission` / `model` |
| Any, by typing | `/trust-session`, `/permission-gate`, `/model-info`, then enter |

<!-- cheatsheet-chords:end -->

This is distinct from `opencode/command/*.md`, which are prompt templates sent
to the model: typing one of those and pressing enter dispatches a prompt, not
a TUI command.

**Why these are not `command/*.md` files.** A command body becomes a
prompt template sent to the LLM, and the documented placeholders
(`$ARGUMENTS`, `$1`…`$n`, ``!`shell` ``, `@file`) include **no session-ID
substitution**. Trust state is per-session by design, so a command file could
not address the right session; it would also cost a full model round-trip to
flip a boolean and would pollute session context. Hence a TUI plugin.

**Known gap:** whether `cli.json`'s `keybinds` block accepts a *plugin*
command id (so a user could rebind these without editing the repo) is
unverified. The `ctrl+o` precedent above binds a *core* name
(`session.verbosity.cycle`), which is not evidence either way. Until
that is demonstrated, do not document an override path here.

### Applying model/variant changes to a live TUI (2026-09-24 probe)

OpenCode `1.18.32` was tested in an isolated tmux TUI with
`XDG_CONFIG_HOME`, `XDG_DATA_HOME`, and `XDG_STATE_HOME` under `/tmp`; the
scratch project was empty and the production configuration was not modified.
A temporary TUI plugin exposed the public plugin client/keymap APIs and wrote
only synthetic probe events to `/tmp`.

| Candidate | Observed result | Did the next prompt use the target? |
|---|---|---|
| Positive control: `client.tui.openModels()` followed by selecting `MiMo-V2.6-Flash` in the built-in dialog | The dialog opened; the TUI footer changed to `MiMo-V2.6-Flash`; the next prompt logged provider `opencode`, model `mimo-v2.6-flash-free` | **Yes** |
| `client.v2.session.switchModel({model: {providerID: "opencode-go", id: "deepseek-v4-flash"}})` | Returned an empty successful result and changed the SQLite session row to `deepseek-v4-flash` | **No** — the next prompt still logged `opencode-go/qwen3.7-plus` |
| The same `switchModel` call followed by `api.route.navigate("home")`, then back to the session | Route navigation completed in the same TUI process | **No** — the next prompt still used `opencode-go/qwen3.7-plus` |
| `client.tui.executeCommand({command: "/tui/open-models"})`, plus richer `args` and `model` fields | Each request returned transport success (`true`), but no model dialog opened and the TUI selection did not change | **No** — the next prompt still used `opencode-go/qwen3.7-plus` |
| `api.keymap.dispatchCommand("command.model.choose", ...)` and `command.model.variant.cycle`, with object/string/array argument shapes | Dispatch calls returned normally, but the arguments did not produce a visible model change; a subsequent prompt still used `opencode-go/qwen3.7-plus` | **No** |
| `api.kv.set("model-apply-probe", modelRef)` / `kv.get` | The value round-tripped through the plugin KV store, but no TUI selection changed and the next prompt still used the old model | **No** |

The SQLite row and the TUI's runtime model therefore diverged after
`switchModel`: server-side persistence is real, but it does not update the
live prompt store. Route re-entry does not repair that divergence. The
`executeCommand` transport also treats unknown/rich fields as a successful
request without proving command execution.

**Verdict:** no supported plugin apply mechanism was found. The stable
compatibility path is a read-only comparison overlay followed by
`client.tui.openModels()` (or the built-in `/models` dialog) for the actual
selection. `api.keymap` and `api.kv` are useful plugin surfaces, but neither
provided a model-apply contract in `1.18.32`; undocumented command argument
shapes are not safe to depend on. Model-variant application remains
**untested**: the variant-cycle dispatch path was probed, but no positive
live variant selection was established, so variant support must not be
inferred from model switching.

**v2 re-probe (2026-12-04).** The v2 client exposes
`session.switchModel({ sessionID, model: { id, providerID, variant? } })`, and
`client.tui.openModels()` no longer exists. The port calls `switchModel`
directly, and the switch **applies for real**: in an isolated v2 TUI probe
(fake provider, two models), selecting the second model from the overlay
produced both the plugin's "Switched session model" toast and opencode's own
"Switched model" toast, the footer changed from "Fake Model" to "Fake Model
Two", and the next completion request hit the provider with
`model: fake-model-2` in the request body. The v1 gap above did not
reappear under v2.

## Sources

- https://opencode.ai/docs/keybinds/
- https://opencode.ai/docs/agents/
- https://opencode.ai/docs/permissions/
- https://opencode.ai/docs/config/
- https://opencode.ai/docs/rules/
- https://opencode.ai/docs/commands/
- https://opencode.ai/docs/cli/
- https://opencode.ai/docs/plugins/ — plugin file shape, global location; does **not** document `tool.execute.after`'s field-level schema or built-in tool arg shapes (`args` is untyped in its own examples)
- `@opencode-ai/plugin` npm package at `1.18.35`, `dist/index.d.ts` (the v1 SDK, pulled straight from the registry tarball rather than trusted from docs prose; it was the installed CLI's version when this was measured, and is no longer pinned — the v2 port imports `@opencode/plugin`, and `@opencode-ai/plugin` was dropped from `opencode/package.json`) — ground truth for `tool.execute.after`'s exact signature (`input.tool`/`sessionID`/`callID`/`args`, `output.title`/`output`/`metadata`)
- Live probe (2026-08-13): a diagnostic `tool.execute.after` plugin dumping raw `input`/`output` to a file, wired at `~/.config/opencode/plugin/zz-probe.ts`, run against a real `opencode run --auto` edit and a real create → confirmed built-in tool names (`edit`, `write`) and their shared file-path arg key (`args.filePath`), none of which the SDK types or docs page publish

## Pre-tool guard (`tool.execute.before`)

`opencode/plugin/guard-rails.ts` delegates to
`agent-scripts/guard_rails.py`, the same script all five harnesses call.

**Verified live 2026-09-01**, in a throwaway repo with a throwaway backlog
store (`GUARD_RAILS_STORE`): the write was denied and the reason reached the
model verbatim, which quoted it back in full.

Payload shape, confirmed by a diagnostic hook rather than from docs:

    input  = {tool, sessionID, callID}
    output = {args: {filePath, content}}

so the arguments are on the **second** parameter for `.before`, unlike
`.after` (see the ruff plugin's own note). A plugin blocks by **throwing an
Error**; the thrown message is what the model sees.

**opencode has no warn channel.** `tool.execute.before` can throw or return,
with nothing in between. The stale-worktree-base warning is therefore *not*
surfaced on this harness — a `warn` verdict degrades to a silent allow. This
is a real gap, not an oversight: Claude Code has `additionalContext`, Pi has
`ctx.ui.notify`, agy can return `decision: allow` with a `reason`, and
opencode has no equivalent — same as Copilot, which also honours only the
hook's exit code and surfaces no reason at all (see
`copilot/CLAUDE_CODE_PARITY.md`'s "Copilot honours the exit code only"
finding). Codex isn't part of this comparison: this repo provisions no
`guard_rails.py` hook for it at all.

**Bash-family payload, confirmed live 2026-09-01** the same way (a
throwaway `tool.execute.before` plugin dumping raw `input`/`output`, run
against a real `opencode run --auto` bash call):

    input  = {tool: "bash", sessionID, callID}
    output = {args: {command}}

No `cwd` field, same as the write-family payload — the guard-rails plugin
uses `process.cwd()` for the bash-family call.

**v2 payload (2026-12-04, opencode 2.4.4).** Re-measured with an isolated
OpenAI-compatible provider and a proof-logging plugin:

    shell  -> event.input = {command}
    write  -> event.input = {path, content}
    edit   -> event.input = {path, oldString, newString}

The tool is named `shell`, not `bash`. `path` is relative to the session
directory, which the in-process plugin sees as `process.cwd()`; the plugin
resolves it to an absolute path before calling `guard_rails.py --path/--cwd`,
because the Python guard runs in a different process. The v1 `filePath` field
is not present in v2. Blocking is still "throw an Error in `execute.before`",
and the permission action for the shell tool is `"shell"` (a config
`permission.bash` key does not match it).

## `grounded_adversary` permission boundaries (v2.4.4)

`grounded_adversary` uses an ordered `"*": "deny"` allowlist in
`opencode/opencode.jsonc`, and `llm_backends.isolated_command_env` injects the
equivalent `agents.grounded_adversary.permissions` literal into
`OPENCODE_CONFIG_CONTENT` (passed via subprocess `env` replacing any inherited
value, paired with `--standalone`). Verified limitations of OpenCode v2.4.4 under
this setup:

- `GrepTool` enforces `external_directory` on directory/traversal `path` inputs
  (blocking `.local`, sibling directories, and `/etc`), but evaluates `"grep"`
  permission on the search pattern rather than filename rules. The grounded
  containment wrapper redacts `.env*`/`*.env` files in the reviewed workspace,
  so grep finds no contents there even when the tool itself is allowed.
- `read` enforces `external_directory` against the requested path string rather
  than resolving symlinks inside the target directory that point outward.
- Enterprise managed settings load after inline `OPENCODE_CONFIG_CONTENT`; post-run
  `_raise_on_tool_use(..., allowed_tools={"read", "grep", "glob"})` remains
  enforced to catch any unexpected tool execution.
