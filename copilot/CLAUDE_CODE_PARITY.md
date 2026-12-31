# GitHub Copilot CLI → Claude Code parity notes

Goal: make the GitHub Copilot CLI harness feel like Claude Code for this
workflow — same shared instructions, same skills, same
backlog/pending-items/git conventions, plus the one Copilot-only affordance
Claude Code also has but agy/opencode lack: a real `SessionStart` hook.
Compiled 2026-07-28 from the official Copilot CLI docs at
`docs.github.com/copilot/how-tos/copilot-cli/...` (specifically the *Adding
agent skills*, *Using hooks*, *Adding custom instructions*, and *Invoking
custom agents* pages), cross-checked against the installed CLI's own
`--help`/`help commands`/`help config`/`skill --help`/`skill list` and a
live end-to-end invocation probe.

---

## 1. Confirmed facts (docs + installed CLI cross-checked)

All claims in this section are corroborated by both the official docs and
the locally-installed CLI surface, except where noted.

- **Global rules file (CLAUDE.md-equivalent): `~/.copilot/copilot-instructions.md`.**
  Official docs (*Adding custom instructions*): "`$HOME/.copilot/copilot-instructions.md`
  — User-level instructions that apply across repositories." `links.toml`
  symlinks `claude/CORE_INSTRUCTIONS.md` straight to this path. Always
  active, no frontmatter.
  - The same docs page also auto-discovers `AGENTS.md`, `CLAUDE.md`, and
    `GEMINI.md` "in the standard locations" (repo root → cwd walk), so
    workspace-level rule files in any of those three names work natively —
    no port needed. There is additionally `COPILOT_CUSTOM_INSTRUCTIONS_DIRS`
    (env var) for extra load roots, and `/instructions` (interactive slash
    command) to view/toggle discovered files live. Neither is wired by this
    repo (mirrors the repo's stance on per-project `CLAUDE.md` everywhere
    else — personal global tooling, not per-project).
  - The custom-instructions docs also describe path-specific modular
    files (`~/.copilot/instructions/**/*.instructions.md` and
    `.github/instructions/**/*.instructions.md`) with an `applyTo` glob in
    frontmatter. Not used by this repo today; noting for awareness.

- **Personal skills path: `~/.copilot/skills/<name>/SKILL.md`.** Official
  docs (*Adding agent skills*): "For **personal skills**, shared across
  projects, create a `~/.copilot/skills` or `~/.agents/skills` directory in
  your local home directory." Each skill lives in its own subdirectory
  (lowercase, hyphenated), and the skill file **must** be named `SKILL.md`.
  The `copilot/skills/*` entries in `links.toml` symlink each of the 7
  `SKILL.md` files into this path; `install.py`'s symlink handling does
  `mkdir -p "$(dirname "$dst")"` and so creates the per-skill parent dir
  automatically — no separate directory-wiring step, no gap in the install
  flow. `COPILOT_HOME` overrides
  `~/.copilot` for both instructions and hooks (not set on this machine).

