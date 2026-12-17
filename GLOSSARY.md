# GLOSSARY.md

A short list of terms that are either used in more than one sense across
this repo, or sound related without being the same thing. Deliberately not
comprehensive — most domain terms here (`backlog item` vs. `pending item`,
`gate`/`gate-set`/`gate-pass`, `claim`/`claimed_by`, `out-of-scope`,
`rev`/`--if-rev`, `worktree`) are already single-sourced and consistently
documented in `agent-scripts/work_tracker_impl.py`'s docstrings and in
`claude/CORE_INSTRUCTIONS.md`, so a second definition here would just be
one more place for that description to go stale. This file exists only
for the terms where that single-sourcing doesn't hold.

## `acceptance` vs. `gate`

`acceptance` is contract-derived criteria set on an item **before any work**
(`acceptance-set <id>`, or `add`'s `acceptance` field), then frozen for the
item's life — a worker can only *append* gate criteria, never drop or reword
an acceptance one. A `gate` is the verification checkpoint `gate-set`/
`gate-pass` manage; on an acceptance-bearing item the gate is the acceptance
plus the worker's extras, and `done`/`approve` refuse unless the passed gate
covers every acceptance criterion. They are distinct fields: `acceptance` is
the locked contract, `gate` is how it (plus any worker additions) is
satisfied. An `acceptance.independent_verifier` item additionally needs a
verifier token — a 0600 file whose *path* (never its content) is passed to
`gate-pass --verifier-token-file` — so a non-worker session holds the verifier
role.

## `artifact`

Three unrelated things:

- **Grill artifact** — a plan, spec or critique file `grill.py` writes
  under `~/.agent-toolkit/data/grill/`, cited from a backlog item's
  `related_files`.
- **claude.ai Artifact** — a page published from Claude Code.
- **Ticket artifact** — a personal, never-committed file (runbook, demo
  deck, screenshot) left untracked in a ticket worktree.
  `ticket_artifacts.py` moves these to a per-ticket folder outside the repo;
  the `shunt-artifacts` skill drives it, and `land` delegates to that skill
  before its commit gate.

## `contract`

Three unrelated things are called a contract here:

- **Acceptance contract** — the repo's own written rules (its AGENTS.md,
  README, PROJECT_PLAN.md, ...) that an item's `acceptance` criteria cite
  clause by clause. `work_tracker.py contract-touch` lists which of those cited
  files a diff changes.
- **CLI contract** — a script's real flags, subcommands, exit codes and env
  vars, fingerprinted in `agent-scripts/contract_fingerprints.json`.
  `gen_interfaces.py --check` exits 3 when a script's contract changed
  without its docs being re-read.
- **Isolation contract** — what an `adversarial_review.py` review backend must
  satisfy to be eligible (nothing of yours in write reach, none of your own
  instruction files handed to the reviewer; see `llm_backends.py`);
  `adversarial_review.py detect` reports it per backend.

## `dispatch`

Three distinct senses share this word — know which one a given doc means:

- **Argparse routing.** Inside a script like `grill.py`, `adversarial_review.py`,
  or `herdr_queue_runner.py`, "parse arguments and dispatch" just means routing
  to the subcommand handler. Generic, not a domain concept.
