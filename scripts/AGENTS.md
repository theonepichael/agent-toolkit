# AGENTS.md — scripts

<!-- Paired with CLAUDE.md symlink in the same directory -->

## Responsibilities & Boundary

Repo-maintenance entrypoints run directly by whoever maintains this
toolkit — not harness-runtime code. None of these scripts have a
`links.toml` entry or get installed to a harness config directory.

## Hazards & Signposts

- `bootstrap-worktree.sh` installs all three dependency roots (the uv-managed
  root venv and the separate npm projects in `pi/` and `opencode/`) in one
  step. Safe to rerun on an already-bootstrapped checkout. Run it right after
  `git worktree add` — a fresh worktree has neither `pi/node_modules` nor
  `opencode/node_modules` until this runs.
- `check_toolkit_paths.py` runs the repository checks for the toolkit-home
  migration, enforced by `test/test_check_toolkit_paths.py`. Its module
  docstring's Usage block names the subcommands and what each covers —
  read them there rather than from a copied list in this file.
- `check_regressions.py` statically checks `@pytest.mark.regression(label, red)`
  usage across test suites, enforcing literal arguments and the non-zero marks
  invariant.