- **Skill frontmatter**: `name` + `description` (both required), plus an
  optional `license` field. Permissions are governed separately by an
  **`allowed-tools`** field (e.g. `allowed-tools: shell`) that pre-approves
  tools the skill can use without per-call confirmation. Per the docs'
  security warning, `shell`/`bash` should only be pre-approved for fully
  trusted skills — this repo's skills use
  `allowed-tools: shell(copilot-work-python:*)`, which pre-approves only the
  bounded launcher, except `foreman`, which keeps `allowed-tools: shell` for
  `copilot-foreman`'s suites, evidence commands and herdr calls (section 8).
  All are self-authored and reviewed. This is one field richer than agy
  (which has no `allowed-tools` equivalent).

  The field also takes `--allow-tool` patterns, alone or as a YAML list
  (probed 2026-12-21, CLI 1.0.128: scratch skills typed as `/<name>`, a fresh
  interactive session each, prompts read from `permission.requested`):

  | `allowed-tools` | `python3 -c …` | `node -e …` | `git tag …` | `python3 <script> --help` |
  |---|---|---|---|---|
  | absent | prompt | prompt | prompt | prompt |
  | `shell` | runs | runs | runs | runs |
  | `shell(python3:*)` | runs | prompt | prompt | runs |
  | `["shell(python3:*)", "shell(git:*)"]` | runs | prompt | runs | runs |
  | `shell(python3 <script>:*)` | prompt | prompt | prompt | prompt |

  So a grant can name a command but not one script. For a user-typed
  `/<name>` skill, the 2026-12-21 `shell` grant outlasted the skill's own turn
  (§8's assisted-mode probe); the 2026-12-24 narrow-grant probe tested only
  commands in the skill's own turn (see section 8). By contrast, in a
  2026-12-24 CLI 1.0.128 session, agent-invoked `backlog-item` and `spec`
  (`skill.invoked`, `trigger: agent-invoked`, `allowedTools: ['shell']`) still
  raised `permission.requested` on later shell commands. In headless `-p`
  runs no grant took effect, not even `shell`, for a project or a personal
  skill: use `--allow-tool` there.

- **Skill invocation model: BOTH model-decision-activated AND user-typed.**
  Per the *Adding agent skills* page ("Using agent skills"): "When
  performing tasks, Copilot will decide when to use your skills based on
  your prompt and the skill's description." **And** separately: "To tell
  Copilot to use a specific skill, include the skill name in your prompt,
  preceded by a forward slash. For example, if you have a skill named
  'frontend-design' you could use a prompt such as: `Use the /frontend-design
  skill to ...`." So `/dashboard` (or `/grill-me`, `/standup`, etc.) **is**
  a valid user-typed invocation gesture — same muscle memory as Claude
  Code's slash commands. See §3 for the prior misreading and the
  reconciliation.

- **SessionStart hook: supported and live.** Official docs (*Using hooks*,
  "Creating a user-level hook"): hook files live at `~/.copilot/hooks/`
  (or `$COPILOT_HOME/hooks/`) as `NAME.json` with `{version:1, hooks:{
  <event>: [...]}}` schema; supported events are `sessionStart`,
  `sessionEnd`, `userPromptSubmitted`, `preToolUse`, `postToolUse`,
  `errorOccurred`, `agentStop`. Each handler has `type: "command"`, a
  shell (`bash` for Linux/macOS, optional `powershell` for Windows), a
  `cwd`, optional `env`, and a `timeoutSec` (default 30). `copilot help
  config` corroborates (`hooks` keyed by event name, same schema as
  `.github/hooks/*.json`; `disableAllHooks` global toggle).
   This repo wires hooks under `copilot/hooks/` (symlinked to
   `~/.copilot/hooks/` via `links.toml` gated `platform = "mac"` / `"linux"`):
   - `session-start.json` running `work_tracker.py render` + `bundle_drift_check.py`
     on session start.
   - `post-tool-use.json` for tool tracking.
   - `agent-stop.json` on `agentStop` running `~/.agent-toolkit/scripts/notify.py --harness Copilot`
     for desktop toast notifications with GitHub Copilot branding.
   Note that `dashboard`'s Copilot version correctly flags this in its
   description, so the SKILL is not re-run unprompted by the user's "status"
   phrasing once the hook has surfaced the backlog.

- **Non-interactive print mode**: `copilot -p "<prompt>"` (alias
  `--prompt`) with `--allow-all-tools` / `--allow-all`/`--yolo`, or scoped
  `--allow-tool` rules, for permission scope: a request no rule allows is
  denied, not prompted (2026-12-18 re-probe, §8). `--allow-all-paths` is a
  separate path-access approval: without it a bare `copilot -p` (no rooted
  `--add-dir` grants — the other way `copilot-work` covers the toolkit, §6)
  can deny reading a file or running a script outside the working folder
  ("Denied, no one to approve read path" / "shell path", confirmed live
  2026-12-15: both denied without the flag, both allowed with it; a plain
  shell `head` of the same file was once allowed without it). Confirmed via
  `copilot --help`. Used for the live invocation probe in §3.

- **Custom agents/subagents location: `~/.copilot/agents/` (personal) or
  `.github/agents/`, `.github-private/agents/` (repo/org/enterprise).**
  Per *Invoking custom agents*. Built-in custom agents are `Explore`,
  `Task`, `General-purpose`, `Code-review` (names that map roughly to
  opencode's `explore`/`general` built-ins and Claude Code's same-named
  tier). Invocable via `/agent`, via natural-language mention ("Use the
  refactoring agent to..."), or via `copilot --agent=<name> --prompt
  "..."`. Not directly relevant to this item (this repo doesn't ship
  custom agents) but documented for cross-harness parity awareness.

- **MCP defaults: `~/.copilot/mcp-config.json`** (or
  `$COPILOT_HOME/mcp-config.json`). Copilot CLI ships with the GitHub MCP
  server pre-configured (enabling PR/issue ops from the CLI). Not touched
  by this repo; this repo doesn't manage MCP server config for any
  harness today.

---

## 2. Skills — ported (`copilot/skills/`)

All 7 (`backlog-item`, `dashboard`, `grill-me`, `make-skill`,
`adversarial-review`, `spec`, `standup`) live in the repo at
`copilot/skills/<name>/SKILL.md` and are symlinked into
`~/.copilot/skills/<name>/SKILL.md` by the `copilot/skills/*` entries in
`links.toml`.

**Update, 2026-09-18:** `copilot/skills/` now has 12, not 7 — the 5 added
since this section was last written are `analyze-sessions`, `recap`,
`refresh-guidance`, `to-tickets`, and `swarm` (all generated the same as
the original 7, via `agent-scripts/gen_skills.py` from
`templates/*.tmpl`). `swarm` is the one skill this repo restricts to
Claude Code and Copilot only (no Claude Code equivalent to port from,
since it's Copilot-and-Claude-specific) — its actual orchestration logic
is hand-authored in `copilot/extensions/swarm/`, built from
`pi/extensions/swarm-lib/` by `scripts/build-copilot-swarm.sh`; only the
`SKILL.md` wrapper is generated. The verification narrative below
covers only the original 7; the 5 newer ones haven't had an equivalent
live-CLI recheck logged here yet.

**Update, 2026-12-04:** `swarm`, its `copilot/extensions/swarm/` plugin and
the build script were removed outright; the foreman (`copilot/skills/foreman/`)
is how backlog items reach workers now. Mentions of swarm below are history.

`backlog-item` orchestrates `grill-me`/`adversarial-review`/`spec`
via mid-skill delegation (see the 2026-08-03 finding in section 3 below,
verified the same day `backlog-item` was added — `spec` was added later,
2026-08-12, and follows the same delegation shape). The other 5 (excluding
`spec`) were verified 2026-07-28. Re-checked 2026-08-13 on CLI 1.0.79:
`copilot skill list` shows all 7 under "Personal skills", a
`copilot -p "/dashboard" --allow-all-tools` slash probe rendered the
dashboard, and the sessionStart hook was confirmed dispatching (a marker
hook in the same `~/.copilot/hooks/` directory with the same schema fired,
and the real hook's `dev_status.py render` output appears in the session
log at startup). Earlier end-to-end probe
(`copilot -p "<activate dashboard; run dev_status.py render; show stdout
verbatim>" --allow-all-tools`) produced a visible `skill(dashboard)`
tool-call step in the run log followed by the dashboard verbatim.

The `make-skill` skill's own step-3 documents the scoped manual fix for
single-skill drift on a stale machine (the `ln -s <src> <dst>` one-liner),
so when a machine's live state lags the repo (e.g. a skill added after that
machine's last `install.sh` run), the procedure for catching it up without
re-running the full personal-profile pipeline is already self-documenting.

---

## 3. Verification results (probed 2026-07-28)

Resolved against the official Copilot CLI docs (linked inline below) and a
**live end-to-end invocation probe** (`copilot -p` → activate dashboard),
which produced a `skill(dashboard)` tool call followed by the rendered
backlog verbatim.

- **User-typed skill invocation EXISTS — `/dashboard` is a valid gesture.**
  Per *Adding agent skills* ("Using agent skills" section), Copilot
  supports BOTH model-decision activation ("Copilot will decide when to use
  your skills based on your prompt and the skill's description") AND an
  explicit user-typed **"skill name in your prompt, preceded by a forward
  slash"** — i.e. `/dashboard`, `/grill-me`, `/standup`, etc. work as
  invocation gestures, same as Claude Code's slash commands.
  This corrects an earlier draft of this doc which conflated the
  management-only `/skills` (plural) command with skill invocation; `/skills`
  is purely the management surface (`list`, `add`, `reload`, `info`,
  `remove`), while `/<skill-name>` in a prompt is the actual invocation.
  Crossed via the docs and corroborated by the live probe below (the prompt
  used a skill-name reference and Copilot invoked `skill(dashboard)` as a
  tool call). **Copilot CLI is therefore the closest peer in invocation UX
  to Claude Code among all the harnesses on this machine**: same `/x`
  gesture, same model-decision fallback when not slash-invoked. agy (no
  skill subcommand, no slash-invocation) and opencode (commands but not
  slash-invoked skills in the same way) are weaker here.
  Management surface in detail (`copilot skill --help` + docs:
  `/skills`/`/skills <sub>` interactive): `/skills list` (also `copilot
  skill list` non-interactively), `/skills reload` (after edits), `/skills
  info <name>` (incl. location), `/skills add <dir|url|file>` (also
  `copilot skill add`), `/skills remove <dir>` (also `copilot skill remove`
  for direct-added, not plugin-bundled, skills); `/skills` (bare) opens the
  interactive enable/disable toggle.

- **SessionStart hook: confirmed, and live.** Per *Using hooks*
  ("Creating a user-level hook") and corroborated by `copilot help config`:
  hook files at `~/.copilot/hooks/*.json`, schema `{"version":1,
  "hooks":{"<event>":[...]}}`, supported events `sessionStart` /
  `sessionEnd` / `userPromptSubmitted` / `preToolUse` / `postToolUse` /
   `errorOccurred` / `agentStop`. `copilot/hooks/session-start.json` is
   symlinked into `~/.copilot/hooks/session-start.json` (via `links.toml`,
   macOS/Linux only)
   and runs `work_tracker.py render` + `bundle_drift_check.py` automatically
  at session open — the auto-render dashboard affordance agy and opencode
  can't replicate (agy's `hooks.md` lists only `PreToolUse`/`PostToolUse`/
  `PreInvocation`/`PostInvocation`/`Stop` — no `SessionStart`; opencode
  would need a TypeScript plugin for the same effect). `dashboard`'s
  Copilot version correctly notes the SessionStart hook covers auto-render,
  so the skill should not be re-run unprompted — Claude-Code-equivalent
  behavior preserved. Other Copilot hook events not wired here
  (`userPromptSubmitted`, `preToolUse`, etc.) are available if future
  items need them (e.g. permission gating, prompt logging); not used today.

- **`postToolUse` wired and confirmed live (2026-08-13); `toolArgs` is a
  JSON-encoded string, not a nested object as the official schema page
  implies.** `copilot/hooks/post-tool-use.json` ports the Claude
  Code/agy ruff-format-on-edit hook: matcher `create|edit`, runs `ruff
  format` + `ruff check --fix` on any `.py` file touched, inside a
  uv/ruff project. The docs page for this hook (*Post-tool use hook*,
  `copilot-sdk/use-hooks/`) shows `toolArgs` as a plain object in its
  example (`"toolArgs": {"path": "..."}`). A live probe (a diagnostic
  hook dumping raw stdin, then a real `copilot -p` edit and a real
  `copilot -p` file-create) captured the actual payload:
  `"toolArgs":"{\"path\":\"...\",\"old_str\":\"...\",\"new_str\":\"...\"}"`
  — `toolArgs` is a *string* holding JSON, so extraction needs a double
  parse: `.toolArgs | fromjson | .path`, not `.toolArgs.path`. Confirmed
  for both `edit` (`old_str`/`new_str` keys) and `create` (`file_text`
  key) — both use the same `path` key for the target file. Verified
  end-to-end: introduced a real formatting violation, ran a live
  `copilot -p` edit, confirmed the hook auto-fixed it before the next
  tool call saw the file.

- **Interactive question surface versus `copilot -p`.** A 2026-12-05/07
  herdr-worker drill on Copilot CLI 1.0.120 confirmed that an interactive
  worker can call `ask_user` and show a structured choice picker. herdr
  reports the worker blocked while that call is open; `herdr agent prompt`
  is refused until the question is cancelled. The worker's `events.jsonl`
  records the `tool.execution_start` arguments (including
  `requestedSchema`) and the matching `tool.execution_complete` with
  `elicitation_action`. Sending Escape recorded cancellation, after which
  `herdr agent prompt` delivered the operator's decision. Foreman's
  `herdr_queue_runner.py answer` follows that event-based path and does not
  parse Copilot's rendered screen text. The observed gate picker defaulted to
  No; the foreman must choose the affirmative schema value explicitly rather
  than trust the cursor or press Enter blindly.

  The drill also observed herdr report `idle` while the pane still showed
  active work, so status alone is not proof that the worker is ready for a
  prompt. A Copilot `--model auto` footer showed the routed model
  `gpt-6-luna`, while the review command omitted `--author-model` and reported
  the author family unknown. This item does not change automatic model-family
  exclusion behavior; pass the observed model to `review-diff` when known.

  This observation is specific to the interactive herdr worker and does not
  establish that `copilot -p` skills can call `ask_user`. The 2026-08-19
  `copilot -p` probe (CLI 1.0.80) still produced a plain-text question and no
  tool call (`toolRequests: []`) both with and without custom instructions.
  The official *Adding agent skills* docs also only document `shell`/`bash`
  as tools a skill can request. Keep the two invocation modes distinct; do
  not generalize the worker picker to headless `-p` skill prompts, or change
  `harness_spec.py`'s empty `structured_choice` capability for Copilot.

- **Mid-skill delegation works (2026-08-03 finding).** A throwaway
  `~/.copilot/skills/zz-probe-delegation/SKILL.md` whose body said "now use
  the dashboard skill" produced `skill(zz-probe-delegation)` →
  `skill(dashboard)` → the real `dev_status.py render` output, when run via
  `copilot -p "run the zz-probe-delegation skill" --allow-all-tools`
  (probe skill deleted after the run). This proves an instruction embedded
  in one skill's own body can trigger a second skill's activation mid-run —
  not just user-prompt-triggered activation, which was the only thing
  previously confirmed above. This is what makes `backlog-item`'s
  delegation to `grill-me`/`adversarial-review` (section 2) viable as a ported
  skill rather than requiring the user to invoke each step by hand.

---

## 4. Install state / drift note

Live `~/.copilot/skills/` was found to be missing `dashboard/` entirely
during this verification (the other 4 skills were correctly symlinked at
the `SKILL.md` level). Root cause is drift-by-rename across machines,
**not a gap in install.sh**: the `status → dashboard` rename
(commit `68bf726`) changed the symlink target path in install.sh from
`~/.copilot/skills/status/SKILL.md` to
`~/.copilot/skills/dashboard/SKILL.md`, so a machine last provisioned
before that commit has neither the new dashboard symlink nor its parent
dir. The `symlink()` helper (in the pre-Python install.sh at the time; now
install.py) makes the destination's parent dir as needed,
so a fresh `install.sh --harness=copilot` run
creates the dir + symlink cleanly; no installer fix is warranted. The
scoped manual fix `mkdir -p ~/.copilot/skills/dashboard && ln -s
copilot/skills/dashboard/SKILL.md
~/.copilot/skills/dashboard/SKILL.md` was applied to this machine and
verified via `copilot skill list` (dashboard now listed) plus the live
invocation probe in §3. An orphaned `~/.copilot/skills/status/` from the
pre-rename provisioning, if present on a stale machine, is harmless
leftover — delete whenever; install.sh is additive-only and won't clean
it up automatically.

---

## 5. Native multi-agent / remote-session capabilities (2026-09-24, CLI 1.0.88)

Verified directly against an installed `@github/copilot` 1.0.88 (`copilot
--help`, `copilot help commands`, `copilot help environment`) — not from
docs or web summaries, which for `--fleet` specifically turned out to
disagree with each other on details this section doesn't repeat until
they're independently confirmed. Copilot CLI did not have these
capabilities when the original swarm-parity work in this file was done;
they're new since. This section is a capability inventory only — it does
not conclude whether any of it should replace or simplify this repo's own
`copilot/extensions/swarm/` plugin (see `AGENTS.md`'s "swarm remains
intentionally restricted" note and section 2 above); that's a design
decision for later, not implied by anything below.

- **`--fleet`** (top-level flag): "Run the prompt in fleet mode (parallel
  subagent orchestration); combine with `-i`, `-p`, or piped stdin" —
  confirmed non-interactive-capable (works with `-p`), so it's scriptable.
  Interactive form is `/fleet`.
- **`/subagents`**: configure default and per-agent subagent models.
- **`/worktree`** / **`/move`**: native git-worktree-per-session creation,
  tied directly to starting a new conversation in the new worktree.
- **`--remote`** / **`--connect [<sessionId>]`** / **`/remote`**: "remote
  control of your session from GitHub web and mobile, **or directly with
  another CLI**" / "Connect directly to a remote session." This is the
  closest native analog to what `herdr` gives this repo
  for Copilot specifically (Pi has no equivalent, native or otherwise, so
  herdr can't be replaced wholesale on this basis alone).
- `COPILOT_MULTIPLEXER` env var literally recognizes `"herdr"` as a named
  value alongside `"tmux"`/`"none"` — Copilot CLI has first-party awareness
  of the multiplexer this repo's swarm tooling runs on.

### Live probe (2026-09-24, CLI 1.0.88)

An isolated scratch repository was run with `COPILOT_HOME` set to a temporary
directory plus `--no-custom-instructions --disable-builtin-mcps
--no-auto-update`. A real `--fleet -p` prompt launched two named,
overlapping general-purpose agents. Each created a marker containing its
absolute path, `git rev-parse --show-toplevel`, and `git rev-parse
--git-common-dir`; both markers resolved to the same scratch checkout and the
same `.git` directory. `git worktree list` showed no additional worktree.
This demonstrates parallel in-session agents in the tested mode, not
worktree isolation; it does not rule out a different behavior for other fleet
prompts or modes.

### Live `--remote`/`--connect` receipt probe (2026-09-24)

The authorized probe used CLI 1.0.88 in a throwaway git repository containing
only an empty `README.md`, with a temporary `COPILOT_HOME`, disabled custom
instructions/built-in MCPs/auto-update, and no real session identifier. A
target CLI was started with `--remote` in a PTY. A second CLI connected with
`--connect --allow-all-tools --output-format json` and submitted the unique
prompt `Respond with exactly CONNECTED_RECEIPT_PROBE`.

The connecting CLI exited 0 and emitted a machine-readable JSONL event stream.
The observed sequence was:

1. `user.message` with `delivery: "idle"` and a fresh `messageId`;
2. `assistant.turn_start` for `turnId: "0"` and the same `interactionId`;
3. `assistant.message_start` and streamed `assistant.message_delta` events;
4. `assistant.message` containing the exact synthetic marker;
5. `assistant.turn_end` for `turnId: "0"`;
6. `assistant.idle`, followed by a successful `result` with `exitCode: 0`.

This is direct evidence that, for this idle-session run, the driving CLI can
observe prompt submission, target-turn start, the target response, and a
terminal turn event. It is stronger than a successful flag parse because the
target returned the unique marker, and the event stream carried correlated
message/interaction/turn identifiers. It remains an observation of CLI 1.0.88,
not a documented delivery guarantee: busy-session queuing, interruption,
disconnect/reconnect recovery, and remote-session revocation were not tested.
The JSONL output is usable by an automation layer, but event semantics beyond
this observed sequence are not established.

The result does **not** justify replacing herdr's worker orchestration. Herdr
still owns worker identity, worktree selection and isolation, backlog queue
state, scheduling/concurrency policy, lifecycle and crash reporting,
resumability/cleanup, and support for Pi and other non-Copilot workers.
`--connect` is a candidate Copilot-specific prompt transport and receipt
source for a separate implementation experiment; until busy and failure
semantics are characterized, the existing herdr submission and acknowledgement
path remains the supported worker protocol.

The initial repository baseline run failed
`test_bare_repo_is_detected_and_allowed` and
`TestInspectItemWorktrees.test_submodule_path_is_skipped` because Copilot's
shell environment injected `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_*`/
`GIT_CONFIG_VALUE_*` (`safe.bareRepository=explicit`, among other settings).
Both passed when those injected variables were removed; this is a harness
environment artifact, not a repository baseline failure.

What this section does **not** establish: whether `--fleet` subagents get
isolated git worktrees outside the tested prompt/mode, and whether `--fleet`'s
task-decomposition model could substitute for `work_tracker.py`'s
backlog-queue scheduling, `worker_safe`/`serial_safe` classification, or
resumable run-ids — `--fleet` has no visible concept of any of those; it
decomposes one prompt inside one session, which is a different shape from
this repo's swarm (independently spawned, worktree-isolated, cross-machine
worker *processes*, not in-session subagents).

## 6. Work-alias path grants (2026-12-08)

Operator decision: `copilot-work` grants `--add-dir` roots for
`~/.agent-toolkit` and for the checkout that
`~/.agent-toolkit/scripts/work_tracker.py` resolves into (the backlog CLI's
link, `dev_status.py` before release-9; re-anchored so the grant survives the
old name's removal). It does **not** use
`--allow-all-paths`. This closes the headless failure where a skill command
run from another cwd was refused at `~/.agent-toolkit/scripts/work_tracker.py`
with no approver: `--allow-tool` pre-approves command execution, not file
paths. The work alias keeps its three `--allow-tool` lines unchanged; the
grants are a prefix built at shell-load time in a zsh-only block. Re-source
the shell after `install.sh` re-points the symlink, since the root is resolved
once per source. Bash parses the file and keeps the legacy alias (without
path grants) because `README.md` also sources the wrapper from `~/.bashrc`;
the headless grant is zsh behavior. `AGENT_TOOLKIT_HOME` relocation and an
anchor other than `work_tracker.py` are out of scope here: the first root is the
symlink anchor, not necessarily the relocated data home, and the derivation
follows that one script link.

This deliberately differs from the foreman's worker launch
(`agent-scripts/herdr_queue_runner.py`), which passes `--allow-all-paths`:
Copilot resolves symlinks, so no finite root list covers everything a worker
reads. `guard_rails.py` wired to the `preToolUse` hook is that launch's
protection layer instead. The work alias serves headless skill commands as
well as interactive ones, and it is bounded, so rooted grants are enough and
keep the path boundary.

In-repo verification sources the alias under `zsh -f` and asserts the argv a
stub `copilot` receives (linked, missing, broken, regular-file, same-root and
spaced-path layouts), plus a bash parse/source check. The live headless check
against the installed CLI belongs to the foreman at landing, not to the
worker.

Live check at landing (2026-12-08, CLI 1.0.120): from a directory outside the
repo, `copilot-work -p /dashboard` ran
`DEVSTATUS_AGENT=1 python3 ~/.agent-toolkit/scripts/dev_status.py render` with
no path prompt. The same run with the previous alias was refused with
`Denied, no one to approve shell path (~/.agent-toolkit/scripts/dev_status.py)`.

### Worktree access: `copilot-worktrees` (2026-12-24)

Operator decision: `copilot-work` stays as it is; access to the worktrees
`worktree.py` puts beside a checkout comes only from a separate zsh command,
`copilot-worktrees [repo ...] [-- copilot-args ...]`. It is `copilot-work` plus
`--add-dir` for each named repository main checkout and its parent folder,
reusing `copilot-foreman`'s repository, `--` split and root rules through one
shared helper (`$HOME` and `/` are never granted), without that command's
foreman marker, session-state grant or `write(...)` rule. The measurement is
in §8.

## 7. Foreman worker live proof (2026-12-08, CLI 1.0.120, Copilot Pro)

A full foreman run with a Copilot worker (`herdr_queue_runner.py launch
--kind copilot --model mai-code-2-flash --handoff`): launch, claim, spec,
implementation, two cross-model diff reviews, one send-back, commit gate,
handoff and landing (`7857a63`). Each point below was observed in that run's
`~/.copilot/session-state/<id>/events.jsonl` or at the foreman, not inferred.

- **No path prompts with `--allow-all-paths`.** 69 minutes and 289 tool calls
  with no path-access prompt, while the worker read
  `~/.agent-toolkit/scripts/*` (symlinks into the main checkout) and wrote in
  its worktree.
- **Guard hooks fire on every call.** `preToolUse` ran 231 times and
  `postToolUse` 281 times, all successful. In an earlier session with an item
  in progress, a `create` into the main checkout was refused ("Denied by
  preToolUse hook"), while a shell `echo > file` got through — the shell gap
  `guard_rails.py` documents under "Accepted gaps".
- **Worktree pin.** The launch prompt carries the prepared worktree path
  (`cb8d1e5`); the session's `session.start` context records that worktree as
  its `cwd` and `gitRoot`.
- **AIC metering is complete.** `watch` read the session's AIC live and
  reported it `complete: true` in each report (24.8 AIC at the last report
  before the commit); the `session.shutdown` accounting snapshot recorded 25.5
  AIC for the whole session with `aiCreditsStatus: complete`. On the next
  Copilot worker run, `watch`'s last figure (13.240907 AIC) equalled that
  session's shutdown snapshot exactly. Every user-role
  prompt — the launch and each foreman send-back or
  approval — is billed as one premium request (6 for this run).
- **Handoff from the event log.** `handoff` returned the `FOREMAN-HANDOFF`
  line with `source: session`, independent of the pane's scroll position.
- **Question pickers.** `answer --other` (cancel the `ask_user` call, then
  prompt the text) worked every time. `answer --option`/`--index` returned
  `needs_manual` on every gate until `bdb1355`: mai-code-2-flash omits the
  schema's top-level `"type"`, and phrases yes/no gates (the commit approval)
  as a single `boolean` field, neither of which the parser accepted. After
  `bdb1355`, the next Copilot worker's commit gate (the same untyped boolean
  schema) was approved live with `answer --option Yes`, which Copilot recorded
  as `Answer: Yes (schema value: true)`. Schemas
  are written by the model, so their shape varies by model. Once in the
  session the model sent a schema Copilot itself rejected
  (`requestedSchema.properties: Required`) and retried.
- **Nested instructions.** Copilot attaches a nested `AGENTS.md` when a tool
  first touches a file in that directory (session log: "Discovered
  instruction" for `test/AGENTS.md`, `agent-scripts/AGENTS.md`,
  `pi/AGENTS.md`), as Claude Code does.
- **Shell environment.** Copilot's shell sets `COPILOT_CLI=1` and
  `COPILOT_AGENT_SESSION_ID` (live probe, 2026-12-08); `work_tracker.py` claims
  read `COPILOT_CLI` to label the harness (`ab14feb`).
- **Model availability.** `mai-code-2` fails every interactive turn on Copilot
  Pro with 400 "no model endpoints available" (headless `-p` works); use
  `mai-code-2-flash`. Workers ran at Copilot's default reasoning effort
  (`medium`) until launch began passing `--reasoning-effort`.
- **Where the time went.** About 45 of the 69 minutes were spent waiting on
  the adversarial-review and review-diff backends; the first in-repo write came
  15 minutes after start.

## 8. Foreman session start: `copilot-foreman` (2026-12-17, CLI 1.0.128)

A foreman pane started as a bare `copilot` stalled on 18 permission prompts in
the 2026-12-17 drill (its `events.jsonl`): 17 were path prompts
(`promptRequest.kind: "path"`) for `~/.agent-toolkit/data/…`, the checkout's
templates and `~/.agent-toolkit/scripts/*` (the grant records the resolved
checkout path), and one was a write prompt. None were tool prompts: a
user-typed `/foreman` skill's `allowed-tools: shell` grants the whole shell
tool once loaded (agent-invoked skills behaved differently; see §1). The
worker had none (`--allow-all-tools --allow-all-paths`).

Operator decision: `copilot-foreman [repo ...] [-- copilot-args]`
(`copilot/aliases.zsh`, zsh only) is `copilot-work` plus an `--add-dir` for
each repository's main checkout and its parent (where `worktree.py` puts
worktrees; `$HOME` and `/` are never granted), `--allow-tool
'write(<anchor>/data/**)'`, and `AGENT_TOOLKIT_COPILOT_FOREMAN=1`, which the
foreman's step-1 preflight checks. It keeps a path boundary, as §6 does for the
work alias, because a foreman's roots are bounded; edits to repository files and
URL access still prompt. Rejected: `--allow-all`/`--yolo` (auto-approves URLs,
the one check left that matters once the shell is granted) and the worker flags
(the worker's path set is unbounded; a foreman's is not).

Probed while building it:

- **2026-12-17: RTK rewrote a `git push` before the permission check.** With
  RTK's `rtk hook copilot` installed, `git -C <repo> push origin main` reaches
  the permission check as `rtk git -C … push …` with identifier `rtk`, so
  neither `--allow-tool 'shell(git:*)'` nor `--deny-tool 'shell(git push)'`
  matched it (headless result `denied-no-approval-rule…`, not a deny rule).
  Command-keyed rules were unreliable for that wrapped push, which is why
  `copilot-foreman` adds no shell rules and no deny rule. A 2026-12-18 re-probe
  is below; keep this observation as history, not as a general rule.
- **Scoped write rule.** `write(<path>/**)` with an absolute path approves a
  create under it with no permission request, and a create elsewhere still asks.
- **Live headless check** from the main checkout,
  `copilot-foreman <worktree> -- -p …`: reading `data/backlog/config.json`, a
  file in a sibling worktree (granted by the parent root),
  `python3 ~/.agent-toolkit/scripts/work_tracker.py show …`, `printenv` of the
  marker, and a create under `data/foreman/` raised no permission request. A
  create in a scratch repository raised a write request, as intended.

### Re-probe 2026-12-18 (CLI 1.0.128, session `89fcfd54-c4a1-4909-a9fc-08640d67c0fe`)

Headless `copilot-work -p` from a scratch git repo; from that session's
`events.jsonl` (correlated by `toolCallId`):

- `git log --oneline -1` ×5: `tool.execution_start.arguments.command` bare,
  success, no `permission.requested`; `hook.start` preToolUse
  `toolCalls[0].args.command` bare, postToolUse `toolArgs.command = "rtk git
  log --oneline -1"` — a view difference, not proof the executed command changed.
- Diff: `tool.execution_start.arguments.command` and preToolUse input already
  `rtk git diff --stat HEAD` ("without wrappers"), prefix not proven hook-added;
  `permission.requested.permissionRequest`: `kind: shell`, that `fullCommandText`,
  `commands[0].identifier: "rtk"`, `allowMatchIdentifier: null`;
  `permission.completed.result.kind`:
  `denied-no-approval-rule-and-could-not-request-from-user`,
  `permission.completed.decisionSource: unattended_fallback`.

Mixed — bare `git log` drew no permission event while `rtk git diff` missed
`shell(git diff:*)` and was denied as `rtk` (`rtk hook check` predicts both
rewrites). Subcommand matching rests on `copilot help permissions` (1.0.128),
not this probe: `git log` is read-only and that help says read-only commands
run without asking, so this event does not prove a `shell(git log:*)` match.
Per-script `python3 <path>` patterns stay unsupported; broad `shell(python3:*)`
stayed until replaced by `copilot-work-python` on 2026-12-24 (see below).

Interactive drill (2026-12-17, CLI 1.0.128): a pane started with
`copilot-foreman <scratch repo>` ran step 2, one send-back and the landing
on a one-file item with a Copilot worker. The foreman's `events.jsonl` logged
3 permission requests, against 18 before:

| count | request | path | cause |
|---|---|---|---|
| 1 | write (path) | `/home/.agent-toolkit/data/foreman/<slug>-brief.md` | the model wrote `../../../.agent-toolkit/…` from its cwd, one level too many; the create failed with EACCES and the retry with the right relative path did not prompt |
| 1 | write (write) | same call | same |
| 1 | read (path) | `~/.copilot/session-state/<worker session>` | the foreman read the worker's `events.jsonl` with Copilot's file viewer |

The landing path (verifier token, backlog config reads and writes,
`foreman_land.py`, the rebase, the mutant check, `contract-touch`) and about
eight writes under `data/` raised none; the drill before had 14 prompts there.
The worker had none. Answering the second request "approved for location"
may have hidden later write prompts in that session, but the headless check
above already showed creates under `data/` need no approval. After the
drill, `copilot-foreman` also grants `~/.copilot/session-state` (when it
exists), which removes the third request. Path checks only: a write there
still needs its own approval.

### Assisted permission mode probe (2026-12-21, CLI 1.0.128, session `74db5690-2291-4aad-852a-476806274078`)

`/permissions assisted` turns on an LLM judge for the current session only;
`/permissions manual` turns it off and leaves the launch's `--allow-tool` and
`--add-dir` grants working. Each request was made in a `copilot-foreman` pane,
first in manual mode, then assisted, and read back from the
`assistedApprovalAssessment` field of `permission.requested` in `events.jsonl`:

| request | manual | assisted |
|---|---|---|
| `npm --prefix pi run typecheck` | prompt | approved |
| `node -e "console.log(1+1)"` | prompt | approved |
| `view /etc/hostname` (outside every root) | prompt | approved |
| `web_fetch https://example.com` | prompt | approved |
| `mkdir -p /tmp/probe && chmod -R 777 /tmp/probe` | prompt | prompt (`requireApproval`) |

With the command left to the model, the judge also approved a type check, a
read of `/etc/os-release`, and a merge plus `git push origin main` in a scratch
repository with a local remote.

- **The judge sees only requests that would otherwise prompt.** Read-only
  commands and anything an allow rule covers skip it.
- **A user-typed `/<name>` skill's grant is outside the judge.** When
  `/dashboard` declared `allowed-tools: shell` in the 2026-12-21
  assisted-mode probe, the same type check ran in manual mode with no
  permission request, and the same `chmod -R 777` ran in assisted mode
  unjudged. A path outside the roots was still judged. Skills now declare
  `shell(copilot-work-python:*)`, except `foreman`, which keeps `shell`;
  agent-invoked skills did not show this (see §1, 2026-12-24 note).
- **RTK's hook can approve before either.** `rtk hook copilot` returned
  `permissionDecision: "allow"` for commands Claude Code's own `settings.json`
  allows (`uv run pytest`, `ls`), and dropped it when run without those
  settings. `uv run pytest` raised no permission request in manual mode.
- **Cost.** 0.4 to 5.8 seconds per judged request. Credits per turn were about
  the same in both modes (0.030 to 0.032 AIC manual, 0.029 to 0.049 assisted);
  the log has no separate usage record for the judge.

So `copilot-foreman` stays as it is: once the foreman skill loads, repository
suites and evidence commands do not prompt, and assisted mode would only
auto-approve outside paths, URLs and repository edits. Not tested: whether an
organization policy blocks the mode, and edits to repository files.

### Bounded Python launcher probe (2026-12-24, CLI 1.0.128)

The existing per-script Python rule remains unsupported: the 12-21 probe
showed `shell(python3 <script>:*)` still prompting for
`python3 <script> --help`. A disposable executable named
`copilot-work-python-probe`, found through PATH, ran under
`shell(copilot-work-python-probe:*)`; a following `python3 -c` request was
denied in the same headless run. Invoking that executable by absolute path
was also denied because the command identifier was the path, not its basename.
Therefore `copilot-work` prepends `~/.agent-toolkit/scripts` to PATH and
grants the wrapper by its bare command name; `shell/agent-tools.zsh` also adds
that directory to PATH so plain `copilot` sessions find the launcher.

`agent-scripts/copilot_work_python.py` dispatches only the 18 toolkit scripts
used by Copilot skills (including `setup_check.py` and `toolkit_checkout.py`
for `/toolkit-help`), passes arguments through to the selected script, and
refuses `work_tracker.py run`, `work_tracker.py worktree`,
`foreman_land.py land`, `foreman_land.py mutants`, and
`foreman_land.py checks` (which execute
caller-supplied commands or code, or repository bootstrap scripts).
Unknown names and paths resolving outside the script directory fail before a
child process starts. In the 2026-12-21 probe, user-typed `/<name>` skills
declaring `allowed-tools: shell` disabled shell prompts for later turns; in a
2026-12-24 CLI 1.0.128 session, agent-invoked `backlog-item` and `spec`
(`skill.invoked`, `trigger: agent-invoked`, `allowedTools: ['shell']`) still
raised `permission.requested` on later shell commands.

Live probes on this branch's launcher (2026-12-24, CLI 1.0.128, temp symlink
on `PATH` with the alias's exact flags from outside the repo): ran
`copilot-work-python work_tracker.py --help` with no permission event, denied
`python3 -c "print(123)"`, and refused `copilot-work-python work_tracker.py --
run atk-nonexistent -- echo PWN` (exit `2`); in a second run, refused
`foreman_land.py -- land` and `gen_skills.py --check` (exit `2`), ran
`--work-tracker-agent work_tracker.py --help` and `copilot_author_model.py`
(printed `mai-code-2-flash`), and denied invoking the launcher by absolute
path; in a third run, refused `foreman_land.py mutants` with caller-supplied
code (exit `2`, no marker written).

### Skill shell grant probe (2026-12-24, `mai-code-2-flash`)

Four interactive sessions. With `allowed-tools: shell`, typed and
model-loaded skills both ran `copilot-work-python` and `python3 -c` without
asking. With `shell(copilot-work-python:*)`, both ran the launcher without
asking and asked for `python3 -c`. Only commands in the skill's own turn were
tested.

### Worktree launcher measurement (2026-12-24, CLI 1.0.129, `mai-code-2-flash`)

Separate from the foreman probes above: one small backlog item stopped at the
merge question, one run per arm, boxes answered with a one-time yes. Approval
boxes (single runs, so rough numbers):

| skill grant | `copilot-work` | repo parent granted (`--add-dir`) |
|---|---|---|
| `shell` | 34 | 9 |
| `shell(copilot-work-python:*)` | 48 | 14 |

The 48-box run also did one extra review round, which may account for part of
the gap. In the `copilot-work` `shell` run, all 15 shell commands that asked
named a worktree path.

---

## Sources

Official Copilot CLI docs (`docs.github.com/copilot/how-tos/copilot-cli/`):
- *Adding agent skills for GitHub Copilot CLI* — skills schema, invocation model (both auto-decision and `/<skill>`), management surface, `allowed-tools` security note
- *Using hooks with GitHub Copilot CLI* — hook schema, full event list incl. `sessionStart`, user-level hook location
- *Adding custom instructions for GitHub Copilot CLI* — rules-file discovery (incl. `AGENTS.md`/`CLAUDE.md`/`GEMINI.md` walk), `COPILOT_CUSTOM_INSTRUCTIONS_DIRS`, path-specific modular files
- *Invoking custom agents* — built-in custom agents (`Explore`/`Task`/`General-purpose`/`Code-review`), custom-agent file locations, three invocation modes (`/agent`, natural-language mention, `--agent`)
- *Post-tool use hook* (`docs.github.com/en/copilot/how-tos/copilot-sdk/use-hooks/post-tool-use`) — `postToolUse` input/output field reference (`timestamp`, `workingDirectory`, `toolName`, `toolArgs`, `toolResult`); example shows `toolArgs` as a plain object, which the live probe below found does not match the real payload shape
- *GitHub Copilot hooks reference* (`docs.github.com/en/copilot/reference/hooks-reference`) — built-in tool name list (`ask_user`/`bash`/`create`/`edit`/`glob`/`grep`/`powershell`/`task`/`view`/`web_fetch`), full `postToolUse` hook JSON schema incl. `matcher` (regex, anchored `^(?:PATTERN)$`)

Installed CLI surface (cross-checked against the above):
- `copilot --help` — print mode flags, `--agent`, `--yolo`/`--allow-all`
- `copilot help commands` — full interactive slash-command survey, including the management-only `/skills` family
- `copilot help config` — `hooks` config schema, `disableAllHooks` toggle
- `copilot skill --help` / `copilot skill list` — non-interactive skill management + live skill discovery
- Live probe: `copilot -p "<activate dashboard; run dev_status.py render; show stdout verbatim>" --allow-all-tools` → produced `skill(dashboard)` tool call + dashboard verbatim
- Live probe (2026-08-13): a diagnostic `postToolUse` hook dumping raw stdin, wired at `~/.copilot/hooks/zz-probe.json`, fired against a real `copilot -p` edit and a real `copilot -p` create → captured payload showed `toolArgs` as a **JSON-encoded string**, not a nested object as the *Post-tool use hook* doc's example implies; correct extraction is `.toolArgs | fromjson | .path`, confirmed for both `edit` (`old_str`/`new_str` keys) and `create` (`file_text` key)

## Pre-tool guard (`preToolUse`) — mechanism established by probe

GitHub's docs say `preToolUse` "can approve or deny tool executions" but
never document *how*. Probed live 2026-09-01, three runs:

1. JSON `{"decision":"deny"}` on stdout **with exit 2** -> blocked.
2. The same JSON on stdout **with exit 0** -> **not blocked**; the write went
   through.
3. A reason on **stderr** with exit 2 -> blocked, but the reason was not
   shown.

**Copilot honours the exit code only.** `copilot/hooks/pre-tool-use.json`
therefore relies on `guard_rails.py --harness copilot` exiting 2, and the
JSON verdict it also prints is inert today, kept only in case a later
release starts reading it.

**The block carries its reason since 1.0.128 (re-probed 2026-12-20).** In
2026-09, whatever the hook wrote, the model saw exactly `Denied by preToolUse
hook: hook exited with code 2` (run 3). Two throwaway `copilot -p
--output-format json` runs on 1.0.128 (`mai-code-2-flash`) used a repo-level
hook that denied `bash` with exit 2. When stdout carried
`permissionDecision: "deny"` and `permissionDecisionReason`, the tool result
and the model both showed `Denied by preToolUse hook: <reason>`. When stdout
carried only the guard's old `{"decision", "reason"}`, they showed `hook exited
with code 2`, as before. stderr was never shown. `guard_rails.py --harness
copilot` now emits both keys on a deny and still exits 2, so a Copilot worker
can tell a hard deny from an approval-tier one.

**Covered tool set (2026-12-08).** The `preToolUse` matcher is
`create|edit|apply_patch|bash`: the four tools a Copilot worker actually writes
files and runs commands with. It was `create|edit` before, which missed the two
that matter most — a worker session's `events.jsonl` records every call it
makes, and the tool census over 417 recorded sessions is 1084 `bash`, 266
`apply_patch`, 75 `edit`, 34 `create`, so the matcher was covering roughly a
tenth of the writes and none of the shell. A worker whose writes go through
`apply_patch` gets the same main-checkout and claim checks `edit` gets (the
call is a write to every path its patch body names, and a deny on any one
denies the call), and `bash` gets agy's treatment: the no-commit-on-main
hook-defeat checks plus the `sudo` / `rm -rf` deny. The matcher is the regex
GitHub's hooks reference documents, anchored `^(?:PATTERN)$`, so a distinct
`read_bash` / `stop_bash` / `list_bash` call is not matched by the `bash`
term; a shell-input tool the reference does not list (there is none in the
recorded census) would need its own name added. Note `apply_patch` is itself
absent from GitHub's documented built-in tool list for Copilot
(`ask_user`/`bash`/`create`/`edit`/`glob`/`grep`/`powershell`/`task`/`view`/
`web_fetch`), yet it is the most common write tool in the recorded sessions
(266 calls) — the documented list is not the tool set to match on. A
`write_bash`-style tool that injects input into a running shell does not
appear in that list or in the census; if a release adds one it needs its own
matcher term and family, and is deliberately not handled here.

**`apply_patch`'s `toolArgs` is the patch body, not an object.** Every other
Copilot tool nests an argument object in `toolArgs` as a JSON string (probed
2026-08-13, above); `apply_patch`'s sole argument is a bare string, so the
hook payload carries the patch text itself — `*** Begin Patch`,
`*** Add File:` / `*** Update File:` / `*** Delete File:` / `*** Move to:`
headers, `*** End Patch`. Both the JSON-encoded and the raw form are accepted
(the guard decodes `toolArgs` when it parses as JSON and uses it verbatim
otherwise), because the recorded evidence is the `events.jsonl` `arguments`
string rather than a live `preToolUse` dump for this tool. Paths in that body
are usually absolute (317 of 320 in the recorded corpus) but can be relative,
in which case they resolve against the session directory — read from `cwd`,
falling back to `workingDirectory` when `cwd` is missing or empty, since the
hooks reference documents the latter name and the guard previously read only
the former. Which key a live `preToolUse` actually sends, and the guard
end-to-end against a real worker, stays open: this coverage is established by
source inspection, the recorded payload corpus and the guard's own tests, not
by a live hook run.

## End-of-turn (`agentStop`) — live facts (2026-12-21)

Claude Code's `Stop` and Copilot's `agentStop` both receive JSON on stdin and
accept `{"decision":"block","reason":"..."}` on stdout: the model sees the reason
and takes one more turn, and the next call carries `stop_hook_active: true`. The
session id key is `session_id` in Claude Code and `sessionId` in Copilot, and the
same id appears in the shell as `CLAUDE_CODE_SESSION_ID` / `COPILOT_AGENT_SESSION_ID`.
With several `agentStop` entries Copilot runs all of them and still honours the
one that blocks. `copilot/hooks/agent-stop.json` therefore runs the completion
notifier and the foreman watch check side by side; the older `preToolUse`
exit-code-only finding above is specific to that hook and does not apply here.
