# Agent Toolkit

A modular, multi-harness platform for AI agent workflows and paired development across **Claude Code** (Anthropic),
**GitHub Copilot CLI** (GitHub), **OpenCode** (Local / Multi-provider TUI), **Google Antigravity (AGY)** (Google
DeepMind), **Pi** (Lightweight extensible terminal assistant), and **Codex CLI** (OpenAI).

**New here and using GitHub Copilot CLI?** Start with
[Getting started with GitHub Copilot CLI](docs/copilot-getting-started.md).

> **Status: independent.** Every file in this repository, including `claude/CORE_INSTRUCTIONS.md`, is authored directly here — zero external dependency.

## Features & Capabilities

- **Unified Core Workflows**: Standardized slash commands and skills across harnesses — `/grill-me`, `/adversarial-review`, `/spec`, `/backlog-item`, `/review-diff`, `/land`, and more; `INTERFACES.md` lists every skill and which harnesses carry it.
- **Contract-Gated Backlog**: `work_tracker.py` items can carry `acceptance` criteria cited from a repo's own contract docs, frozen once work starts; `done`/`approve` refuse until a passed gate covers them, and an `independent_verifier` item can only be gate-passed by a session holding its private verifier token file.
- **Worker Delegation in herdr**: `herdr_queue_runner.py` launches one backlog item at a time into a herdr tab, on a pi, copilot, agy or codex worker, and `/foreman` lets one interactive session schedule those workers, review their work (`watch`, `gate`, `answer`), and land it (`--handoff`, pi, agy or copilot).
- **Automated Guard Rails**: Pre-tool hooks and git pre-commit hooks that prevent committing directly to `main` and protect active task checkouts (see [Git hooks](#git-hooks)). [docs/settings.md](docs/settings.md) explains each setting below in plain words, with examples to copy. A repo can let gitignored provenance folders through that main-checkout protection by listing them in a .guard-rails.json file at its root (`{"provenance_roots": ["reports/local"]}`), and can freeze files for foreman workers with a `frozen_files` glob list in the same file (`{"frozen_files": ["docs/spec/*.md"]}`). A repo can declare `no_egress`, repo-relative globs for files that must not reach a non-Claude model (`{"no_egress": ["reports/local/**/*.png"]}`): grounded reviews blank matching files in the contained target views, and a foreman worker's Bash call handing one to a review script or upload command is a hard deny; a malformed declaration fails closed. A repo can also declare counted launch commands as `counted_commands`, a list of argv prefixes (`{"counted_commands": [["mvc2_cloud.probe", "trace"]]}`): in a foreman worker session each matching Bash command spends one launcher-kept slot, and a launch past the budget needs a one-shot foreman approval (`grant --class launch`). A repo can declare how finished work lands as `landing_route` in the same file: `bundle` offers one merge, push and cleanup question, `separate` (the default when no route is declared, or the marker or value is malformed or unknown) asks about merge and push separately, and `pull-request` makes the land skill push the branch and open a pull request without merging locally while `foreman_land.py land` refuses to merge; `foreman_land.py landing-route --worktree <path>` prints the route. A worktree that sets no `landing_route` uses the one in the main checkout's file, so you can keep that setting in an ignored or uncommitted file there. A repo can declare extra landing checks as `landing_checks`, a list of named shell commands (`{"landing_checks": [{"name": "pytest-3.12", "command": "uv run --python 3.12 pytest"}]}`): `foreman_land.py checks --worktree <path>` runs them all at once in the worktree and `foreman_land.py land` refuses before recording evidence, gate-passing, merging or pushing when one fails, showing the check's name and the end of its output; a malformed declaration fails closed. An unknown key in the file is refused as a marker problem naming it, so `frozen_files`, `no_egress`, `counted_commands` and `landing_checks` fail closed, except that a valid `landing_route` beside an unknown key is still honoured with a warning. This repository's own `.guard-rails.json` declares its 3.12 and 3.14 suites.
- **Seed Rewrite Guard**: A pre-commit check refuses a commit whose staged seed would lose SessionStart hook groups relative to HEAD. Intentional drops use `SEED_HOOK_ALLOW_DROP=1`, never `--no-verify`.
- **Developer Tooling & Code Generation**: Automatic Ruff formatting/lint fixing on Python edits and portable shell completions (`shell/agent-tools.zsh`, providing completions, PATH setup and harness aliases); generators keep documentation (`INTERFACES.md`) and prompt templates (`templates/*.tmpl`) in sync across the supported harnesses (`agent-scripts/harness_spec.py`), compile one bash permission matrix (`permission_matrix.py`) into the Claude, opencode, Pi and Codex permission seeds (`gen_permissions.py`), and compile lifecycle hooks for Claude, Copilot and agy from one manifest (`gen_hooks.py`).
- **Architecture & Progressive Disclosure**: System diagrams, component maps, and lifecycle flows are in [docs/architecture/overview.md](docs/architecture/overview.md), complemented by the [progressive disclosure rubric](docs/architecture/progressive-disclosure-rubric.md).

## Prerequisites: Install your chosen harness(es)

Install whichever CLI harness(es) you plan to use:

| Harness | Recommended Installation |
| :--- | :--- |
| **Claude Code** | `npm install -g @anthropic-ai/claude-code` |
| **GitHub Copilot CLI** | `npm install -g @github/copilot` |
| **OpenCode** | `curl -fsSL https://opencode.ai/install \| bash` |
| **Google Antigravity (AGY)** | Internal workstation installation |
| **Pi** | `npm install -g @earendil-works/pi-coding-agent` |
| **Codex CLI** | `npm install -g @openai/codex` |

System tools:
- **Python 3.14** is the default runtime (dev venv, primary CI job). Hooks and `githooks/` run bare `python3`, so make that resolve to 3.14 (e.g. `uv python install 3.14 --default`, with `~/.local/bin` ahead of `/usr/bin` on PATH). 3.12 stays a supported, CI-tested floor; `./install.sh` refuses to run while bare `python3` is missing or older than 3.12, and prefers `python3.14` when it is on PATH. If `python3` later drops below 3.12, the guard hook denies tool calls and the session-start hook says why, instead of the guard silently failing open.
- **Git**
- Optional: `uv` (recommended for test execution), `npm` + Node 22.19 or newer (for Pi TypeScript extensions; the floor is Pi's own `engines` requirement)

## Quick Start & Installation

Clone the repository and run the provisioner:

```bash
git clone https://github.com/theonepichael/agent-toolkit.git ~/Workspace/agent-toolkit/agent-toolkit
cd ~/Workspace/agent-toolkit/agent-toolkit
./install.sh --harness=claude
```

The extra directory level is optional but recommended: worktrees are created beside the checkout, so nesting it keeps
them inside `~/Workspace/agent-toolkit/`. Tools that need to find the checkout look in this order: their own install
location; `$AGENT_TOOLKIT_PATH`; `~/Workspace/agent-toolkit/agent-toolkit`; then `~/Workspace/agent-toolkit`. A flat
clone or a clone anywhere else with `AGENT_TOOLKIT_PATH` set works too; `python3
~/.agent-toolkit/scripts/toolkit_checkout.py checkout` prints the resolved checkout.

### Fresh worktrees: bootstrap dependencies first

`node_modules` and the root venv are untracked, so a fresh `git worktree add` has no `pi/node_modules`,
`opencode/node_modules` or `.venv`; the Pi and opencode TypeScript gates fail rather than skip until their dependency
roots exist. Run `scripts/bootstrap-worktree.sh` (root `uv sync` + npm installs in `pi/` and `opencode/`) after
creating a worktree; it warns and skips a missing `uv`/`npm`, and is safe to rerun.

### Options & Flags

```bash
./install.sh --harness=claude,pi              # specific harnesses only
./install.sh --harness=all                    # every installed harness (skips opencode under --profile=work; re-run after a new skill lands)
./install.sh --profile=work --harness=claude  # work profile: skips personal sync endpoints, uses tightened work seeds, refuses opencode
./install.sh --dry-run --harness=claude       # preview without mutating the filesystem
./install.sh --check-links                    # audit symlinks against the manifest
./install.sh --rollback                       # reverse recorded file mutations (not data migrations; see CHANGELOG.md)
```

Installing from a downstream fork of this repo? See [`docs/fork-machine-updates.md`](docs/fork-machine-updates.md) for
the hand-merge procedure that keeps the fork's own changes across upstream releases.

### Shell Integration

Add this line to your `~/.zshrc` (or `~/.bashrc`):

```zsh
[[ -f "$HOME/.agent-tools.zsh" ]] && source "$HOME/.agent-tools.zsh"
```

### Check the setup

Open a new terminal and run:

```bash
python3 ~/.agent-toolkit/scripts/setup_check.py
```

Every line should start with `✓` or `·`. A `✗` or `⚠` line comes with its fix. When nothing failed, the last lines say
what to type first. Add `--models` to also call each review model once, which uses your model quota.

If you already had a `~/.claude/settings.json` (or `~/.gemini/config/hooks.json`), the installer keeps your keys and adds the toolkit's hooks when the file has none; if it already has some of the toolkit's hooks but the write guard is missing, the file is left alone and this check reports it.

## Git hooks

**Only using the toolkit? Skip this section:** the installer has already set up what you need. The step below is for
changing the toolkit itself. Run it in your own terminal, because an agent with the toolkit installed is refused.

The repo ships `githooks/pre-commit` (no-commit-on-main, a slug-check scan, a seed SessionStart-subset guard, and the
generated-doc checks), but git reads the hook path from config, so wire it once per clone (worktrees inherit it):

```bash
git config core.hooksPath githooks
```

An intentional SessionStart hook-group drop uses `SEED_HOOK_ALLOW_DROP=1` (`agent-scripts/seed_hook_subset_guard.py`
documents it), never `--no-verify`, which would disable every other check.

It also ships `githooks/post-merge`. After a merge into `main` in the primary checkout that changes what the installer
links or copies (`links.toml`, a Codex `SKILL.md`, the Codex rules file, the shared instructions, or files added to or
removed from a directory link), it prints a reminder to run `./install.sh --harness=all` (add `--profile=work` on a work machine). To have it
run the installer itself instead, opt this clone in:

```bash
git config --local agent-toolkit.postMergeInstall true
```

It then runs the installer (bounded at 60 seconds where a `timeout` command exists), logs its output to a
`post-merge-install.log` file inside the clone's git directory, and prints one summary line. It skips the run, and
only reminds, while those paths have uncommitted changes. The auto-install uses the default personal profile, so it
does not work on a work-provisioned clone (the installer refuses with exit 2, the merge still succeeds, and the files
stay stale — run `./install.sh --profile=work --harness=all` yourself).

`install.sh` also points git's *global* `core.hooksPath` at the `githooks-global/` directory (personal profile only),
whose `pre-commit` runs the same no-commit-on-main guard plus a `work_tracker.py slug-check` scan: any staged added
line containing a backlog-store slug refuses the commit, so a direct `git commit` made outside `land` is still
checked. The hook never prompts, and fails closed on a lost or unreadable backlog store; before your first backlog item there is nothing to check. For a genuine false
positive, stage the intended content and record a per-finding override with a reason:
`python3 ~/.agent-toolkit/scripts/work_tracker.py slug-check --repo <repo> --allow <file>:<line>:<id> <reason>`.
The next run honours that override only for the exact same staged changes and finding (repo, path, line, id and text); re-staging anything means recording it again, and unoverridden findings still refuse. Never use `git commit --no-verify` for a slug-check refusal.

## Personal instructions

Every harness loads one global instructions file, linked from `claude/CORE_INSTRUCTIONS.md`; to add your own rules
write `~/.agent-toolkit/personal-instructions.md` (under `$AGENT_TOOLKIT_HOME` when set) and re-run e.g. `./install.sh
--harness=all` (name the harnesses to update; add `--profile=work` on a work machine; a bare `./install.sh` is
rejected). See [docs/personal-instructions.md](docs/personal-instructions.md) for the composed copy, `stale-composed`
reporting, rollback/delete behavior, external-drift refusal and the RTK note.

## What you supply vs. what the toolkit creates

A few scripts read state from outside this repo; knowing which paths the toolkit **creates**, **expects**, and treats
as **optional** is the difference between a working install and silent fallbacks.

### Repo layout vs. your home

The clone's top-level `claude/`, `copilot/`, `opencode/`, `agy/`, `pi/`, and `codex/` directories are
**shared source** for every supported harness (see `agent-scripts/harness_spec.py`) — every clone shows the full set no matter
which harness you plan to use. They are not a report of what got installed into your home: harness-specific files
(skills, commands, config) are written only to the destinations of the harness(es) you name with `--harness`, while
the shared toolkit (`~/.agent-toolkit/`, its state under `~/.local/state/agent-toolkit/`, and the `~/.agent-tools.zsh`
helper) is harness-independent. Installs are additive in one direction: selecting a different `--harness` on a later
run adds the new harness's files without uninstalling the ones already in place.

### Paths

Toolkit data paths and their creation status are in [docs/architecture/overview.md](docs/architecture/overview.md)
under "Toolkit data paths".

### Environment variables (all optional)

`ADVERSARIAL_REVIEW_*` model pools, reasoning effort and timeouts: see
[docs/adversarial-review-config.md](docs/adversarial-review-config.md).

`WORK_TRACKER_RECAP_DISABLE=1` turns off background recap dispatch and dashboard
recap display; an explicit `recap` command still works. The background refresh
skips Copilot, so a machine where only Copilot is signed in makes no background
recap and spends no credits on one. An explicit `recap` still uses every backend
as before, including Copilot (`recap --refresh --backend copilot` forces one).

## Harness Setup Notes

| Harness | Primary Config | Skills / Prompts Path | Extensions / Hooks |
| :--- | :--- | :--- | :--- |
| **Claude Code** | `~/.claude/CLAUDE.md` | `~/.claude/commands/` | `~/.agent-toolkit/scripts/guard_rails.py` |
| **GitHub Copilot** | `~/.copilot/copilot-instructions.md` | `~/.copilot/skills/` | `~/.copilot/hooks/` |
| **OpenCode** | `~/.config/opencode/opencode.jsonc` | `~/.config/opencode/commands/` | `~/.config/opencode/plugin/` |
| **Antigravity (AGY)** | `~/.gemini/GEMINI.md` | `~/.gemini/antigravity-cli/skills/` | `~/.gemini/config/hooks.json` |
| **Pi** | `~/.pi/agent/AGENTS.md` | `~/.pi/agent/prompts/` | `~/.pi/agent/extensions/` |
| **Codex CLI** | `~/.codex/AGENTS.md` | `~/.codex/skills/` | none provisioned |

**Copilot work alias.** `copilot-work` pre-approves the fixed toolkit-script
allowlist through `copilot-work-python <script-name> [args...]` (direct
`python3` commands remain prompt-gated, and `work_tracker.py run`,
`work_tracker.py worktree`, `foreman_land.py land`,
`foreman_land.py mutants`, and `foreman_land.py checks` are refused by the
launcher). Run
`copilot-work-python --help` to see the available script names.

**Herdr integrations are not managed here** — herdr installs its own agent-state hooks (`herdr integration install
<harness>`); see [docs/architecture/overview.md](docs/architecture/overview.md) for how the toolkit treats them.

**Codex CLI notes.** Codex reads global instructions from `~/.codex/AGENTS.md` and USER-scope skills from
`~/.codex/skills/`, which the installer copies into place on every run rather than symlinking (Codex's skill scanner
does not follow symlinks for USER-scope discovery). Codex caps the combined instruction chain at
`project_doc_max_bytes`; raise it in `~/.codex/config.toml` when a personal overlay and a repo `AGENTS.md` need more
than the default (the shared instructions file's budget is defined by `test/test_core_instructions_size.py`), and
`~/.codex/config.toml` itself is never provisioned. Codex's bash rules are written to
`~/.codex/rules/agent-toolkit.rules` on every install (never `~/.codex/rules/default.rules`, where TUI approvals
live); because Codex matches exact argv prefixes and does not split shell expansion, `git -C <dir> …`, bare commands,
and `~`/assignment/substitution commands fall back to a prompt. Mechanics:
[codex/CLAUDE_CODE_PARITY.md](codex/CLAUDE_CODE_PARITY.md) and
[docs/architecture/gen-permissions.md](docs/architecture/gen-permissions.md).

**Structured choices in Pi.** Pi has no *built-in* multi-choice prompt, but the bundled `question-tool.ts` extension
supplies a `question` tool for interactive sessions. It is a hard error in headless `-p`/JSON modes and absent when Pi
is launched with `--no-extensions`, so the ported skills route enumerable judgment calls to the `question` tool and
fall back to plain conversational text only where it is genuinely unavailable. An open picker in a foreman's worker
can also be answered by `herdr_queue_runner.py answer`, which hands the decision to the tool as data; the result says
it came from the foreman.

## Development & Verification

Run the test suite:

```bash
uv run pytest
```

Check interface and skill documentation consistency (each `--check` exits non-zero and prints a diff if its generated
copies are stale — omitting `--check` regenerates and overwrites them in place instead):

```bash
python3 agent-scripts/gen_interfaces.py --check
python3 agent-scripts/gen_skills.py --check
python3 agent-scripts/gen_adversarial_review.py --check
python3 agent-scripts/gen_permissions.py --check
python3 agent-scripts/gen_hooks.py --check
```

`gen_keybinds.py --check` compares the opencode leader-chord table against the pinned opencode release. It uses the
`opencode` on `PATH` (or `--binary <path>`), and exits 2 ("cannot check") when that is not the pinned release, unless
`--allow-unpinned`; `--fetch-pinned` downloads the pinned release instead, which is what CI does.

`pi/` and `opencode/` each carry their own TypeScript toolchain (`npm --prefix pi test`, `npm --prefix opencode
test`). The pytest suite runs their test/typecheck/lint gates too: it skips them only when `npm` itself is missing,
and fails when a `node_modules` tree is (run `scripts/bootstrap-worktree.sh`).

Skill latency recording (`AGENT_TOOLKIT_TIMING`) and the dashboard's adversarial-review backend-health warnings are
described in [docs/skill-latency.md](docs/skill-latency.md).

## License

Released under the [MIT License](LICENSE).

## Credits

Several skills adapt [Matt Pocock's skills](https://github.com/mattpocock/skills) and
[pstack](https://github.com/cursor/plugins) (both MIT). [CREDITS.md](CREDITS.md)
lists which, with their licenses.
