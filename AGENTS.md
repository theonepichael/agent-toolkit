# AGENTS.md — this repo

Project-specific pointers for agents working *in* this repo. Not to be
confused with `claude/CORE_INSTRUCTIONS.md`: that file is the shareable
global, cross-project workflow instructions — authored directly here, like
any other doc in this repo, and symlinked out to
`~/.claude/CLAUDE.md`, `~/.copilot/copilot-instructions.md`,
`~/.gemini/GEMINI.md`, `~/.pi/agent/AGENTS.md`, `~/.codex/AGENTS.md` (see
`links.toml`), and read directly by opencode as its own global fallback.
Unmodified, unless the machine has a personal overlay
(`~/.agent-toolkit/personal-instructions.md`, or under `$AGENT_TOOLKIT_HOME`):
then `install.py` links those destinations to a composed copy, core followed
by the overlay.
General workflow conventions (backlog via `work_tracker.py`, git
worktree-first policy, verification standards, etc.) are already loaded from
there — this file doesn't repeat them, only points at what's specific to
this repo.

## Standards

- **Fresh worktrees**: the repo has three dependency roots — the uv-managed
  root venv and the npm projects in `pi/` and `opencode/`. Their
  `pi/node_modules` and `opencode/node_modules` trees are untracked, so a fresh
  worktree fails both TypeScript gates rather than skipping until installed.
  Run `scripts/bootstrap-worktree.sh` right after `git worktree add` to install
  all three roots in one step.

- **House style** (Python/shell/TypeScript conventions, type hints, CLI
  ergonomics, config/secrets, logging, testing tiers, formatting/linting) —
  `STYLE.md`.
- **Skill changes**: Before drafting any new skill, or changing an existing
  skill's trigger, required steps, or behavior, use `/make-skill`—for
  generated and hand-written skills alike. This includes behavior changes in
  templates, harness overrides, or parameters; plumbing-only edits and copy
  edits that preserve behavior do not trigger the rubric. Find your harness's
  `/make-skill` entry point in `INTERFACES.md`; if its invocation is unclear,
  read the generated copy at the listed path. Complete pre-commit steps,
  including the fresh-session body probe (use the source file for hand-written
  skills), before the first commit containing the change; leave installed-copy
  trigger probes until after merge, as prescribed.
- **Terms used in more than one sense, or that sound related without being
  the same thing** (`acceptance` vs. `gate`, `contract`, `dispatch`,
  `handoff`, `prefix`, `seed` vs. `composed instructions`,
  workflow/adapter/invocation) — `GLOSSARY.md`. Most domain
  terms don't need an entry there; it only covers where drift is real or
  plausible.
- **Harness script interface inventory** — `INTERFACES.md`, generated from
  source. Fix the docstrings/argparse definitions when an interface
  changes, not the file directly. Regenerate with
  `python3 agent-scripts/gen_interfaces.py`, or check for staleness with
  `--check` (exit 1 if the committed file is stale; exit 3 for an invalid
  doc example, changed contract, or unreadable declaration/handler). Follow
  the failure footer's next step.
- **User-facing command/behavior differences across harnesses** (Claude
  Code, Copilot, opencode, agy, Pi, Codex CLI) — `README.md`.
- **System architecture overview** (component map, cross-harness dispatch,
  lifecycle mechanics) — `docs/architecture/overview.md`.
- **Per-harness porting and verification notes** —
  `copilot/CLAUDE_CODE_PARITY.md`, `agy/CLAUDE_CODE_PARITY.md`,
  `opencode/CLAUDE_CODE_PARITY.md`, `pi/CLAUDE_CODE_PARITY.md`,
  `codex/CLAUDE_CODE_PARITY.md`.

- No tracked file may name the operator's personal configuration repository — `test/test_no_dotfiles_references.py`.
- Hook commands in `claude/settings*.json` may not force success outside the allowlist — `test/test_hooks_config.py`.
- `claude/CORE_INSTRUCTIONS.md` is at most 30,000 bytes — `test/test_core_instructions_size.py`.

## Harness maintenance tiers

Revisited 2026-09-08: with all six supported harnesses (Claude Code, Copilot,
opencode, agy, Pi, and Codex CLI) in active daily personal use and testing,
leaving Copilot, agy, and Codex as best-effort created silent drift and
dangling references across skills. Full generated content parity is now
maintained across all six harnesses (`_ACTIVE_TIER = HARNESSES`).

