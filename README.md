# Agent Toolkit

A modular, multi-harness platform for AI agent workflows and paired development across:
- **Claude Code** (Anthropic)
- **GitHub Copilot CLI** (GitHub)
- **OpenCode** (Local / Multi-provider TUI)
- **Google Antigravity (AGY)** (Google DeepMind)
- **Pi** (Lightweight extensible terminal assistant)
- **Codex CLI** (OpenAI)

> **Status: independent.** Every file in this repository, including
> `claude/CORE_INSTRUCTIONS.md`, is authored directly here — zero external
> dependency. The GitHub remote is public (since 2026-09-08). See
> [MIGRATION.md](MIGRATION.md) for the history of how this repo got here.

---

## Features & Capabilities

- **Unified Core Workflows**: Standardized slash commands and skills across harnesses (`/grill-me` for design alignment, `/adversarial-review` for architectural critique, `/spec` for structured specifications, `/backlog-item` for gated TDD lifecycle, `/review-diff` for a cross-model review of the staged diff, `/land` for the commit and merge gates, `/to-tickets` for splitting a plan into linked backlog items, `/standup` for daily progress synthesis, `/dashboard` and `/recap` for work tracking, `/obe-triage` for closing backlog items overtaken by events, `/retro` for turning a session's friction into environment fixes, `/shunt-artifacts` for moving untracked ticket artifacts out of a worktree, `/analyze-sessions` for cost and transcript search, `/guidance-audit` for doc staleness, `/make-skill` for authoring skills). `INTERFACES.md` lists which harnesses carry each one.
- **Contract-Gated Backlog**: `work_tracker.py` items can carry `acceptance` criteria cited from a repo's own contract docs, frozen once work starts; `done`/`approve` refuse until a passed gate covers them, and an `independent_verifier` item can only be gate-passed by a session holding its private verifier token file.
- **Worker Delegation in herdr**: `herdr_queue_runner.py` launches one backlog item at a time into a herdr tab, on a pi, copilot, agy or codex worker, and `/foreman` lets one interactive session schedule those workers, review their work (`watch`, `answer`), and land it (`--handoff`, pi, agy or copilot).
- **Automated Guard Rails**: Pre-tool hooks and git pre-commit hooks that prevent committing directly to `main` and protect active task checkouts (see [Git hooks](#git-hooks)). A repo can let gitignored provenance folders through that main-checkout protection by listing them in a .guard-rails.json file at its root (`{"provenance_roots": ["reports/local"]}`).
- **Seed Rewrite Guard**: A pre-commit check refuses a commit whose staged seed would lose SessionStart hook groups relative to HEAD — the lossy-rewrite race that once committed a seed without its matcher-`*` herdr group. Intentional drops use `SEED_HOOK_ALLOW_DROP=1`, never `--no-verify`.
- **Auto-Formatting on Tool Use**: Automatic Ruff formatting/lint fixing on Python edits.
- **Shell Completions & Environment Helpers**: Portable `shell/agent-tools.zsh` providing completions, PATH setup, and harness aliases.
- **Cross-Harness Code Generation**: Generators keep documentation (`INTERFACES.md`) and prompt templates (`templates/*.tmpl`) in sync across all 6 harnesses, compile one bash permission matrix (`permission_matrix.py`) into the Claude, opencode, Pi and Codex permission seeds (`gen_permissions.py`), and compile lifecycle hooks for Claude, Copilot and agy from one manifest (`gen_hooks.py`).
- **Architectural Overview & Progressive Disclosure**: System diagrams, component maps, and lifecycle flows are detailed in [docs/architecture/overview.md](docs/architecture/overview.md), complemented by the [progressive disclosure rubric](docs/architecture/progressive-disclosure-rubric.md).

---

## Prerequisites: Install your chosen harness(es)

Install whichever CLI harness(es) you plan to use:

| Harness | Recommended Installation |
| :--- | :--- |
| **Claude Code** | `npm install -g @anthropic-ai/claude-code` |
| **GitHub Copilot CLI** | `npm install -g @github/copilot` |
| **OpenCode** | `curl -fsSL https://opencode.ai/install \| bash` |
| **Google Antigravity (AGY)** | Internal workstation installation |
| **Pi** | `npm install -g @mariozechner/pi-cli` |
| **Codex CLI** | `npm install -g @openai/codex` |

System tools:
- **Python 3.14** is the default runtime (dev venv, primary CI job). Hooks and `githooks/` run bare `python3`, so make that resolve to 3.14 (e.g. `uv python install 3.14 --default`, with `~/.local/bin` ahead of `/usr/bin` on PATH). 3.12 stays a supported, CI-tested floor until the work machine's Python is confirmed. `./install.sh` prefers `python3.14` when it is on PATH.
- **Git**
- Optional: `uv` (recommended for test execution), `npm` + Node 22.19 or newer (for Pi TypeScript extensions; the floor is Pi's own `engines` requirement)

### Git hooks

The repo ships `githooks/pre-commit` (no-commit-on-main, a slug-check scan,
a seed SessionStart-subset guard, and the generated-doc checks), but git reads the hook path from config, which cannot be a committed file — wire it once per clone (worktrees of the clone inherit it):

```bash
git config core.hooksPath githooks
```

It also ships `githooks/post-merge`. After a merge into `main` in the
primary checkout that changes what the installer links or copies
(`links.toml`, a Codex `SKILL.md`, the Codex rules file, or files added to or
removed from a directory link), it prints a reminder to run `./install.sh --harness=all`.
To have it run the installer itself instead, opt this clone in:

```bash
git config --local agent-toolkit.postMergeInstall true
```

It then runs the installer (bounded at 60 seconds where a `timeout` command
exists), logs its output to a
`post-merge-install.log` file inside the clone's git directory, and prints
one summary line. It skips the
run, and only reminds, while those paths have uncommitted changes.

`install.sh` also points git's *global* `core.hooksPath` at
`githooks-global/pre-commit` (personal profile only), which runs the same
no-commit-on-main guard plus a `work_tracker.py slug-check` scan: any staged
added line containing a backlog-store slug refuses the commit, so a direct
`git commit` made outside `land` is still checked. The hook never prompts,
and fails closed on a missing or unreadable backlog store. Its bypass is
git's own `git commit --no-verify`, which skips these checks entirely — use
it only when you know the commit is clean.

### Personal instructions

Every harness loads one global instructions file, linked from
`claude/CORE_INSTRUCTIONS.md`. To add your own rules on top, write them to
`~/.agent-toolkit/personal-instructions.md` (under `$AGENT_TOOLKIT_HOME` when
that is set) and re-run `./install.sh`. The installer then writes
`~/.agent-toolkit/generated/CORE_INSTRUCTIONS.md` — the core, a do-not-edit
marker, then your file — and links every harness's instructions file to it.
It only reads your file; rollback and uninstall remove the composed copy and
never touch yours. Delete your file and re-run to go back to the bare core.

The composed copy is a snapshot: after a core or overlay edit, re-run the
installer. Until then `--check-links` reports it as `stale-composed`, and the
SessionStart link check prints the same.

On a toolkit-managed machine, run RTK setup with `rtk init --hook-only`.
Put any RTK instruction text you intend to keep in
`~/.agent-toolkit/personal-instructions.md` (or `$AGENT_TOOLKIT_HOME/personal-instructions.md`)
rather than editing the generated composed instructions file. The installer
refuses to overwrite external drift in that generated file.

To commit an intentional SessionStart hook-group drop without disabling the rest of the hook:

```bash
SEED_HOOK_ALLOW_DROP=1 git commit ...
```

---

## Quick Start & Installation

Clone the repository and run the provisioner:

```bash
git clone git@github.com:theonepichael/agent-toolkit.git ~/Workspace/agent-toolkit/agent-toolkit
cd ~/Workspace/agent-toolkit/agent-toolkit
./install.sh --harness=claude
```

The extra directory level is optional but recommended. Worktrees are created
beside the checkout, so nesting it keeps them inside `~/Workspace/agent-toolkit/`
instead of next to every other project. Tools that need to find the checkout
look in this order:

1. their own install location;
2. `$AGENT_TOOLKIT_PATH`;
3. `~/Workspace/agent-toolkit/agent-toolkit`;
4. `~/Workspace/agent-toolkit`.

So a flat clone, or a clone anywhere else with `AGENT_TOOLKIT_PATH` set, works
too. `python3 ~/.agent-toolkit/scripts/toolkit_checkout.py checkout`
prints the checkout they resolve.

### Fresh worktrees: bootstrap dependencies first

`node_modules` is untracked, so a fresh `git worktree add` of this repo has
no `pi/node_modules`, no `opencode/node_modules`, and no root venv. The Pi and
opencode TypeScript gates fail rather than skip until their dependency roots
exist. Run all per-directory installs in one step after creating a worktree:

```bash
scripts/bootstrap-worktree.sh   # root uv sync + npm installs in pi/ and opencode/
```

It warns (and skips that step) if `uv` or `npm` is missing, and is safe to
rerun.

### Options & Flags

```bash
# Provision specific harnesses only:
./install.sh --harness=claude,pi

# Provision every harness whose CLI is installed (re-run after a new skill
# lands, so its links appear):
./install.sh --harness=all

# Work profile (skips personal sync endpoints; opencode is refused outright):
./install.sh --profile=work --harness=claude

# Dry run (preview symlinks and config without mutating filesystem):
./install.sh --dry-run --harness=claude

# Audit symlinks against manifest:
./install.sh --check-links

# Roll back all symlinks and mutations:
./install.sh --rollback
```

Installing from a downstream fork of this repo? See
[`docs/fork-machine-updates.md`](docs/fork-machine-updates.md) for the
hand-merge procedure that keeps the fork's own changes across upstream
releases.

### Shell Integration

Add this line to your `~/.zshrc` (or `~/.bashrc`):

```zsh
[[ -f "$HOME/.agent-tools.zsh" ]] && source "$HOME/.agent-tools.zsh"
```

---

## What you supply vs. what the toolkit creates

The toolkit never asks you to configure anything before it runs — but a few
scripts read state from outside this repo, and knowing which of those paths
the toolkit **creates**, which it **expects**, and which are **optional** is
the difference between a working install and silent fallbacks.

### Repo layout vs. your home

The clone's top-level `claude/`, `copilot/`, `opencode/`, `agy/`, `pi/`, and
`codex/` directories are **shared source** for all six harnesses — this is a
multi-harness monorepo, so every clone shows all six no matter which harness
you plan to use. They are not a report of what got installed into your home:
harness-specific files (skills, commands, config) are written only to the
destinations of the harness(es) you name with `--harness`, while the shared
toolkit (`~/.agent-toolkit/`, its state under
`~/.local/state/agent-toolkit/`, and the `~/.agent-tools.zsh` helper) is
harness-independent. Installs are additive in one direction: selecting a
different `--harness` on a later run adds the new harness's files without
uninstalling the ones already in place.

### Paths

| Path | Status | What it holds |
| :--- | :--- | :--- |
| `~/.agent-toolkit/data/backlog/` | **Created on first use** by `work_tracker.py` | The backlog/pending store (items.json, pending_items.json, _meta.json, journal.jsonl). Per-user by construction — it lives in your home, not in the repo. Resolved at each use by `agent_toolkit_paths.path_for("work-items")` (honors `AGENT_TOOLKIT_HOME`); there is no `XDG_DATA_HOME` support. Out-of-scope concepts live in the sibling `~/.agent-toolkit/data/backlog-out-of-scope/`, not nested under this path. |
| `~/.agent-toolkit/data/grill/` | **Created on first use** by `grill.py` and `adversarial_review.py` | Spec, plan, and critique artifacts written by the `/spec`, `/grill-me`, and `/adversarial-review` skills. Resolved the same way, as `path_for("decisions")`. |
| `~/.agent-toolkit/data/to-tickets/` | **Created on first use** by `to_tickets_runner.py` | Batch files drafted by the `/to-tickets` skill. |
| `~/.secrets` (or wherever you keep shell env) | **Expected, user-supplied — never created by the installer** | This machine's `ADVERSARIAL_REVIEW_*` model pools live here. The toolkit itself never opens this file — it reads environment variables, however you set them. |

### Environment variables (all optional)

`adversarial_review.py`'s model pools are configured entirely through the
environment. Every variable below is optional — unset means the backend
picks its own default model — but if you want pool rotation or pinned
models, these are the contract:

| Variable | Purpose | Unset behavior |
| :--- | :--- | :--- |
| `ADVERSARIAL_REVIEW_AGY_MODEL` | Force the agy backend's model | Built-in default (`gemini-4-neon-high`) |
| `ADVERSARIAL_REVIEW_AGY_MODEL_POOL` | Comma-separated agy model pool. A review without `--model-index` uses the single override when set, else takes its model from the pool — index order for an unkeyed or `--backend`-pinned call, least-recently-served model family for a rotating keyed one — and pool-skips forward; `--model-index` selects one entry (a pool-skip can still advance past it) | agy falls back to the single override or its built-in default |
| `ADVERSARIAL_REVIEW_PI_MODEL` / `_PI_MODEL_POOL` | Same contract for the pi backend | pi's configured default model |
| `ADVERSARIAL_REVIEW_OPENCODE_MODEL` / `_OPENCODE_MODEL_POOL` | Same contract for the opencode backend | opencode's live config |
| `ADVERSARIAL_REVIEW_COPILOT_MODEL` / `_COPILOT_MODEL_POOL` | Same contract for the copilot backend | copilot's implicit default routing |
| `ADVERSARIAL_REVIEW_CODEX_EFFORT` | Codex reasoning effort for reviews; the effort in Codex's own config file is ignored | `high` |
| `ADVERSARIAL_REVIEW_CODEX_MODEL` / `_CODEX_MODEL_POOL` | Same contract for the codex backend | Codex CLI's own default model |
| `ADVERSARIAL_REVIEW_FAMILY_ALIASES` | `token=family,...` corrections to the model-family guess (the leading letters of a model id, after any provider prefix and its slash). It decides `--author-model` exclusion, the family order a rotating review picks by, and `probe`'s reported families. A provider-prefixed id like `anthropic.claude-sonnet` resolves to `anthropic`, so map it (`anthropic=claude`) | The heuristic's own answer; a repeated key keeps its last value |
| `ADVERSARIAL_REVIEW_TIMEOUT_SECONDS` (+ per-backend `_<BACKEND>_TIMEOUT_SECONDS`) | Per-call timeout budget in whole seconds, capped at 600 | Global 120. Without a per-backend override, opencode waits at least 450 (600 in grounded), codex 600, pi 600 in every mode (even with no pool configured), and agy/copilot grounded reviews 600 (the larger of that and the global wins); a positive per-backend override replaces this and may go lower — but a backend-*unspecific* value below a floor does not drop that backend below its floor (same as codex/opencode today) |

Three things worth knowing before you copy someone else's pool values:

- **Give the pools distinct model families.** A multi-round critique rotates
  across *(backend, model)* slots: each round prefers the model family that
  served least recently, then the backend that served least recently, then the
  slot that served least recently, and orders last any slot that failed earlier
  in the run. A pool holding several families is therefore what lets a
  single-backend machine rotate at all. `--author-model <own model id>` also
  drops every candidate of the author's family, which is the guarantee
  review-diff relies on (pools alone cannot give it), so keep the pools off the
  family you review with. `adversarial_review.py probe` warns on stderr when two
  backends' models share a family token (the leading letters of the model id,
  after any provider prefix). It cannot see a backend left at an unknown vendor
  default, so set a pool or a single override for each backend you use.

- **Copilot's `--model` flag requires a GitHub Copilot Pro or Enterprise
  plan.** On a free tier, every pooled model id is rejected with `Model X
  from --model flag is not available` — that wording describes an
  entitlement failure, not a wrong id. The script re-raises it as an
  entitlement error telling you to unset the copilot pool; on a free-tier
  account, leave `ADVERSARIAL_REVIEW_COPILOT_MODEL_POOL` unset.
- **A missing pool is announced, not silent.** A review whose dispatched
  backend has no pool and no single-model override prints a one-line stderr
  notice naming the variable, where to set it, and a realistic example
  (suppressed by `--quiet`). The run still proceeds with the backend's
  default model — the notice is there so an unconfigured machine says so
  instead of quietly degrading.

Example pool configuration (in `~/.zshrc`, or a sourced secrets file such
as `~/.secrets`):

```zsh
export ADVERSARIAL_REVIEW_AGY_MODEL_POOL="gemini-4-hydrogen-high,gemini-4-argon-high"
export ADVERSARIAL_REVIEW_PI_MODEL_POOL="opencode-go/glm-5.2,opencode-go/glm-5.3-flash"
```

---

## Harness Setup Notes

| Harness | Primary Config | Skills / Prompts Path | Extensions / Hooks |
| :--- | :--- | :--- | :--- |
| **Claude Code** | `~/.claude/CLAUDE.md` | `~/.claude/commands/` | `~/.agent-toolkit/scripts/guard_rails.py` |
| **GitHub Copilot** | `~/.copilot/copilot-instructions.md` | `~/.copilot/skills/` | `~/.copilot/hooks/` |
| **OpenCode** | `~/.config/opencode/opencode.jsonc` | `~/.config/opencode/commands/` | `~/.config/opencode/plugin/` |
| **Antigravity (AGY)** | `~/.gemini/GEMINI.md` | `~/.gemini/antigravity-cli/skills/` | `~/.gemini/config/hooks.json` |
| **Pi** | `~/.pi/agent/AGENTS.md` | `~/.pi/agent/prompts/` | `~/.pi/agent/extensions/` |
| **Codex CLI** | `~/.codex/AGENTS.md` | `~/.codex/skills/` | none provisioned |

**Herdr integrations are not managed here.** Herdr installs its own agent-state
hook into each harness it supports (`herdr integration install <harness>`), and
that command — not this repo — is how they are added or updated. This toolkit
seeds no herdr hook entry and treats a herdr-managed entry as herdr's own: the
drift checks ignore it, `fix`/`--reseed` preserve it, and `sync-to-seed`/`--adopt`
never copy it into a repo seed. The live hook configs this repo seeds
(`claude/settings.json`, `agy/hooks.json`) are copy-once copies rather than
symlinks for exactly this reason, so a third-party installer writes the live
file and never a tracked one.

**Codex notes.** Codex CLI (actively maintained tier — see [AGENTS.md](AGENTS.md)'s
"Harness maintenance tiers") reads global instructions from `~/.codex/AGENTS.md`
and USER-scope skills from `~/.codex/skills/` (sibling to the bundled
`~/.codex/skills/.system/` skills, not the `~/.agents/skills/` shared
namespace other harnesses use — confirmed via `codex debug prompt-input`'s
skill-roots table on a live 0.153.4 install). Unlike every other harness
here, these skills are copied into place by `install.py`'s
`sync_codex_skills()` on every install run rather than symlinked — Codex's
skill scanner doesn't follow symlinks for USER-scope discovery, confirmed
the same way. One caveat: Codex caps the combined instruction chain at
`project_doc_max_bytes` (32 KiB default). The shared instructions file is held
to 30,000 bytes of that budget by `test/test_core_instructions_size.py`; a
personal overlay and a repo's own AGENTS.md chain spend the rest, which is why
Codex warns (and truncates) in a repo with a heavy AGENTS.md — raise
`project_doc_max_bytes` in `~/.codex/config.toml` (65536 covers this repo). `~/.codex/config.toml` itself (auth, model,
trust) is never provisioned or managed.

Codex's bash permission rules are compiled too: `gen_permissions.py` renders
`codex/rules/agent-toolkit.rules` from the shared matrix, and `install.py`
writes it to `~/.codex/rules/agent-toolkit.rules` on every run with the home
path substituted for `~` (a stale or symlinked copy is replaced — Codex ignores
symlinked `.rules` files, probed on 0.174.0). It lives in its own file on
purpose — Codex appends TUI approvals to `~/.codex/rules/default.rules`, so
writing that one would go stale or discard them. Two Codex limits are worth
knowing: its patterns are exact argv prefixes with no wildcard element, so
`git -C <dir> …` and bare commands are not expressible and fall back to a
prompt; and a command containing shell expansion (`~`, an assignment, a
substitution) is not split by Codex, so it matches no rule at all and prompts.

**Structured choices in Pi.** Pi has no *built-in* multi-choice prompt, but the bundled `question-tool.ts` extension supplies a `question` tool for interactive sessions. It is a hard error in headless `-p`/JSON modes and absent when Pi is launched with `--no-extensions`, so the ported skills route enumerable judgment calls to the `question` tool and fall back to plain conversational text only where it is genuinely unavailable. An open picker in a foreman's worker can also be answered by `herdr_queue_runner.py answer`, which hands the decision to the tool as data; the result says it came from the foreman.

---

## Development & Verification

Run the test suite:

```bash
uv run pytest
```

Check interface and skill documentation consistency (each `--check` exits
non-zero and prints a diff if its generated copies are stale — omitting
`--check` regenerates and overwrites them in place instead):

```bash
python3 agent-scripts/gen_interfaces.py --check
python3 agent-scripts/gen_skills.py --check
python3 agent-scripts/gen_adversarial_review.py --check
python3 agent-scripts/gen_permissions.py --check
python3 agent-scripts/gen_hooks.py --check
```

`gen_keybinds.py --check` compares the opencode leader-chord table against
the pinned opencode release. It uses the `opencode` on `PATH` (or
`--binary <path>`), and exits 2 ("cannot check") when that is not the pinned
release, unless `--allow-unpinned`; `--fetch-pinned` downloads the pinned
release instead, which is what CI does.

`pi/` and `opencode/` each carry their own TypeScript toolchain
(`npm --prefix pi test`, `npm --prefix opencode test`). The pytest suite runs
their test/typecheck/lint gates too: it skips them only when `npm` itself is
missing, and fails when a `node_modules` tree is (run
`scripts/bootstrap-worktree.sh`).


## Measuring skill latency

Set `AGENT_TOOLKIT_TIMING=1` in the environment of the harness running your
skills. Instrumented `work_tracker.py` and `adversarial_review.py` calls append
JSONL to `$XDG_STATE_HOME/agent-toolkit/timing.jsonl`, defaulting to
`~/.local/state/agent-toolkit/timing.jsonl`. Unset the variable to stop recording.
For example, to measure a dashboard call:

```sh
AGENT_TOOLKIT_TIMING=1 python3 ~/.agent-toolkit/scripts/work_tracker.py render
```

Each record has `name`, `started_at`, `duration_seconds`, `outcome`, `pid`,
`trace_id`, `span_id`, and `parent_id`. Command records name the script and
subcommand; adversarial-review backend records identify the backend and candidate
order; subprocess attempt records include attempt number and exit code when
available. Timeout attempts remain visible even when a retry succeeds. Records
exclude arguments, prompts, outputs, item contents, and exception messages.
Timing is opt-in and best-effort: it never changes an exit code. One output
path does read it -- `work_tracker.py render` takes a bounded, read-only tail of
this log and prints extra adversarial-review backend-health warnings from it: a
review failure rate (so fast recap calls cannot mask review failures) and a
p90 wall-time regression against that backend's own earlier attempts. Both
review signals count only attempts from the last 24 hours, so a backend whose
failures are all older than that reports nothing -- and because the p90
comparison needs twenty attempts inside that window, a backend reviewed less
than about twenty times a day gets the failure-rate signal only.

The script span measures `main()`, including argument parsing, but excludes
Python startup and imports. Command, preparation, backend, and attempt spans
are nested: **do not add their durations together**. Each backend candidate
contains its attempts; increasing candidate numbers expose fallback and
increasing attempt numbers expose retries. The shared subprocess instrumentation
also covers adversarial-review's custom opencode path. Detached recap children have
separate traces; their time is not dashboard latency. Other scripts using the
shared backend runner can emit standalone attempt spans.

Compare a script span with its enclosing session tool-call interval to locate
waits outside the script. Approval time, shell startup, output transport and
agent scheduling are not measured by these records. Once the log grows past
20 MiB, the next record first moves it to `timing.jsonl.1` (one old
generation is kept; the previous `.1` is replaced). Remove or archive both
files when finished. New log files are created with mode 0600.

## License

Released under the [MIT License](LICENSE).

## Credits

Several skills adapt [Matt Pocock's skills](https://github.com/mattpocock/skills)
(MIT). [CREDITS.md](CREDITS.md) lists which, with his license.
