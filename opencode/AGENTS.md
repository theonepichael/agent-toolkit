# AGENTS.md — opencode

<!-- Paired with CLAUDE.md symlink in the same directory -->

## Responsibilities & Boundary

This directory is the opencode harness port: generated skills
(`opencode/skills/`), `opencode/command/`, `opencode/plugin/`,
`opencode/plugins/`, `opencode/tui/`, and opencode's own config
(`opencode.jsonc`). It owns
opencode-specific packaging only — the shared workflow logic these skills
wrap lives in `agent-scripts/`.

## Hazards & Signposts

- `opencode/command/*` and `opencode/skills/*` are generated from the shared
  `templates/*.tmpl` files. `agent-scripts/gen_skills.py` writes every
  command except adversarial-review, plus every skill that lists
  `opencode-skill` in `agent-scripts/gen_skills.py`'s `SKILL_HARNESSES` table
  (its synthetic `opencode-skill` harness: same facts as
  the command copy, with `name:` frontmatter and no `$ARGUMENTS`, since
  `skill({ name })` passes none). `gen_adversarial_review.py` writes both
  adversarial-review copies. Never hand-edit either directory — edit the
  template or the harness parameter table and regenerate; hand-edits are
  silently overwritten. A new skill that other skills load with
  `skill({ name })` on opencode needs an `opencode-skill` row in
  `gen_skills.SKILL_HARNESSES` and a `links.toml` entry, or the load fails.
- `opencode.jsonc`'s `permission.bash` block is generated — never hand-edit
  it. `agent-scripts/gen_permissions.py` compiles it, Claude's
  `settings*.json` permissions, Pi's `permission-gate.ts` lists and Codex's
  `codex/rules/agent-toolkit.rules` from the one matrix in
  `agent-scripts/permission_matrix.py` (last-match-wins order behind a
  `"*": "ask"` catch-all; Codex gets exact argv prefixes, most restrictive
  wins). Edit the matrix and the hand-approved literal in
  `test/test_install.py`, then regenerate; `--check` fails pre-commit and CI
  on drift. `external_directory` is still hand-authored. Codex's seed is
  written on every install as `~/.codex/rules/agent-toolkit.rules` (a *second*
  file beside Codex's own `default.rules`, which holds its runtime
  approvals; Codex loads every `.rules` file in that directory, and ignores a
  symlinked one, so the copy is synced rather than linked).
- `package.json` pins one plugin SDK at an exact version: @opencode/plugin
  (v2), used by every runtime plugin under `opencode/plugin/`,
  `opencode/plugins/`, and `opencode/tui/` and doubling as the release marker
  `gen_keybinds.py` reads for the shortcut table (its version tracks the CLI
  release; the v1 SDK package stopped at 1.x and is no longer a dependency).
  TUI plugins
  need no config entry: v2 auto-discovers a tui.ts entrypoint inside each
  subdirectory of ~/.config/opencode/plugins/, and links.toml installs the
  repo's opencode/tui/<name>/tui.ts files there. v2 ignores a shipped
  tui.json whenever a migrated cli.json exists — and its one-time migration
  of a tui.json drops keybinds — so the repo ships no tui.json, and the one
  thing that cannot auto-discover (the ctrl+o transcript-verbosity keybind,
  v2's successor of v1's session_toggle_generic_tool_output) is merged into
  the user's own ~/.config/opencode/cli.json by
  `install.py:merge_opencode_cli_config` — set-if-absent, stale ./tui/*.ts
  plugin entries removed, every user entry preserved.
  `gen_keybinds.py --check --fetch-pinned` checks the shortcut table against
  the pinned release in CI. That pin is not compared with the installed
  opencode CLI: upgrading opencode locally needs no pin bump. Bump it to build
  against a newer plugin API, or to move the release the generated chord table
  tracks — together with `package-lock.json`. Instruction-file discovery is
  verified per
  machine instead: `harness_discovery_check.py` probes a new opencode binary
  in the background on the next Claude Code or Copilot session start.
- Full porting/parity record (confirmed facts, open decisions, keybind
  conflicts, hooks-vs-plugin-system tradeoffs) lives in
  `opencode/CLAUDE_CODE_PARITY.md` — read it before changing how a skill or
  permission rule behaves relative to Claude Code.

## Local Conventions

`opencode/package.json` drives four stages, all run from the repository suite
by `test/test_opencode_ts_checks.py` via `npm run <stage>`:

| Stage | Command |
|---|---|
| `test` | `node --import tsx --test --test-concurrency=1 --test-timeout=30000 test/*.test.ts` |
| `typecheck` | `tsc --noEmit` |
| `lint` | see `opencode/package.json` `scripts.lint` |
| `format:check` | see `opencode/package.json` `scripts.format:check` |

The specs use Node's built-in test runner and strict assertions directly.
Static imports in `opencode/test/plugins.test.ts` load the V2 plugin definitions
directly, checking their `id`/`setup` shape without calling `setup` or
opencode's runtime registration machinery.

Run the stages from `opencode/`. A fresh worktree has no
`opencode/node_modules` or `opencode/node_modules/.bin`; the Python gate fails
rather than skipping until `npm install` or `scripts/bootstrap-worktree.sh` has
run. Lint and format do not cover the same paths — see `opencode/package.json`
`scripts` (format covers more than lint) — and both deliberately leave this
file and its `CLAUDE.md` symlink outside Prettier's TypeScript path.

Regenerate skills with `python3 agent-scripts/gen_skills.py` (and
`python3 agent-scripts/gen_adversarial_review.py` for adversarial-review).
