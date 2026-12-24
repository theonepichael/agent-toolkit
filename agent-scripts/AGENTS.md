# agent-scripts/ — agent notes

The shared workflow tools. Every harness in this repo — Claude Code,
Copilot, opencode, agy, Pi, and Codex — calls these same paths through
`~/.agent-toolkit/scripts/`. Only what is easy to get wrong here; general
conventions are in the repo root's `AGENTS.md` and `STYLE.md`.

## Adding a script

- Standard library only — the "Standard library only" section below.
- Failure contract — `STYLE.md` "Logging & output"; `agent-scripts/guidance_audit.py` (small), `agent-scripts/work_tracker_impl.py` (large).
- `links.toml` entry; every script link's `src` under `agent-scripts/` — the "Every production script needs a `links.toml` entry" section below; `test/test_agent_scripts_layout.py`.
- Docstring and argparse are the `INTERFACES.md` source; after a behaviour change, re-read the skill docs that name the script — the "The docstrings are source, not commentary" section below; `STYLE.md` "Files & docs".
- `cli_common` before a helper — the "Check `cli_common` before writing a helper" section below.
- Tests in `test/`, sandboxed, with markers — the "Tests for these scripts live in `test/`, not here" section below; `test/AGENTS.md`.
- Toolkit data paths (`TOOLKIT_DATA`) — `scripts/AGENTS.md` "Hazards & Signposts".
- Harness permission entries when a skill calls the script — `agent-scripts/permission_matrix.py` (`RULES`/`PROMPT_ON_PURPOSE`), `agent-scripts/gen_permissions.py` header, `test/test_permission_matrix.py`.
- Reading another program's output — `claude/CORE_INSTRUCTIONS.md` "Reading other programs' output".

## Standard library only

No runtime third-party imports, ever: these tools have to run on a machine
that has never run `uv sync`. `test/test_agent_scripts_layout.py` enforces it.
`argparse` for CLIs, `json` for config, `tomllib` for TOML. `pytest` and
`ruff` are development tooling and stay out of anything that runs at harness
runtime.

## The docstrings are source, not commentary

`INTERFACES.md` is **generated** from each script's module docstring, its
argparse definitions, and its public function signatures. When an interface
changes, fix the docstring and the argparse definition — never
`INTERFACES.md` itself — then regenerate:

```sh
python3 agent-scripts/gen_interfaces.py           # rewrite
python3 agent-scripts/gen_interfaces.py --check   # 1 = stale, 3 = contract problem
```

`githooks/pre-commit` runs `--check` and blocks the commit on either exit
code, so a stale inventory cannot land. Exit 3 names an invalid doc example,
a changed fingerprint, or an unreadable declaration/handler; follow the
footer's next step.

That check is a string comparison, not a reading. A flag can keep its name
while its behaviour changes underneath, and every doc naming it still
passes. After changing a script's behaviour, re-read the skill docs that
name it — `claude/commands/`, `opencode/skills/`, `copilot/skills/`,
`agy/skills/`, `pi/prompts/` — and fix the wording before committing.

## Check `cli_common` before writing a helper

Shared primitives live in `cli_common.py`: temp-file + rename, a git
runner, a JSONL append, state-dir and timing helpers. Every new private
copy of one of those started out as a search somebody skipped. `INTERFACES.md`
lists `cli_common`'s public functions — name, signature, first sentence of
the docstring — under `Public functions` in its own entry, generated from
the source by the section above. Read that list before writing your own. If
the primitive you need is not there — a store lock, a store operation, or
anything else — grep the other shared modules before concluding none fits.

## Every production script needs a `links.toml` entry

`test/test_install.py` asserts it. A production script with no entry means
`~/.agent-toolkit/scripts/<name>` silently never exists, and the skills that call
it fail on a machine where it was never hand-linked. This has been caught
live twice.

## Tests for these scripts live in `test/`, not here