- **Cross-harness dispatch.** In `docs/adversarial-review-config.md` ("a review
  whose dispatched backend..."), dispatch means picking which harness/backend a
  request runs against — the `adversarial_review.py`/`herdr_queue_runner.py`
  sense.
- **External hand-off.** In herdr worker delegation, dispatch means handing a
  task to an external executor — the sense used under `herdr queue runner`
  below.

## `handoff`

Three distinct steps carry this name:

- **Foreman handoff** — `herdr_queue_runner.py launch --handoff` (pi, agy or
  copilot, single `--slug` only): the worker stops after its commit gate and prints a
  `FOREMAN-HANDOFF slug=... branch=... commit=... worktree=... untracked=...`
  line, and
  the foreman session does the merge, push and close.
- **backlog-item step 7, "Handoff"** — the decision of *who implements* a
  settled plan: this session, a fresh cheaper session, or an external
  executor.
- **Clear-and-go** — the cheaper-session branch of that step:
  `grill.py mark-pending-execution` flags the plan, and the next session's
  SessionStart `pending-plan` hook points it back at `/backlog-item <slug>`.

## `prefix`

Almost always a plain string-prefix reference in code comments and
docstrings (`argv0.removeprefix`, line-prefix rendering, "prefix onto the
error message"). A **backlog slug prefix** (`atk-`, `meta-`) is a user's
naming habit only: no code maps it to a repo or decides worker safety from
it. An item's **target repo** comes from its `related_files`; see
`docs/backlog-items.md`. `ready --prefix` (slug starts-with) and
`watch --prefix` (agent-name slug head) are naming filters with no safety
meaning; the dashboard groups by a slug's first word for display only.

## `seed` / `seed content` vs. `composed instructions`

Sound related, aren't:

- **Seed / seed content** — settings.json (or similar config) content that
  gets installed or retained at install time. See `seed_hook_subset_guard.py`
  and README's "Seed Rewrite Guard".
- **Composed instructions** — the global instructions file `install.py`
  writes to `<toolkit-root>/generated/CORE_INSTRUCTIONS.md` when the user
  keeps a personal overlay at `<toolkit-root>/personal-instructions.md`:
  `CORE_INSTRUCTIONS.md`, a do-not-edit marker, then the overlay. Every
  `CORE_INSTRUCTIONS.md` destination links it instead of the bare core. It is
  rewritten on each install, never edited by hand; the overlay is the user's
  and only ever read.

Seeding is about a harness's *config* (settings.json and the like), copied
once and then left to drift; composing is about *instructions*, and the
composed file is regenerated every run. Neither implies the other.

## workflow / adapter / invocation

The older "skill / command / slash command" vocabulary flattened three
levels into one name. This repository distinguishes them:

- **Workflow** — the user-facing capability and intent (e.g. `/dashboard`,
  `/grill-me`), independent of how any harness delivers it. Workflows are the
  unit this repository ships; the per-harness availability of each one is the
  matrix in `INTERFACES.md` ("Skill and command surface").
- **Adapter** — a harness-specific delivery of a workflow: the concrete file a
  harness loads (a Claude Code command, a Copilot skill, an OpenCode command
  *or* skill, an AGY skill, a Pi prompt or skill, a Codex skill). One workflow
  can have several adapters because harnesses discover and load content
  differently — OpenCode separates `opencode/command/` from `opencode/skills/`,
  and Pi separates `pi/prompts/` from `pi/skills/`.
- **Invocation** — how a workflow is triggered: a slash command, a skill
  match, a tool call, or a hook. The same workflow may be reachable by more
  than one invocation.

The shared workflows are generated by `gen_skills.py` (and
`gen_adversarial_review.py` for `/adversarial-review`), which render one template into
 each harness's adapter; hand-authored workflows instead live directly in
`claude/commands/`. "Skill" and "slash command" remain useful shorthand for an
adapter, but they name a delivery, not the workflow itself.

## `uninstall` (`--uninstall`, `uninstall_state.py`, `uninstall_exec.py`)

The installer's pristine-state cleanup mode (`./install.sh --uninstall`).
It removes or restores every file, symlink, service,
git config, and runtime tree recorded against the install-time baseline
snapshot (`~/.local/state/agent-toolkit/baseline.json`), using an uninstall
ledger and lock in that state directory for crash-safe retry and single-process
locking. Distinct from `--rollback` (which reverses install-history edits across
past install runs rather than restoring to the pre-install baseline).

## `guidance audit` (`/guidance-audit`, `guidance_audit.py`)

The manual, periodic audit of a repo's hand-authored, agent-facing docs.
It reports mechanically broken citations
(dead file paths, dead command or flag references) and which `##` sections
have gone longest without a human-confirmed review. A repo opts in with its
own guidance-audit.toml at its root, and review dates persist in
guidance-audit-state.json there. Distinct from `/review-diff`, which reviews
a staged code change, not the docs.

## `herdr queue runner` (`herdr_queue_runner.py`)

The launcher that starts agent workers in herdr tabs: one single-item worker
per `launch --slug`, on any supported harness. It backs `/foreman` with
`watch`, `answer`, `handoff` and `close`. `herdr` is the external terminal multiplexer it
drives; `HERDR_*` environment variables belong to that product and keep their
names. Distinct
from **dispatch** (any hand-off to an external executor).

## `decision registry` (`decision_registry.py`, Pi's `decision_registry` tool)

The store of settled facts promoted out of closed grill-me sessions, and the
mechanical pass that maintains it. `--apply` promotes each auto-promotable decision as a
registry record and supersedes records whose source decision changed;
`--search` is the cheap lookup grill-me's pre-step runs before asking a
question. The store is a directory under the decisions domain,
`~/.agent-toolkit/data/grill/decision_registry/`. An old vitals store
directory must be moved by `install.sh`, and the registry refuses that legacy
path until it is migrated (see `CHANGELOG.md` release-7). Distinct from a grill
session's own decision log (`grill.py show`), which records every decision,
settled or not; the registry holds only the promoted ones.

## `adversarial review` (`adversarial_review.py`, `/adversarial-review`, Pi's `adversarial_review` tool)

One critique of a plan, spec or staged diff from a model outside the
session's own family, and the multi-round revise-and-resend loop the
`/adversarial-review` workflow runs around it. The "family" is what exclusion
keys on: a model id's leading letters (`claude`, `gpt`, `gemini`), correctable
per machine through `ADVERSARIAL_REVIEW_FAMILY_ALIASES`, and named by
`--author-model` — not the author's harness, which `--exclude-backend` drops
and which is the wrong unit when one backend serves several families or a
machine has only one backend installed. Its `ADVERSARIAL_REVIEW_*` environment
variables accept the older `SECOND_OPINION_*` names as a fallback with a
deprecation line until the clean-break cleanup removes those rows, and asking for
"a second opinion" still triggers the workflow. A legacy second-opinion-runs
store directory must be moved by `install.sh` and is refused until migrated
(see `CHANGELOG.md` release-8).
The script also runs the multi-model `panel`. Distinct
from `/review-diff`, which calls this script's `review --diff` and then
triages the findings, and from the "adversarial review notes" heading, a
process-scaffolding header the script strips from plans before sending
them.

## `work tracker` (`work_tracker.py`, Pi's `work_tracker` tool)

The backlog store's CLI and library, formerly named `dev_status` — module
family `work_tracker_{impl,commands,mutation,storage,formatting,read,types}.py`, Pi's
native `work_tracker` tool, and the `WORK_TRACKER_*` environment family
(as `DEVSTATUS_*`, still read as a fallback with a deprecation line until the
transition window closes once every machine is switched, not on a fixed
schedule; `agent-scripts/dev_status.py` also survives that long as a forwarder
that warns and runs the same CLI — see `CHANGELOG.md` release-9). Naming it
apart from what it tracks is the point: **work tracker** is
the tool, **backlog** is the thing tracked, so the store directory
(`~/.agent-toolkit/data/backlog/`), the commands, and the skill names
(`/dashboard`, `/backlog-item`) keep saying "backlog" and are not part of
the rename. Distinct from `/dashboard` and `/recap`, which read the
tracker's output rather than being it.