- **Actively maintained parity** — Claude Code, Copilot, opencode, agy, Pi,
  and Codex CLI. Every generated skill in `agent-scripts/gen_skills.py`'s
  `SKILL_HARNESSES` except `foreman` covers all six harnesses; capability
  facts (`CAPABILITY_TABLE` in `agent-scripts/gen_skills.py`, and its
  `gen_adversarial_review.py` analog) get kept current for all six.
- **Exception** — `foreman` is restricted to `("claude", "copilot")`, the
  harnesses a foreman session runs in; the workers it launches run every
  harness's `backlog-item`.

## Directory instructions — read before working in these

Each line names a hazard and where the details live. These are signposts,
not the rules themselves; the mechanics stay in the directory file.

- **`test/`** — every test runs under a sandboxed `HOME` with real
  subprocess calls and production-path writes blocked. Read
  `test/AGENTS.md` before writing one.
- **`agent-scripts/`** — standard library only, and the module docstrings
  are generated source, not commentary. See `agent-scripts/AGENTS.md`.
- **`templates/`** — source of every generated skill copy; edit the template, never the generated copy. See `templates/AGENTS.md`.
- **`pi/`** — a new extension is invisible until `links.toml` names it, and
  it has its own TypeScript toolchain (as does `opencode/`). See
  `pi/AGENTS.md`.
- **`copilot/`** — `copilot/skills/` is generated output, and
  `aliases.zsh`'s `--allow-tool` wildcard only matches single-word command
  stems. See `copilot/AGENTS.md`.
- **`opencode/`** — `opencode/skills/` is generated output, and
  `opencode.jsonc`'s `permission.bash` is generated from
  `agent-scripts/permission_matrix.py` (with Claude's and Pi's permission
  lists) by `gen_permissions.py`. See `opencode/AGENTS.md`.
- **`herdr_remote/`** — every non-static route is its own auth-enforcement
  point; a world-readable token file is refused at load. See
  `herdr_remote/AGENTS.md`.
- **`scripts/`** — repo-maintenance entrypoints, not harness-runtime code.
  See `scripts/AGENTS.md`.

## The `AGENTS.md` + `CLAUDE.md` convention

Every directory carrying agent instructions holds a real `AGENTS.md` and a
`CLAUDE.md` **symlink** pointing at it. One source of truth, two names.

This is not stylistic. No single filename reaches every harness this repo
supports — confirmed against the installed binaries (first measured
2026-08-30, updated as later harnesses were added):

- Claude Code reads `CLAUDE.md` and ignores `AGENTS.md` entirely.
- Copilot reads either `CLAUDE.md` or `AGENTS.md`.
- opencode reads `AGENTS.md` and never `CLAUDE.md`.
- Pi prefers `AGENTS.md`, falling back to `CLAUDE.md`.
- agy loads no project-level file at all.
- Codex CLI reads `AGENTS.md` (see README's Codex notes for its global
  instruction path).

`AGENTS.md` is the canonical name because it is the one opencode requires;
`CLAUDE.md` is a symlink because it is the one Claude Code requires. Both
resolve to the same bytes, so they cannot drift.

**Adding a directory file later?** Same pair, no exceptions —
`test/test_agents_md_links.py` discovers directories rather than listing
them, so it covers a new one with no edit. Write the `AGENTS.md`, then
`ln -s AGENTS.md CLAUDE.md` beside it. The test asserts the link is
committed as a symlink (git mode `120000`) pointing at its own sibling.

Claude Code and Copilot attach a nested file automatically, when they touch
a file in that directory (Copilot since at least 1.0.120, observed
2026-12-08: its session log records "Discovered instruction" for
`test/AGENTS.md` on the first `view` there). Pi and opencode load one only
when started with the working directory inside it; agy loads no
project-level file at all. That asymmetry is why the index above exists.

**Windows.** This repo installs on macOS and Linux/WSL only — WSL checkouts
live on the Linux side, where symlinks work normally. A Windows-native
checkout with `core.symlinks=false` would materialise each `CLAUDE.md` as a
regular file containing the single line `AGENTS.md`, and a harness there
would load that one line as the entire instruction set. That platform is
unsupported rather than guarded against.