`test_work_tracker.py`, `test_grill.py`, and the rest of this directory's
test coverage moved to `test/` on 2026-09-18 — they used to sit colocated
here as `agent-scripts/test_*.py`, which meant two different homes for
tests in the repo (the other being `test/` itself). They kept their
standard-library `unittest` style (no `uv sync` required to run them) and
each opens with `sys.path.insert(0, str(Path(__file__).resolve().parent.parent
/ "agent-scripts"))` to reach these sibling modules from their new location.
See `test/AGENTS.md` before writing a new one. A new file added here still
needs a `links.toml` entry (previous section) — its test does not, and
`test/test_install.py` rejects one if added by habit.

Those unittest-style files also share the sandbox machinery in
`agent-scripts/test_bootstrap.py`: each imports `test_bootstrap` at the top
(after its `sys.path.insert` — the sandbox must exist before sibling
modules bake `Path.home()`-rooted constants) and ends with
`test_bootstrap.run_unittest_main()` in `__main__`, so a direct
`python3 test_X.py` run is sandboxed the same way pytest is. The
direct-run divergences (subprocess guard off, no path-guard opt-out) and
the `@pytest.mark.regression` marker contract are in `test/AGENTS.md`.

## The `work_tracker` stack: module map

The backlog engine is the largest thing in this directory and split across
several files. Before touching it, know which one owns what:

- **`work_tracker.py`** — thin CLI entrypoint; imports `work_tracker_impl` and
  gets out of the way.
- **`work_tracker_impl.py`** — CLI command handlers, `render()`, journal/run
  wiring, recap generation/caching/dispatch. Side-effectful orchestration.
- **`work_tracker_mutation.py`** — the state-transition verbs (`add_item`,
  `start_item`, `done_item`, `review_item`, `set_gate`, `pass_gate`, …) plus
  a claim/PID-liveness cluster (`_is_pid_alive`, `_find_owner_pid`,
  `_detect_harness`, `_make_claim`, `_check_claim_collision` and friends).
- **`work_tracker_storage.py`** — atomic writes, locking, the rev counter,
  journal/run-record read/write. No argparse, no CLI.
- **`work_tracker_formatting.py`** — pure text/templating (section dividers,
  `ellipsize`, recap prompt assembly). No I/O.
- **`work_tracker_read.py`** — read-only queries (`get_item`, `ready_items`,
  `in_progress_items`, `claim_info`) for callers that only need to look, not
  mutate.
- **`work_tracker_types.py`** — the on-disk schema: `Gate`, `RunRecord`,
  `BacklogItem`, `ObeRecord`, `PendingItem`, `BacklogIndex`, plus the status
  vocabulary (`STATUSES`, `TERMINAL_STATUSES`) and `blocker_resolved`, the
  one READY rule both the dashboard and `work_tracker_read` use. Single source
  — nothing else defines these. (Collapsed 2026-09-11 from two independent
  copies, one in `work_tracker_impl.py` and one in `work_tracker_storage.py`,
  that had drifted apart in nothing but docstring completeness so far —
  don't reintroduce a second copy.)
- **`backlog_claim_lookup.py`** — a narrow `Protocol` + local implementation
  for claim-ownership checks, for callers that don't want the full
  `work_tracker_read` surface.

**The boundary that decides further splits**: pure/testable logic (I/O
primitives, text templating, read-only queries, schema) gets its own
module; CLI orchestration and side-effectful state transitions stay in
`work_tracker_impl.py` / `work_tracker_mutation.py`. Apply that same test
before splitting anything further — not line count. The mutation verbs
share one rev-guard/lock/journal contract, which is why they stay in one
file despite its size: splitting them apart from each other would scatter
that shared contract across files without reducing any actual coupling.

By that same test, the claim/PID-liveness cluster in
`work_tracker_mutation.py` is a plausible next module (it's self-contained
process introspection, not item-state-transition logic) — flagged, not yet
done.

A new `work_tracker.py` subcommand also goes into `ACTIONS` in
`pi/extensions/work-tracker-tool.ts` (`test/test_work_tracker_tool_action_coverage.py`).
