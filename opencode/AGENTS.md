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
  `agent-scripts/permission_matrix.py`. Edit the matrix and the hand-approved
  literal in `test/test_install.py`, then regenerate; `--check` fails
  pre-commit and CI on drift. `external_directory` is still hand-authored.
  See `docs/architecture/gen-permissions.md` for the emitter, the Codex
  `.rules` seed and its limits.
- `package.json` pins one plugin SDK at an exact version: @opencode/plugin
  (v2), used by every runtime plugin under `opencode/plugin/`,
  `opencode/plugins/`, and `opencode/tui/` and read by `gen_keybinds.py` as the
  release marker for the generated chord table. Bump it (with
  `package-lock.json`) only to build against a newer plugin API or move the
  release the chord table tracks; upgrading the installed opencode CLI needs
  no pin bump. `gen_keybinds.py --check --fetch-pinned` checks the shortcut
  table against the pinned release in CI. TUI plugins need no config entry:
  `links.toml` installs each `opencode/tui/<name>/tui.ts` into
  `~/.config/opencode/plugins/`; the repo ships no tui.json;
  `install.py:merge_opencode_cli_config` merges the one keybind that cannot
  auto-discover into the user's `~/.config/opencode/cli.json` set-if-absent,
  and `harness_discovery_check.py` probes a new opencode binary in the
  background on the next Claude Code or Copilot session start. Full
  porting/parity record (confirmed facts, open decisions, keybind conflicts,
  hooks-vs-plugin-system tradeoffs) lives in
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
